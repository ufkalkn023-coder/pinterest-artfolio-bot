"""Tests for the single-instance scheduler lock."""

import asyncio
import os
from types import SimpleNamespace

import pytest

from pinterest_art_bot.pipeline.lock import LockUnavailableError, ProcessLock
from pinterest_art_bot.pipeline.scheduler import ScheduledRunResult, Scheduler
from tests.conftest import assert_lock_is_free, assert_refused


class _StubRunner:
    """Stand-in for PipelineRunner; the loop body is always stubbed in these tests."""

    pinterest_client = None

    async def run(self, request):
        raise AssertionError("these tests must not reach the pipeline")


class TestAcquisition:
    def test_first_acquisition_succeeds(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        with lock:
            assert lock.held is True
            assert lock.path.exists()
        assert_lock_is_free(lock.path)

    def test_second_lock_is_refused(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        first = ProcessLock(path)
        first.acquire()

        second = ProcessLock(path)
        assert_refused(second)

        first.release()
        # Once released, the next process may take it.
        second.acquire()
        second.release()

    def test_lock_records_the_holder_pid(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        with lock:
            assert lock.path.read_text().strip() == str(os.getpid())

    def test_parent_directory_is_created(self, tmp_path):
        lock = ProcessLock(tmp_path / "nested" / "dir" / "scheduler.lock")
        lock.acquire()
        assert lock.path.exists()
        lock.release()

    def test_release_is_idempotent(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        lock.acquire()
        lock.release()
        lock.release()
        assert_lock_is_free(lock.path)

    def test_release_without_acquire_is_safe(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        lock.release()
        assert lock.held is False


class TestLeftoverLockFiles:
    """A leftover file never blocks acquisition: ownership is the kernel lock.

    These previously drove a stale-PID reclamation path. No reclaim step exists
    any more, so a leftover file -- whatever it contains -- is simply
    acquirable, because no process holds the advisory lock any more.
    """

    def test_dead_pid_in_leftover_file_is_acquirable(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        # A PID that cannot be running.
        path.write_text("999999999")

        lock = ProcessLock(path)
        lock.acquire()
        assert lock.path.read_text().strip() == str(os.getpid())
        lock.release()

    def test_garbage_in_leftover_file_is_acquirable(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        path.write_text("not a pid")

        lock = ProcessLock(path)
        lock.acquire()
        assert lock.held is True
        lock.release()

    def test_empty_leftover_file_is_acquirable(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        path.write_text("   ")

        lock = ProcessLock(path)
        lock.acquire()
        lock.release()

    def test_zero_pid_in_leftover_file_is_acquirable(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        path.write_text("0")

        lock = ProcessLock(path)
        lock.acquire()
        lock.release()

    def test_lock_is_released_even_when_the_body_raises(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        with pytest.raises(RuntimeError), lock:
            raise RuntimeError("run failed")
        assert_lock_is_free(lock.path)


class _CountingLock(ProcessLock):
    """ProcessLock that records how many times release was called."""

    def __init__(self, path):
        super().__init__(path)
        self.acquire_calls = 0
        self.release_calls = 0

    def acquire(self) -> None:
        self.acquire_calls += 1
        super().acquire()

    def release(self) -> None:
        self.release_calls += 1
        super().release()


class TestSchedulerLockLifecycle:
    """`Scheduler.run_forever()` owns the lock: acquire once, release once.

    A graceful exit must not leave a dead PID behind. A hard crash still does,
    and `ProcessLock`'s stale-PID reclamation is what recovers from that.
    """

    def _scheduler(self, lock_path, *, iterations=1, interval=1, runner=None):
        """A scheduler wired to a temp lock, with the loop body stubbed."""
        config = SimpleNamespace(
            can_schedule=True,
            scheduler_interval_seconds=interval,
            scheduler_max_iterations=iterations,
            default_museum="artic",
            default_museum_limit=1,
            can_publish=False,
            pipeline_max_pages=1,
        )
        return Scheduler(
            runner or _StubRunner(),
            None,  # type: ignore[arg-type]  # _reconcile is never reached
            config,  # type: ignore[arg-type]
            lock=ProcessLock(lock_path),
        )

    @staticmethod
    def _fast_run_once():
        """Replace the loop body so tests never touch the pipeline."""

        async def run_once(iteration: int = 1):
            return ScheduledRunResult(
                iteration=iteration,
                museum="artic",
                published=0,
                ambiguous=0,
                errors=0,
                pinterest_writes=0,
            )

        return run_once

    def test_iteration_cap_exit_releases_the_lock(self, tmp_path):
        """A) Normal capped exit leaves no lock file behind."""
        path = tmp_path / "scheduler.lock"
        scheduler = self._scheduler(path)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]

        asyncio.run(scheduler.run_forever())

        assert_lock_is_free(path)

    def test_stop_request_before_start_releases_the_lock(self, tmp_path):
        """The zero-iteration exit path is a real exit path too."""
        path = tmp_path / "scheduler.lock"
        scheduler = self._scheduler(path, iterations=0)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]
        scheduler.request_stop()

        # Bounded so a blocking-flock regression fails instead of hanging.
        results = asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

        assert results == []
        assert_lock_is_free(path)

    def test_stop_requested_mid_run_releases_the_lock(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        scheduler = self._scheduler(path, iterations=0)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]

        async def stop_after_first(iteration: int = 1):
            scheduler.request_stop()
            return ScheduledRunResult(iteration, "artic", 0, 0, 0, 0)

        scheduler.run_once = stop_after_first  # type: ignore[method-assign]
        asyncio.run(scheduler.run_forever())

        assert_lock_is_free(path)

    def test_exception_propagates_and_still_releases(self, tmp_path):
        """B) The original exception must escape unchanged, lock released."""
        path = tmp_path / "scheduler.lock"
        scheduler = self._scheduler(path)

        async def boom(iteration: int = 1):
            raise RuntimeError("iteration exploded")

        scheduler.run_once = boom  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="iteration exploded"):
            asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

        assert_lock_is_free(path)

    def test_cancellation_propagates_and_still_releases(self, tmp_path):
        """C) asyncio.CancelledError escapes and the lock is released."""
        path = tmp_path / "scheduler.lock"
        scheduler = self._scheduler(path, iterations=0)
        entered = asyncio.Event()

        async def hang(iteration: int = 1):
            entered.set()
            await asyncio.sleep(3600)

        scheduler.run_once = hang  # type: ignore[method-assign]

        async def scenario():
            task = asyncio.create_task(scheduler.run_forever())
            # Wait until the lock is actually held before cancelling, so the
            # test never depends on a fixed sleep.
            # Bounded so a regression fails instead of hanging CI.
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert path.exists() is True
            task.cancel()
            # Bounded: a regression that swallowed CancelledError would hang here.
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

        asyncio.run(scenario())

        assert_lock_is_free(path)

    def test_failed_acquisition_does_not_remove_the_other_lock(self, tmp_path):
        """D) A scheduler that never acquired the lock must never release it."""
        path = tmp_path / "scheduler.lock"
        holder = ProcessLock(path)
        holder.acquire()
        try:
            scheduler = self._scheduler(path)
            with pytest.raises(LockUnavailableError):
                asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

            # The holder still excludes a contender: that, not the presence of
            # the file, is what "its lock survived" means.
            third = ProcessLock(path)
            assert_refused(third)

            # And the blocked scheduler did not claim ownership of it.
            scheduler.release()
            assert_refused(ProcessLock(path))
        finally:
            holder.release()

    def test_leftover_file_after_a_hard_crash_is_acquirable(self, tmp_path):
        """E) A hard crash must not wedge the scheduler or grant double ownership.

        No ``finally`` runs on SIGKILL, so the file survives. The kernel already
        dropped the lock, so the next process must be able to take it with no
        PID inspection and no reclamation step.
        """
        path = tmp_path / "scheduler.lock"
        path.write_text("999999999")  # a PID that cannot be running

        scheduler = self._scheduler(path)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]
        # Bounded so a blocking-flock regression fails instead of hanging.
        results = asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

        assert len(results) == 1
        assert_lock_is_free(path)

    def test_recycled_pid_in_a_leftover_file_does_not_wedge(self, tmp_path):
        """A PID that is alive but unrelated must not block acquisition.

        The old design inferred ownership from ``os.kill(pid, 0)`` and consulted
        the PID, so a leftover file whose PID had been recycled looked held
        forever. Ownership is now the kernel lock, so the PID is irrelevant.
        """
        path = tmp_path / "scheduler.lock"
        path.write_text(str(os.getpid()))  # live PID, but not an owner

        lock = ProcessLock(path)
        lock.acquire()  # must not raise, despite the file naming a live PID
        assert lock.held is True
        lock.release()

        assert_lock_is_free(path)


class TestLockOwnershipInvariants:
    """Ownership, counted rather than inferred."""

    def _scheduler(self, lock, *, iterations=1, runner=None):
        config = SimpleNamespace(
            can_schedule=True,
            scheduler_interval_seconds=1,
            scheduler_max_iterations=iterations,
            default_museum="artic",
            default_museum_limit=1,
            can_publish=False,
            pipeline_max_pages=1,
        )
        return Scheduler(
            runner or _StubRunner(),
            None,  # type: ignore[arg-type]
            config,  # type: ignore[arg-type]
            lock=lock,
        )

    @staticmethod
    def _fast_run_once():
        async def run_once(iteration: int = 1):
            return ScheduledRunResult(iteration, "artic", 0, 0, 0, 0)

        return run_once

    def test_one_run_acquires_once_and_releases_once(self, tmp_path):
        """The whole point of the change: a single acquire/release pair."""
        lock = _CountingLock(tmp_path / "scheduler.lock")
        scheduler = self._scheduler(lock)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]

        asyncio.run(scheduler.run_forever())

        assert lock.acquire_calls == 1
        assert lock.release_calls == 1
        assert_lock_is_free(lock.path)

    def test_an_extra_release_by_a_caller_changes_nothing(self, tmp_path):
        """A second owner calling release() is idempotent, not destructive."""
        lock = _CountingLock(tmp_path / "scheduler.lock")
        scheduler = self._scheduler(lock)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]
        asyncio.run(scheduler.run_forever())

        scheduler.release()
        scheduler.release()

        assert_lock_is_free(lock.path)

    def test_disabled_gate_never_takes_the_lock(self, tmp_path):
        """can_schedule is checked before acquire(); a regression would not."""
        from pinterest_art_bot.pipeline.scheduler import ScheduleDisabledError

        lock = _CountingLock(tmp_path / "scheduler.lock")
        config = SimpleNamespace(
            can_schedule=False,
            scheduler_interval_seconds=1,
            scheduler_max_iterations=1,
            default_museum="artic",
            default_museum_limit=1,
            can_publish=False,
            pipeline_max_pages=1,
        )
        scheduler = Scheduler(
            _StubRunner(),
            None,
            config,
            lock=lock,  # type: ignore[arg-type]
        )

        with pytest.raises(ScheduleDisabledError):
            asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

        assert lock.acquire_calls == 0
        assert lock.release_calls == 0
        assert_lock_is_free(lock.path)

    def test_failed_acquisition_never_calls_release(self, tmp_path):
        """Ownership rule: no release for a lock we never took.

        `acquire()` sits outside the try/finally on purpose. This pins that
        placement: a scheduler blocked by a live holder must not touch it.
        """
        path = tmp_path / "scheduler.lock"
        holder = ProcessLock(path)
        holder.acquire()
        spy = _CountingLock(path)
        scheduler = self._scheduler(spy)
        scheduler.run_once = self._fast_run_once()  # type: ignore[method-assign]

        try:
            with pytest.raises(LockUnavailableError):
                asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

            assert spy.acquire_calls == 1
            assert spy.release_calls == 0, "must not release a lock it never acquired"
            # The live holder still excludes a contender.
            assert_refused(ProcessLock(path))
        finally:
            holder.release()

    def test_reconcile_failure_propagates_and_releases(self, tmp_path):
        """`run_once` only guards `runner.run`, so reconcile can raise.

        That exception must escape unchanged AND release the lock — it must not
        be converted into anything that looks like a retryable outcome.
        """
        from pinterest_art_bot.pipeline.models import PipelineRunSummary

        class _AmbiguousRunner:
            pinterest_client = None

            async def run(self, request):
                return PipelineRunSummary(run_id="run_x", museum="artic", publish_ambiguous=1)

        lock = _CountingLock(tmp_path / "scheduler.lock")
        scheduler = self._scheduler(lock, runner=_AmbiguousRunner())

        async def failing_reconcile() -> None:
            raise RuntimeError("reconcile exploded")

        scheduler._reconcile = failing_reconcile  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="reconcile exploded"):
            asyncio.run(asyncio.wait_for(scheduler.run_forever(), timeout=15))

        assert_lock_is_free(lock.path)
