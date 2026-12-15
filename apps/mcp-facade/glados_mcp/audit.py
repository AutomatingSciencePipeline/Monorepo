"""Local audit log: one JSON line per tool call, in a file only the user can read (agentic plan 4.2).

`record` takes a tool name and an error code and nothing else, so arguments, request bodies,
response bodies and the token cannot end up in the file (S-5).

Every line is written by opening the file at its current path, appending and closing again,
while holding a lock file that all facade processes share. No handle outlives a call, so after
the log is rotated (renamed away) the next line goes to the new active file. `rotate` takes the
same lock, so a rotation never meets a half-written line or an open file.
"""
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .errors import ALL_CODES, UPSTREAM_ERROR

# File locking is fcntl on POSIX and msvcrt on Windows; exactly one of the two imports succeeds
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

AUDIT_FILE_NAME = "audit.log"
# The lock is a separate file with a fixed name: the log itself may be renamed by a rotation
LOCK_FILE_SUFFIX = ".lock"

MODE_MANUAL = "manual"
# In manual mode the user approves each call in their MCP host
APPROVED_BY_USER = "user"

# Written before a state-changing call starts, so the attempt is on record even if the call never returns
RESULT_STARTED = "started"
RESULT_OK = "ok"
RESULT_ERROR = "error"


@contextmanager
def _exclusive(lock_path: Path):
    """Hold the lock file exclusively across processes for the duration of the block."""
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        else:
            # Locks the first byte; retries for about ten seconds, then raises OSError
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        yield
    finally:
        # Closing the descriptor releases the lock on both platforms
        os.close(descriptor)


class AuditLog:
    def __init__(self, path: Path):
        self._path = path
        self._lock_path = path.with_name(path.name + LOCK_FILE_SUFFIX)
        # The MCP host may run tools on worker threads; this keeps them from queueing on the file lock
        self._lock = threading.Lock()

    def _append(self, data: bytes) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _exclusive(self._lock_path):
            descriptor = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                # os.open applies the mode only when it creates the file, so tighten an existing file as well.
                # Through the descriptor, not the path: a rotation may rename the file at any moment.
                if hasattr(os, "fchmod"):
                    os.fchmod(descriptor, 0o600)
                if os.write(descriptor, data) != len(data):
                    raise OSError("short write to the audit log")
            finally:
                os.close(descriptor)

    def record(self, tool: str, result: str, error_code: str | None = None, *,
               mode: str = MODE_MANUAL, approved_by: str = APPROVED_BY_USER) -> bool:
        """Append one line. Returns False if it could not be written; never raises."""
        if error_code is not None and error_code not in ALL_CODES:
            error_code = UPSTREAM_ERROR
        line = json.dumps({
            "datetime": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "tool": tool,
            "mode": mode,
            "approved_by": approved_by,
            "result": result,
            "error_code": error_code,
        })
        with self._lock:
            try:
                self._append((line + "\n").encode("utf-8"))
            except OSError:
                return False
        return True

    def rotate(self, archive: Path) -> bool:
        """Move the active log to `archive`; the next line starts a new file. Returns False if it was not moved.

        The move happens under the writers' lock, so no process has the file open while it is renamed.
        An existing archive is never overwritten.
        """
        with self._lock:
            try:
                with _exclusive(self._lock_path):
                    if archive.exists():
                        return False
                    os.rename(self._path, archive)
            except OSError:
                return False
        return True
