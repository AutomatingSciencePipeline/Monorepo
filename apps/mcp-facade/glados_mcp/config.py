"""Facade configuration. Read once at startup from the environment, never from the agent."""
import os
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://glados.csse.rose-hulman.edu"
DEFAULT_DOWNLOAD_WARNING_MB = 50
DEFAULT_READ_WARNING_KB = 64
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class ConfigError(ValueError):
    pass


def get_base_url(env=None) -> str:
    """Return the GLADOS base URL. Only https is allowed, except plain http to localhost for dev (S-6)."""
    env = os.environ if env is None else env
    raw = env.get("GLADOS_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    parts = urlsplit(raw)
    if parts.username or parts.password or parts.query or parts.fragment or parts.path or not parts.hostname:
        raise ConfigError("GLADOS_BASE_URL must be a bare origin like https://host[:port]")
    if parts.scheme == "https":
        return f"https://{parts.netloc}"
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return f"http://{parts.netloc}"
    raise ConfigError("GLADOS_BASE_URL must use https (plain http is only allowed for localhost)")


def get_home_dir(env=None) -> Path:
    """Return the directory that holds everything the facade stores locally (default ~/.glados)."""
    env = os.environ if env is None else env
    override = env.get("GLADOS_MCP_HOME", "").strip()
    if not override:
        return Path.home() / ".glados"
    home = Path(override).expanduser()
    # A relative path would depend on the directory the MCP host happens to start the facade in
    if not home.is_absolute():
        raise ConfigError("GLADOS_MCP_HOME must be an absolute path")
    return home


def get_token_path(env=None) -> Path:
    env = os.environ if env is None else env
    override = env.get("GLADOS_MCP_TOKEN_FILE")
    if override:
        return Path(override)
    return get_home_dir(env) / "mcp_token"


def get_download_warning_bytes(env=None) -> int:
    """Return the size above which a download needs confirmation, in decimal bytes."""
    env = os.environ if env is None else env
    key = "GLADOS_MCP_DOWNLOAD_WARNING_MB"
    if key not in env and "GLADOS_MCP_MAX_DOWNLOAD_MB" in env:
        key = "GLADOS_MCP_MAX_DOWNLOAD_MB"
    return _positive_size(env, key, DEFAULT_DOWNLOAD_WARNING_MB, "MB") * 1_000_000


def get_read_warning_bytes(env=None) -> int:
    """Ask for approval at or above this size before sending a released file to the AI."""
    env = os.environ if env is None else env
    return _positive_size(env, "GLADOS_MCP_READ_WARNING_KB", DEFAULT_READ_WARNING_KB, "KB") * 1_000


def _positive_size(env, key: str, default: int, unit: str) -> int:
    raw = env.get(key, str(default)).strip()
    if raw.isascii() and raw.isdecimal():
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    raise ConfigError(f"{key} must be a positive whole number of {unit}")
