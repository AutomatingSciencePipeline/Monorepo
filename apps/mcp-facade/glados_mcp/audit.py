"""Local audit log: one JSON line per tool call, in a file only the user can read (agentic plan 4.2).

`record` takes a tool name and an error code and nothing else, so arguments, request bodies,
response bodies and the token cannot end up in the file (S-5).
"""
import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from .errors import ALL_CODES, UPSTREAM_ERROR

AUDIT_FILE_NAME = "audit.log"
LOGGER_NAME = "glados_mcp.audit"

MODE_MANUAL = "manual"
# In manual mode the user approves each call in their MCP host
APPROVED_BY_USER = "user"

# Written before a state-changing call starts, so the attempt is on record even if the call never returns
RESULT_STARTED = "started"
RESULT_OK = "ok"
RESULT_ERROR = "error"


class _RaisingFileHandler(logging.FileHandler):
    def handleError(self, record):
        # logging normally swallows write errors; the caller has to know when a line was not written
        raise  # pylint: disable=misplaced-bare-raise


class AuditLog:
    def __init__(self, path: Path):
        self._path = path
        # A private logger with no parent, so audit lines never propagate to stderr or another handler
        self._logger = logging.Logger(LOGGER_NAME, level=logging.INFO)
        self._handler = None
        # The MCP host may run tools on worker threads; opening the file twice would duplicate every line
        self._lock = threading.Lock()

    def _open(self) -> None:
        if self._handler is not None:
            return
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # os.open applies the mode only when it creates the file, so tighten an existing file as well
        os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
        os.chmod(self._path, 0o600)
        handler = _RaisingFileHandler(self._path, mode="a", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(handler)
        self._handler = handler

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
                self._open()
                self._logger.info(line)
                self._handler.flush()
            except (OSError, ValueError):
                # Drop the handler so the next call tries to open the file again
                self._close()
                return False
        return True

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        handler, self._handler = self._handler, None
        if handler is not None:
            self._logger.removeHandler(handler)
            try:
                handler.close()
            except (OSError, ValueError):
                pass
