"""The outbox: the one directory the facade uploads from (roadmap 4.1, S-4).

The user puts an experiment into `<home>/outbox/<bundle>/` by hand. A tool refers to it by
bundle name only. The name is matched against a fixed pattern and resolved inside the outbox,
so no tool argument is ever a filesystem path.
"""
import os
import re
import stat
from pathlib import Path
from typing import NamedTuple

from .errors import BUNDLE_INVALID, BUNDLE_NOT_FOUND, INVALID_ARGUMENT, TOO_LARGE, FacadeError

BUNDLE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
EXPERIMENT_FILE_NAME = "experiment.yaml"

MAX_EXECUTABLE_BYTES = 50 * 1024 * 1024
MAX_EXPERIMENT_FILE_BYTES = 1024 * 1024


class Bundle(NamedTuple):
    executable: Path
    experiment_file: Path


def resolve_bundle(outbox_dir: Path, name) -> Bundle:
    """Find the two files of a bundle. Raises FacadeError; never returns a path outside `outbox_dir`.

    A bundle is a directory holding `experiment.yaml` and exactly one other regular file, the
    experiment executable. Symbolic links are refused, so a bundle cannot point outside the outbox.
    """
    if not isinstance(name, str) or not BUNDLE_NAME_PATTERN.fullmatch(name):
        raise FacadeError(INVALID_ARGUMENT)
    bundle_dir = outbox_dir / name
    try:
        if not stat.S_ISDIR(os.lstat(bundle_dir).st_mode):
            # Includes a symbolic link to a directory: lstat does not follow it
            raise FacadeError(BUNDLE_NOT_FOUND)
        with os.scandir(bundle_dir) as entries:
            # Hidden files such as .DS_Store are created by file managers, not by the user
            visible = [entry for entry in entries if not entry.name.startswith(".")]
            if not all(entry.is_file(follow_symlinks=False) for entry in visible):
                raise FacadeError(BUNDLE_INVALID)
            names = sorted(entry.name for entry in visible)
    except OSError:
        raise FacadeError(BUNDLE_NOT_FOUND) from None

    others = [entry_name for entry_name in names if entry_name != EXPERIMENT_FILE_NAME]
    if EXPERIMENT_FILE_NAME not in names or len(others) != 1:
        raise FacadeError(BUNDLE_INVALID)
    return Bundle(executable=bundle_dir / others[0], experiment_file=bundle_dir / EXPERIMENT_FILE_NAME)


def read_bounded(path: Path, max_bytes: int) -> bytes:
    """Read a bundle file without changing it (I-2). Refuses an empty file and one above `max_bytes`."""
    # O_NOFOLLOW closes the gap between the directory listing and the read; Windows has no such flag
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise FacadeError(BUNDLE_INVALID) from None
    try:
        # The size is checked on the open descriptor, so it is the size of what is about to be read
        info = os.fstat(descriptor)
        # A directory can be opened read-only on Linux, so the type is checked here as well
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise FacadeError(BUNDLE_INVALID)
        if info.st_size > max_bytes:
            raise FacadeError(TOO_LARGE)
        with os.fdopen(descriptor, "rb") as handle:
            # The file object now owns the descriptor and closes it
            descriptor = None
            content = handle.read(max_bytes + 1)
    except OSError:
        raise FacadeError(BUNDLE_INVALID) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    # The file may have grown after the size check
    if len(content) > max_bytes:
        raise FacadeError(TOO_LARGE)
    return content
