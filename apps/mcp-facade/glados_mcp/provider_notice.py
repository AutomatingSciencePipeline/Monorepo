"""Shared AI provider notice and separate session confirmation (CLIENT-DECISION(6))."""
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError

PROVIDER_NOTICE = """AI provider notice

In both manual and auto mode, your AI provider may receive anything
your assistant reads through GLADOS MCP. This can include experiment
metadata, results, and files you release.

What your assistant can read depends on the mode. It can read results
from sensitive experiments only in manual mode, and only after you
explicitly release them.

GLADOS provides the connection. Your AI provider controls how it
processes and retains your data under its own policies.

Only share data you are authorized to share. Acknowledging this notice
does not release files or grant additional permissions."""

AUTO_SESSION_NOTICE = """Auto mode

During this session, your assistant can read the selected template's
code and allowed input files, run experiments within the limits you set,
and read those runs' results without asking each time. Your AI provider
may receive this information.

Use only a non-sensitive template you are authorized to share."""

_NOTICE_REQUIRED = "Run `python -m glados_mcp notice` in your terminal to review the AI provider notice."
_VERSION = "1.1"
_CONFIG_ERROR = "Cannot read the GLADOS config. Check its permissions and JSON before retrying."


def _notice_hash() -> str:
    return "sha256:" + hashlib.sha256(PROVIDER_NOTICE.encode("utf-8")).hexdigest()


def _settings(home: Path) -> dict:
    try:
        settings = json.loads((home / "config").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as err:
        raise ConfigError(_CONFIG_ERROR) from err
    if not isinstance(settings, dict) or not isinstance(settings.get("provider_notice", {}), dict):
        raise ConfigError(_CONFIG_ERROR)
    return settings


def _current(settings: dict) -> bool:
    notices = settings.get("provider_notice", {})
    # Early 1.1 builds stored this same shared text under "manual". Require the same version and hash.
    record = notices.get("common", notices.get("manual"))
    if not isinstance(record, dict) or record.get("version") != _VERSION or record.get("notice_hash") != _notice_hash():
        return False
    try:
        return datetime.fromisoformat(record.get("acknowledged_at")).tzinfo == timezone.utc
    except (TypeError, ValueError):
        return False


def acknowledged(home: Path) -> bool:
    """Recheck each call so a running server sees changes made in the user's terminal."""
    try:
        return _current(_settings(home))
    except ConfigError:
        return False


def _confirm(message: str, question: str, terminal_hint: str) -> None:
    """Only an explicit yes from the user's terminal lets the caller proceed."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stderr and sys.stderr.isatty()):
        raise ConfigError(terminal_hint)
    print(message, file=sys.stderr)
    print(f"\n{question} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        answer = sys.stdin.readline()
    except (OSError, UnicodeError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        raise ConfigError("Cancelled.")


def prompt(home: Path, *, redisplay: bool = False) -> bool:
    """Return True for a new acknowledgment, False for a current one. Refusals stop setup."""
    if _current(_settings(home)):
        if redisplay:
            print(PROVIDER_NOTICE, file=sys.stderr)
        return False
    _confirm(PROVIDER_NOTICE, "I understand and wish to continue.", _NOTICE_REQUIRED)
    return True


def confirm_auto_session(home: Path) -> None:
    """Phase 2 CLI must call this after showing the limits and before each session start request."""
    if not _current(_settings(home)):
        raise ConfigError(_NOTICE_REQUIRED)
    _confirm(AUTO_SESSION_NOTICE, "Start this auto session?",
             "Starting an auto session requires confirmation in your terminal.")


def save_acknowledgment(home: Path) -> None:
    """Merge into the latest settings and replace atomically using a private temporary file."""
    settings = _settings(home)
    settings.setdefault("provider_notice", {})["common"] = {
        "version": _VERSION,
        "notice_hash": _notice_hash(),
        "acknowledged_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=home, delete_on_close=False) as tmp:
            json.dump(settings, tmp, indent=2)
            tmp.write("\n")
            tmp.close()
            os.replace(tmp.name, home / "config")
    except (OSError, ValueError, RecursionError) as err:
        raise ConfigError("Could not save the AI provider acknowledgment. Check the GLADOS config.") from err
