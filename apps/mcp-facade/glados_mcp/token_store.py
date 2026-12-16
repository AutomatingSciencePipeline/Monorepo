"""Stores the GitHub token outside the working directory, readable only by the current user."""
import os
import tempfile
from collections.abc import Callable
from pathlib import Path


def save_token(token: str, path: Path, *, before_replace: Callable[[], None] | None = None) -> None:
    """Publish the new token only after the file and any pending setup are ready."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Stage beside the destination even when GLADOS_MCP_TOKEN_FILE is on another volume.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False) as tmp:
        tmp.write(token.strip())
        tmp.close()
        os.chmod(tmp.name, 0o600)
        if before_replace is not None:
            before_replace()
        os.replace(tmp.name, path)


def load_token(path: Path):
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def delete_token(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True
