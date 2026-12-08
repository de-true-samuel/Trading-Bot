"""Cross-platform single-instance OS file lock with PID tracking."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import IO, Any


class InstanceAlreadyRunningError(RuntimeError):
    """Raised when another daemon instance already holds the lock file."""


class InstanceLock:
    """Exclusive non-blocking OS file lock preventing concurrent bot daemons."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh: IO[str] | None = None

    def acquire(self) -> None:
        """Acquire exclusive lock or raise InstanceAlreadyRunningError."""
        if self._fh is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise InstanceAlreadyRunningError(
                        f"another bot instance already holds lock: {self.lock_path}"
                    ) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise InstanceAlreadyRunningError(
                        f"another bot instance already holds lock: {self.lock_path}"
                    ) from exc

            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            self._fh = fh
        except Exception:
            fh.close()
            raise

    def release(self) -> None:
        """Release OS file lock and close handle."""
        if self._fh is None:
            return
        fh = self._fh
        self._fh = None
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()
