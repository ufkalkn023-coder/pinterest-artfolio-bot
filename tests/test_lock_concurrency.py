"""Concurrency and ownership tests for the single-instance lock.

The lock's ownership model is an advisory kernel lock bound to an open file
description. These tests attack that model at the filesystem level: real
descriptors, real `flock` contention, a real forked process killed with SIGKILL,
and real threads released from a barrier. The only waits are bounded: barriers,
`select` timeouts, and an event the winner waits on.
"""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import threading

import pytest

from pinterest_art_bot.pipeline import lock as lock_module
from pinterest_art_bot.pipeline.lock import LockUnavailableError, ProcessLock
from tests.conftest import assert_lock_is_free, assert_refused


class _RecordingLogger:
    """Stand-in for the module logger.

    Asserting on structlog's global capture is unreliable: an earlier test
    reconfigures structlog for the whole process, so capture_logs() silently
    stops seeing events depending on ordering. Patching the module's own logger
    is order-independent.
    """

    def __init__(self) -> None:
        self.events: list[str] = []

    def _record(self, event: str, **kwargs: object) -> None:
        self.events.append(event)

    info = warning = error = debug = _record


SPAWN_TIMEOUT = 10.0


def _make_scheduler(lock, *, iterations: int = 1):
    """A Scheduler around an injected lock, with the pipeline never reached."""
    from types import SimpleNamespace

    from pinterest_art_bot.pipeline.scheduler import Scheduler

    config = SimpleNamespace(
        can_schedule=True,
        scheduler_interval_seconds=1,
        scheduler_max_iterations=iterations,
        default_museum="artic",
        default_museum_limit=1,
        can_publish=False,
        pipeline_max_pages=1,
    )
    return Scheduler(_StubRunner(), None, config, lock=lock)  # type: ignore[arg-type]


class _StubRunner:
    pinterest_client = None

    async def run(self, request):
        raise AssertionError("these tests must not reach the pipeline")


