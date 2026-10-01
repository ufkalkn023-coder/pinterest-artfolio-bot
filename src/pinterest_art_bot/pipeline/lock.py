"""Single-instance lock for the scheduler.

Two schedulers sharing one state database would double the museum traffic and
produce two independent run streams. Reservations stop a *double write*, but not
the waste or the confusing history, so the loop refuses to start when another
live process already holds the lock.

OWNERSHIP MODEL
---------------
Ownership is an exclusive advisory lock (``fcntl.flock``) held on an open file
description, not a property of the file path. The kernel drops the lock when the
descriptor is closed *or when the process dies for any reason*, including
SIGKILL and power loss.

That choice closes both race classes:

* **Release cannot destroy another owner's lock.** Releasing only closes this
  instance's descriptor. Nothing is unlinked, so there is no
  ``check owner -> other process replaces path -> unlink the replacement``
  window. A PID-file design cannot avoid that window while still unlinking.
* **No stale-PID reclamation is needed.** Liveness used to be inferred from
  ``os.kill(pid, 0)``, which required unlinking a stale file and re-creating it
  -- a check-then-act window where a contender could surface a bare
  ``FileExistsError`` or delete the winner's fresh lock. The kernel answers
  "is anyone holding this?" directly, so that entire failure mode is gone. It
  also removes the PID-reuse hazard, where a recycled PID could make a stale
  lock look permanently alive and wedge the scheduler.

PRECISE GUARANTEE: at most one owner *per open file description*, i.e. at most
one owner per inode. That is NOT the same as per path. If something outside this
module unlinks the lock file while an instance holds it, the next acquirer
creates a new inode and legitimately locks that one, and both then hold
exclusive locks on different inodes. Neither is wrong by its own contract, and
neither can detect the other. This module therefore never unlinks the file (see
CONSEQUENCES), and deleting the lock file by hand while a scheduler runs is the
one way to end up with two. A PID-file design fails the same way, and worse: it
also lets the displaced owner delete the new owner's file.

CONSEQUENCES
------------
* The lock file PERSISTS after release. **File existence does not mean
  ownership** -- ``lock.held`` does. The file is a stable rendezvous point and a
  PID breadcrumb, nothing more.
* Nothing may unlink the lock file while it can be held. Unlinking an
  open-but-locked path would let a second process create a fresh inode and
  acquire a *concurrent* lock, so this module never unlinks it.

OPERATIONAL HAZARD
------------------
Because the file persists, "delete the leftover lock file" is a plausible manual
or deploy-script step. Doing that while a scheduler is running yields two
concurrent schedulers, because the file is a rendezvous point rather than an
ownership token. Do not remove it while the scheduler may be running.

MIXED VERSIONS
--------------
An *older* build (the former PID-file design) holds the path via
``O_CREAT|O_EXCL`` and takes no ``flock``, so a newer build will happily flock
the same inode and both would run. The reverse is safe: old code reads the new
holder's live PID and refuses. So a deploy that overlaps versions can briefly
run two schedulers. Deploy scheduler changes with the old process stopped.

POSIX only (``fcntl``). The project already depended on POSIX-only ``os.kill``
and CI runs on ubuntu; a Windows port would need ``msvcrt.locking``. If
``flock`` is unavailable the failure is fail-closed: a raw ``OSError`` escapes
rather than silently degrading to an unsynchronised lock.
"""

from __future__ import annotations

import errno
import fcntl
import os
from dataclasses import dataclass, field
from pathlib import Path

import structlog

logger = structlog.get_logger()


class LockUnavailableError(RuntimeError):
    """Raised when another live process already holds the lock."""