class TestSimultaneousAcquisition:
    """Two contenders must not both succeed."""

    def test_only_one_of_two_threaded_contenders_wins(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        barrier = threading.Barrier(2, timeout=SPAWN_TIMEOUT)
        outcomes: list[str] = []
        guard = threading.Lock()
        # The winner holds ownership until the loser has recorded its outcome, so
        # the loser always races a live owner. No sleep, so no flake.
        loser_done = threading.Event()
        errors: list[BaseException] = []

        def contend() -> None:
            lock = ProcessLock(path)
            barrier.wait()  # release both threads at the same moment
            try:
                lock.acquire()
            except LockUnavailableError:
                with guard:
                    outcomes.append("refused")
                loser_done.set()
            else:
                with guard:
                    outcomes.append("acquired")
                if not loser_done.wait(timeout=SPAWN_TIMEOUT):
                    # pytest.fail inside a thread is swallowed by
                    # threading.excepthook, so record it and assert below.
                    errors.append(AssertionError("loser never recorded an outcome"))
                lock.release()

        threads = [threading.Thread(target=contend) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=SPAWN_TIMEOUT)
            assert not t.is_alive(), "contender thread hung"

        assert not errors, f"thread error: {errors}"
        assert sorted(outcomes) == ["acquired", "refused"], (
            f"exactly one owner expected, got {outcomes}"
        )
        assert_lock_is_free(path)

    def test_many_contenders_yield_exactly_one_owner(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        count = 8
        barrier = threading.Barrier(count, timeout=SPAWN_TIMEOUT)
        acquired: list[int] = []
        refused: list[int] = []
        guard = threading.Lock()
        all_recorded = threading.Event()
        errors: list[BaseException] = []

        def record(index: int, won: bool) -> None:
            """Record an outcome and release the winner once all have answered.

            The event must be set by whichever contender completes last, which may
            be the winner, so it is set from here in both branches.
            """
            with guard:
                (acquired if won else refused).append(index)
                if len(acquired) + len(refused) == count:
                    all_recorded.set()

        def contend(index: int) -> None:
            lock = ProcessLock(path)
            barrier.wait()
            try:
                lock.acquire()
            except LockUnavailableError:
                record(index, won=False)
                return
            record(index, won=True)
            # Hold ownership until every other contender has been answered, so
            # nobody can observe the lock free mid-test.
            if not all_recorded.wait(timeout=SPAWN_TIMEOUT):
                # Record rather than pytest.fail: an exception raised in a
                # thread does not fail the pytest run.
                errors.append(AssertionError("contenders did not all record an outcome"))
            lock.release()

        threads = [threading.Thread(target=contend, args=(i,)) for i in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=SPAWN_TIMEOUT)
            assert not t.is_alive()

        assert not errors, f"thread error: {errors}"
        assert len(acquired) == 1, f"expected one owner, got {acquired}"
        assert len(refused) == count - 1

    def test_contention_always_reports_the_lock_domain_error(self, tmp_path):
        """Every refusal must be LockUnavailableError, never an incidental OS error.

        This enforces the caller-visible contract. It cannot and does not
        re-prove the old reclaim race: that unlink-then-recreate sequence no
        longer exists, so there is no window left to provoke. What replaced it
        is `test_lock_module_never_unlinks_the_rendezvous_file`.
        """
        path = tmp_path / "scheduler.lock"
        holder = ProcessLock(path)
        holder.acquire()
        try:
            for _ in range(20):
                assert_refused(ProcessLock(path))
        finally:
            holder.release()

    def test_errno_is_eacces_or_eagain_under_contention(self, tmp_path):
        """Pins which kernel refusal we translate, so the mapping is deliberate."""
        path = tmp_path / "scheduler.lock"
        holder = ProcessLock(path)
        holder.acquire()
        try:
            contender = ProcessLock(path)
            # Reproduce the raw kernel refusal to confirm our mapping covers it.
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                import fcntl

                with pytest.raises(OSError) as raw:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                assert raw.value.errno in (errno.EACCES, errno.EAGAIN)
            finally:
                os.close(fd)

            assert_refused(contender)
        finally:
            holder.release()


class TestReleaseOwnershipSafety:
    """A release must only ever affect the instance that acquired."""

    def test_delayed_release_does_not_disturb_a_new_owner(self, tmp_path):
        """The dangerous replacement scenario, exercised for real.

        A acquires. While A still believes it holds the lock, the path is
        replaced -- which is exactly what the old implementation did internally
        during stale-PID reclaim, and what any external cleanup can still do.
        B becomes the legitimate owner of the new path. A then releases.

        A's cleanup must not reach B: A only closes its own descriptor, so B
        keeps ownership and a third contender is still refused. A release-by-path
        implementation unlinks B's lock here and lets a third contender in.
        """
        path = tmp_path / "scheduler.lock"
        a = ProcessLock(path)
        a.acquire()
        assert a.held is True

        # The path is replaced while A's descriptor still points at the old
        # (now unlinked) inode. B legitimately owns the new one.
        path.unlink()
        b = ProcessLock(path)
        b.acquire()
        assert b.held is True

        a.release()  # A's cleanup, while A still thought it owned the lock.

        assert b.held is True, "A's release must not invalidate B's ownership"

        # The decisive assertion: B's lock must still exclude a third owner.
        # Under a release-by-path implementation A just deleted B's file, so
        # this acquisition would succeed and two schedulers would run at once.
        assert_refused(ProcessLock(path))

        b.release()
        assert_lock_is_free(path)

    def test_release_by_a_never_acquired_instance_is_harmless(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        owner = ProcessLock(path)
        owner.acquire()
        try:
            bystander = ProcessLock(path)
            bystander.release()  # never acquired anything

            assert owner.held is True
        finally:
            owner.release()

    def test_repeated_release_stays_idempotent(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        for _ in range(5):
            lock.release()
            assert lock.held is False
        assert_lock_is_free(path)

    def test_lock_module_never_unlinks_the_rendezvous_file(self):
        """The replacement for the old reclaim path: there is no unlink in it.

        The old race needed a read-PID -> unlink -> O_EXCL sequence. With that
        sequence gone there is no window to provoke, so the guarantee is asserted
        structurally on the source: nothing in the module removes the file.
        """
        import ast
        import inspect

        import pinterest_art_bot.pipeline.lock as module

        tree = ast.parse(inspect.getsource(module))
        called = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        referenced = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}

        # Parsed rather than grepped: the docstrings deliberately NAME these
        # operations while explaining why they are gone, so a text search would
        # match its own documentation.
        for forbidden in ("unlink", "remove", "rmdir"):
            assert forbidden not in called, f"lock module must never call {forbidden}()"
        assert "O_EXCL" not in referenced, "lock module must not use O_EXCL"

    def test_lock_file_is_never_unlinked_by_the_lock(self, tmp_path):
        """Unlinking a locked path would let a second process take the name.

        The module must not remove the rendezvous file; existence does not mean
        ownership, and removing it could create concurrent ownership.
        """
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        assert path.exists()
        lock.release()
        assert path.exists(), "the lock file must survive release"
        assert_lock_is_free(path)

    def test_owner_can_reacquire_after_release(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        lock.release()
        lock.acquire()  # idempotent acquire on a released instance
        assert lock.held is True
        lock.release()
        assert_lock_is_free(path)

    def test_double_acquire_on_one_instance_does_not_double_own(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        lock.acquire()  # must not create a second, self-contending descriptor
        assert lock.held is True
        lock.release()
        assert_lock_is_free(path)


class TestHardCrash:
    """Process death must not wedge the lock nor allow double ownership."""

    def test_sigkilled_owner_releases_the_lock(self, tmp_path):
        """A real SIGKILL drops the kernel lock; the parent can then take it."""
        path = tmp_path / "scheduler.lock"

        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            os.close(read_fd)
            try:
                lock = ProcessLock(path)
                lock.acquire()  # never released: emulates a hard kill
                os.write(write_fd, b"1")
                os.close(write_fd)
                # Block forever; the parent kills us while we hold the lock.
                signal.pause()
            finally:
                os._exit(0)

        os.close(write_fd)
        try:
            # Bounded: if acquire() ever regressed to a BLOCKING lock, the child
            # would never reach this write and CI would hang instead of failing.
            import select

            ready, _, _ = select.select([read_fd], [], [], SPAWN_TIMEOUT)
            assert ready, "child never acquired the lock (blocking lock regression?)"
            assert os.read(read_fd, 1) == b"1"
        finally:
            os.close(read_fd)

        try:
            # While the child holds it, we must be refused.
            assert_refused(ProcessLock(path))
        finally:
            # Always kill and reap, even if an assertion above fails: the child
            # blocks in signal.pause() forever and would be orphaned otherwise.
            os.kill(pid, signal.SIGKILL)
            # A killed child stays a zombie until reaped, and os.kill(pid, 0)
            # still succeeds for a zombie. waitpid is the deterministic sync.
            os.waitpid(pid, 0)

        # The kernel released the lock with the process. Acquisition must work.
        recovered = ProcessLock(path)
        recovered.acquire()
        assert recovered.held is True
        recovered.release()
        assert_lock_is_free(path)

    def test_live_owner_still_blocks_after_a_crash_recovery_cycle(self, tmp_path):
        """A reclaimed lock must not admit a second owner while held."""
        path = tmp_path / "scheduler.lock"
        first = ProcessLock(path)
        first.acquire()
        second = ProcessLock(path)
        assert_refused(second)
        first.release()
        second.acquire()
        third = ProcessLock(path)
        assert_refused(third)
        second.release()
        assert_lock_is_free(path)


class TestLockFileSemantics:
    """The file is a rendezvous point and a breadcrumb, not an ownership token."""

    def test_pid_is_recorded_for_diagnostics(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        assert lock.holder_pid() == os.getpid()
        assert path.read_text().strip() == str(os.getpid())
        lock.release()

    def test_pid_is_refreshed_when_a_new_owner_takes_over(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        path.write_text("424242")
        lock = ProcessLock(path)
        lock.acquire()
        assert lock.holder_pid() == os.getpid()
        lock.release()

    def test_unreadable_pid_does_not_block_acquisition(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        path.write_text("not a pid")
        lock = ProcessLock(path)
        lock.acquire()  # ownership is the kernel lock, not the text
        assert lock.held is True
        lock.release()

    def test_lock_file_records_no_pii_or_secrets(self, tmp_path):
        """The file holds a PID only. Nothing else may be written to it."""
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        content = path.read_text().strip()
        lock.release()
        assert content.isdigit()
        assert len(content) <= 12

    def test_missing_parent_directory_is_created(self, tmp_path):
        path = tmp_path / "nested" / "deeper" / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        assert path.exists()
        lock.release()

    def test_context_manager_releases(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        with ProcessLock(path) as lock:
            assert lock.held is True
        assert_lock_is_free(path)


class TestLockHandleIntegrity:
    """A handle must not be copyable, and must never lie about ownership."""

    def test_copying_a_lock_is_refused(self, tmp_path):
        """A copy would share the fd and could drop the real owner's lock."""
        import copy

        lock = ProcessLock(tmp_path / "scheduler.lock")
        lock.acquire()
        try:
            with pytest.raises(TypeError, match="cannot be copied"):
                copy.copy(lock)
            with pytest.raises(TypeError):
                copy.deepcopy(lock)
            # The refused copies changed nothing about the real owner.
            assert lock.held is True
            assert_refused(ProcessLock(lock.path))
        finally:
            lock.release()
        assert_lock_is_free(lock.path)

    def test_forging_a_handle_over_a_live_fd_is_refused(self, tmp_path):
        """The descriptor is not a constructor argument, so it cannot be forged."""
        path = tmp_path / "scheduler.lock"
        owner = ProcessLock(path)
        owner.acquire()
        try:
            with pytest.raises(TypeError):
                ProcessLock(path, owner._fd)  # type: ignore[call-arg]
        finally:
            owner.release()
        assert_lock_is_free(path)

    def test_dataclasses_replace_yields_an_unheld_handle_not_a_shared_fd(self, tmp_path):
        """`replace()` cannot share the descriptor, so it cannot be a second owner."""
        import dataclasses

        path = tmp_path / "scheduler.lock"
        owner = ProcessLock(path)
        owner.acquire()
        try:
            clone = dataclasses.replace(owner)
            # Safe precisely because the descriptor is init=False: the clone is a
            # brand-new, unheld handle rather than a second view of the real one.
            assert clone.held is False
            clone.release()  # a no-op; must not touch the owner's lock
            assert owner.held is True
            assert_refused(ProcessLock(path))
        finally:
            owner.release()

    def test_pickling_a_lock_is_refused(self, tmp_path):
        import pickle

        lock = ProcessLock(tmp_path / "scheduler.lock")
        lock.acquire()
        try:
            with pytest.raises(TypeError, match="cannot be pickled"):
                pickle.dumps(lock)
        finally:
            lock.release()

    def test_held_is_false_before_acquire_and_after_release(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        assert lock.held is False
        lock.acquire()
        assert lock.held is True
        lock.release()
        assert lock.held is False


class TestRendezvousInodeStability:
    """The lock file's inode must be the same object throughout a run."""

    def test_inode_is_unchanged_acquire_and_release(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        assert not path.exists()

        lock = ProcessLock(path)
        lock.acquire()
        inode_while_held = os.stat(path).st_ino
        lock.release()
        inode_after_release = os.stat(path).st_ino

        assert inode_while_held == inode_after_release, (
            "the rendezvous inode was swapped; a second owner could now exist"
        )

    def test_inode_survives_repeated_acquire_cycles(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        inodes = set()
        for _ in range(4):
            lock = ProcessLock(path)
            lock.acquire()
            inodes.add(os.stat(path).st_ino)
            lock.release()
        assert len(inodes) == 1, "the lock file must never be recreated"

    def test_a_second_owner_reuses_the_same_inode(self, tmp_path):
        """Taking over after a clean release must not create a new file."""
        path = tmp_path / "scheduler.lock"
        first = ProcessLock(path)
        first.acquire()
        inode = os.stat(path).st_ino
        first.release()

        second = ProcessLock(path)
        second.acquire()
        assert os.stat(path).st_ino == inode
        second.release()


class TestInfrastructureFailureTaxonomy:
    """Real infrastructure errors must not masquerade as contention."""

    def test_flock_unsupported_raises_oserror_not_lockunavailable(self, tmp_path, monkeypatch):
        """A filesystem without lock support fails closed, loudly."""
        import fcntl

        path = tmp_path / "scheduler.lock"

        def unsupported(fd, operation):
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(fcntl, "flock", unsupported)
        lock = ProcessLock(path)

        with pytest.raises(OSError) as exc:
            lock.acquire()

        assert not isinstance(exc.value, LockUnavailableError)
        assert exc.value.errno == errno.ENOLCK
        # The descriptor must not be leaked, and we must not claim ownership.
        assert lock.held is False
        # And the lock was never taken, so it is acquirable.
        monkeypatch.undo()
        again = ProcessLock(path)
        again.acquire()
        again.release()

    def test_keyboard_interrupt_during_acquire_leaks_no_phantom_lock(self, tmp_path, monkeypatch):
        """A non-OSError between open and flock must not strand the lock."""
        import fcntl

        path = tmp_path / "scheduler.lock"

        def interrupted(fd, operation):
            raise KeyboardInterrupt

        monkeypatch.setattr(fcntl, "flock", interrupted)
        lock = ProcessLock(path)

        with pytest.raises(KeyboardInterrupt):
            lock.acquire()

        # Not held, and no descriptor is still holding the kernel lock.
        assert lock.held is False
        monkeypatch.undo()
        other = ProcessLock(path)
        other.acquire()  # would block/fail if a phantom lock had been left
        other.release()


class TestBreadcrumbIsBestEffort:
    """The PID is diagnostics only; writing it must never fail an acquire."""

    @pytest.mark.parametrize("stage", ["stamp", "log"])
    def test_failure_after_flock_releases_ownership(self, tmp_path, monkeypatch, stage):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        if stage == "stamp":

            def interrupt(fd, payload):
                raise KeyboardInterrupt

            monkeypatch.setattr(os, "write", interrupt)
            error = KeyboardInterrupt
        else:

            def fail_log(event, **kwargs):
                raise RuntimeError("logging failed")

            monkeypatch.setattr(lock_module.logger, "info", fail_log)
            error = RuntimeError
        try:
            with pytest.raises(error):
                lock.acquire()
            assert not lock.held, "acquire raised after taking a lock it did not release"
        finally:
            monkeypatch.undo()
            lock.release()
        assert_lock_is_free(lock.path)

    async def test_overlapping_scheduler_calls_cannot_release_the_running_loop(self, tmp_path):
        from pinterest_art_bot.pipeline.scheduler import ScheduledRunResult

        lock = ProcessLock(tmp_path / "scheduler.lock")
        scheduler = _make_scheduler(lock)
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def run_once(iteration=1):
            entered.set()
            await finish.wait()
            return ScheduledRunResult(iteration, "artic", 0, 0, 0, 0)

        scheduler.run_once = run_once
        first = asyncio.create_task(scheduler.run_forever())
        second = None
        try:
            await asyncio.wait_for(entered.wait(), SPAWN_TIMEOUT)
            second = asyncio.create_task(scheduler.run_forever())
            await asyncio.sleep(0)
            assert second.done(), "overlapping call started a second scheduler loop"
            with pytest.raises(RuntimeError, match="already running"):
                await second
            assert_refused(ProcessLock(lock.path))
            finish.set()
            await asyncio.wait_for(first, SPAWN_TIMEOUT)
            assert_lock_is_free(lock.path)
            # A completed Scheduler remains reusable.
            assert len(await scheduler.run_forever()) == 1
        finally:
            finish.set()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)

    def test_stamp_failure_does_not_wedge_the_lock(self, tmp_path, monkeypatch):
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        monkeypatch.setattr(
            os,
            "ftruncate",
            lambda fd, length: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")),
        )
        lock.acquire()  # must succeed despite the breadcrumb failing
        assert lock.held is True
        monkeypatch.undo()
        assert_refused(ProcessLock(path))  # and it really is held
        lock.release()
        assert_lock_is_free(path)

    def test_stamp_failure_is_logged(self, tmp_path, monkeypatch):
        recorder = _RecordingLogger()
        monkeypatch.setattr(lock_module, "logger", recorder)
        lock = ProcessLock(tmp_path / "scheduler.lock")
        monkeypatch.setattr(
            os,
            "lseek",
            lambda fd, off, whence: (_ for _ in ()).throw(OSError(errno.EIO, "io")),
        )
        lock.acquire()
        assert "scheduler_lock_stamp_failed" in recorder.events
        lock.release()

    def test_pid_is_never_wrong_for_a_concurrent_reader(self, tmp_path):
        """A reader racing a re-stamp must never see a wrong or torn PID.

        The breadcrumb is written then truncated to length, so a concurrent
        reader sees the old value, the new value, or a longer stale tail --
        never a different process's PID and never a half-written one. A real
        reader thread runs throughout, which is what makes this able to fail.
        """
        path = tmp_path / "scheduler.lock"
        path.write_text("999999999\n")  # a longer previous value

        lock = ProcessLock(path)
        lock.acquire()
        seen: list[object] = []
        stop = threading.Event()
        guard = threading.Lock()

        def read_loop() -> None:
            probe = ProcessLock(path)
            while not stop.is_set():
                value = probe.holder_pid()
                with guard:
                    seen.append(value)
                    # 999999999 is 9 chars; our PID is shorter, so a reader that
                    # saw a torn write would surface a wrong number here.
                    assert value in (None, os.getpid(), 999999999), value

        reader = threading.Thread(target=read_loop, daemon=True)
        reader.start()
        try:
            for _ in range(50):  # re-stamp repeatedly while the reader runs
                lock._stamp_owner()
        finally:
            stop.set()
            reader.join(timeout=SPAWN_TIMEOUT)
            lock.release()

        assert seen, "the reader never sampled the file"
        assert os.getpid() in seen, "the reader never observed the owner"
        assert_lock_is_free(path)


class TestForkInterop:
    """Forked children must not silently inherit or steal ownership."""

    def test_parent_keeps_ownership_when_a_forked_child_exits(self, tmp_path):
        """A child inherits the fd, but the lock lives until the LAST close.

        This is the property most easily broken by a future close-on-exec or
        exit-time-cleanup change, so it is pinned explicitly.
        """
        path = tmp_path / "scheduler.lock"
        parent_lock = ProcessLock(path)
        parent_lock.acquire()

        pid = os.fork()
        if pid == 0:  # child: exit immediately, closing its inherited copy
            os._exit(0)

        os.waitpid(pid, 0)  # the child is fully gone
        try:
            assert parent_lock.held is True
            # The parent is still the sole owner: a contender must be refused.
            assert_refused(ProcessLock(path))
        finally:
            parent_lock.release()
        assert_lock_is_free(path)

    def test_child_cannot_acquire_while_parent_holds(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        parent_lock = ProcessLock(path)
        parent_lock.acquire()
        read_fd, write_fd = os.pipe()
        try:
            pid = os.fork()
            if pid == 0:  # child
                os.close(read_fd)
                try:
                    ProcessLock(path).acquire()
                except LockUnavailableError:
                    os.write(write_fd, b"r")  # refused, as it must be
                else:
                    os.write(write_fd, b"a")  # would be double ownership
                finally:
                    os.close(write_fd)
                    os._exit(0)

            os.close(write_fd)
            try:
                import select

                ready, _, _ = select.select([read_fd], [], [], SPAWN_TIMEOUT)
                assert ready, "child never answered (blocking lock regression?)"
                assert os.read(read_fd, 1) == b"r", "child must not acquire a held lock"
            finally:
                os.close(read_fd)
            os.waitpid(pid, 0)
        finally:
            parent_lock.release()


class TestFailurePaths:
    """The remaining error branches must behave, not surprise."""

    def test_close_failure_is_logged_and_swallowed(self, tmp_path, monkeypatch):
        """release() must not raise: it runs inside a finally block.

        A raise there would replace the in-flight exception, or convert a
        CancelledError into an OSError. The descriptor number is cleared first
        on purpose -- a second close of an already-closed number could land on an
        unrelated, recycled descriptor -- so the failure is logged instead.
        """
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        recorder = _RecordingLogger()
        monkeypatch.setattr(lock_module, "logger", recorder)
        real_close = os.close
        target = lock._fd
        closed: list[int] = []

        def failing_close(fd):
            # Scoped to this lock's descriptor: patching os.close globally would
            # also intercept unrelated closes elsewhere in the test session.
            if fd != target:
                return real_close(fd)
            closed.append(fd)
            real_close(fd)
            raise OSError(errno.EIO, "close failed")

        monkeypatch.setattr(os, "close", failing_close)
        try:
            lock.release()  # must NOT raise
            assert "scheduler_lock_close_failed" in recorder.events
        finally:
            monkeypatch.undo()

        assert closed, "the descriptor must still have been closed"
        assert lock.held is False
        again = ProcessLock(path)
        again.acquire()  # the kernel lock went with the descriptor
        again.release()

    def test_close_failure_does_not_mask_the_original_exception(self, tmp_path, monkeypatch):
        """The 4ca97e5 contract: the original error must still propagate."""
        lock = ProcessLock(tmp_path / "scheduler.lock")
        real_close = os.close
        scheduler = _make_scheduler(lock)
        target: int | None = None
        closed: list[int] = []

        def failing_close(fd):
            if fd != target:
                return real_close(fd)
            closed.append(fd)
            real_close(fd)
            raise OSError(errno.EIO, "close failed")

        async def boom(iteration=1):
            nonlocal target
            target = lock._fd
            raise RuntimeError("iteration exploded")

        scheduler.run_once = boom
        monkeypatch.setattr(os, "close", failing_close)
        try:
            with pytest.raises(RuntimeError, match="iteration exploded"):
                asyncio.run(scheduler.run_forever())
        finally:
            monkeypatch.undo()
        assert closed, "the scheduler's close failure must actually be injected"

    def test_close_failure_does_not_mask_cancellation(self, tmp_path, monkeypatch):
        """A failing close must not turn a CancelledError into an OSError.

        release() runs in run_forever's finally, so raising there would replace
        whatever was in flight. This is the cancellation half of that contract.
        """
        lock = ProcessLock(tmp_path / "scheduler.lock")
        real_close = os.close
        scheduler = _make_scheduler(lock, iterations=0)
        target: int | None = None
        closed: list[int] = []

        def failing_close(fd):
            if fd != target:
                return real_close(fd)
            closed.append(fd)
            real_close(fd)
            raise OSError(errno.EIO, "close failed")

        entered = asyncio.Event()

        async def hang(iteration=1):
            nonlocal target
            target = lock._fd
            entered.set()
            await asyncio.sleep(3600)

        scheduler.run_once = hang
        monkeypatch.setattr(os, "close", failing_close)
        try:

            async def scenario():
                task = asyncio.create_task(scheduler.run_forever())
                await asyncio.wait_for(entered.wait(), timeout=SPAWN_TIMEOUT)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=SPAWN_TIMEOUT)

            asyncio.run(scenario())
        finally:
            monkeypatch.undo()
        assert closed, "the scheduler's close failure must actually be injected"
        assert_lock_is_free(lock.path)

    def test_holder_pid_is_none_when_the_file_is_unreadable(self, tmp_path):
        lock = ProcessLock(tmp_path / "scheduler.lock")
        assert lock.holder_pid() is None, "no file yet"

        lock.path.write_text("not a pid")
        assert lock.holder_pid() is None

    def test_holder_pid_is_none_when_the_file_vanished(self, tmp_path):
        path = tmp_path / "scheduler.lock"
        lock = ProcessLock(path)
        lock.acquire()
        path.unlink()
        assert lock.holder_pid() is None
        lock.release()