@dataclass
class ProcessLock:
    """An exclusive single-instance lock over a stable lock file."""

    path: Path
    # init=False keeps the descriptor out of the constructor, so neither
    # ProcessLock(path, fd) nor dataclasses.replace() can forge a second handle
    # over a live descriptor. __reduce__ blocks pickling for the same reason.
    _fd: int | None = field(default=None, init=False, repr=False)

    @property
    def held(self) -> bool:
        """Whether this instance currently holds the lock."""
        return self._fd is not None

    def acquire(self) -> None:
        """Take the lock, or raise ``LockUnavailableError`` if another owner has it.

        Non-blocking: returns as soon as the kernel reports contention, never
        spins and never waits.
        """
        if self._fd is not None:
            # Already held here. Re-acquiring cannot make ownership safer, and
            # a second descriptor for this instance would contend with itself.
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        # O_CREAT without O_EXCL: the file is expected to already exist, and
        # exclusivity comes from flock, not from file creation.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.EACCES, errno.EAGAIN):
                raise LockUnavailableError(
                    f"Another pinterest-art-bot scheduler is already running "
                    f"(pid {self.holder_pid()}, lock {self.path})."
                ) from None
            raise
        except BaseException:
            # e.g. KeyboardInterrupt between open and flock. Never leave a
            # descriptor holding the lock that this instance does not track.
            os.close(fd)
            raise

        self._fd = fd
        try:
            self._stamp_owner()
            logger.info("scheduler_lock_acquired", lock=str(self.path), pid=os.getpid())
        except BaseException:
            # acquire() has not returned, so its caller cannot yet own cleanup.
            # In particular, interruption of the diagnostic stamp or a logging
            # failure must not strand a successfully acquired kernel lock.
            self._fd = None
            os.close(fd)
            raise

    def release(self) -> None:
        """Release the lock if held. Idempotent, and safe when not held."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        # Clear before closing, deliberately: a second close of an already-closed
        # descriptor number could land on an unrelated, recycled fd. The trade-off
        # is that a failed close leaves us unable to retry, so it is logged loudly.
        try:
            # Closing drops this open file description's advisory lock. The file
            # is deliberately left in place: it is not an ownership token, and
            # unlinking it could let a second process take the same name.
            os.close(fd)
        except OSError as e:
            # Deliberately NOT re-raised. release() runs inside run_forever's
            # finally, where raising would replace the in-flight exception (or
            # turn a CancelledError into an OSError). On Linux a close that
            # fails other than EBADF has already released the descriptor, so
            # ownership really is gone and the only loss is this log line.
            logger.error("scheduler_lock_close_failed", lock=str(self.path), error=str(e))
            return
        logger.info("scheduler_lock_released", lock=str(self.path))

    def holder_pid(self) -> int | None:
        """PID recorded in the lock file, for diagnostics only.

        Never used to decide ownership -- the kernel lock is authoritative, so
        PID reuse cannot mislead this implementation.
        """
        try:
            return int(self.path.read_text().strip())
        except (OSError, ValueError):
            return None

    def _stamp_owner(self) -> None:
        """Record the current PID as a diagnostic breadcrumb.

        Best-effort by design. The PID is diagnostics only, so an I/O error
        leaves a stale breadcrumb. Other failures propagate through acquire(),
        which releases the lock before letting them escape.
        """
        assert self._fd is not None
        payload = f"{os.getpid()}\n".encode()
        try:
            # Write first, then truncate to length: a concurrent reader sees the
            # old or the new value, never a truncated empty file.
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, payload)
            os.ftruncate(self._fd, len(payload))
        except OSError as e:
            logger.warning("scheduler_lock_stamp_failed", lock=str(self.path), error=str(e))

    def __copy__(self) -> ProcessLock:
        """Refuse to copy.

        A copy would share this instance's file descriptor, so the copy would
        report ``held`` and its ``release()`` would drop the real owner's lock.
        Failing loudly is the only safe answer.
        """
        raise TypeError("ProcessLock cannot be copied: a copy would share its file descriptor.")

    def __deepcopy__(self, memo: dict[int, object]) -> ProcessLock:
        raise TypeError("ProcessLock cannot be deep-copied.")

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("ProcessLock cannot be pickled: a copy would share its file descriptor.")

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
