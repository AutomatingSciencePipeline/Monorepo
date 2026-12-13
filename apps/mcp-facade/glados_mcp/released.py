"""Inspect and read only the files the user has moved into the released directory."""
import errno
import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .errors import FILE_CHANGED, INVALID_ARGUMENT, NOT_FOUND, UPSTREAM_ERROR, FacadeError
from .handoff import ARTIFACTS
from .tools import EXP_ID_PATTERN

_FILENAMES = dict(ARTIFACTS.values())
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


@contextmanager
def _location(home: Path, exp_id: str, artifact: str):
    """Anchor lookups to directory handles on POSIX. Windows also needs junction checks."""
    try:
        with ExitStack() as stack:
            parent = None
            directory = Path()
            for part in (home, "handoff", "released", exp_id):
                if _DIRECTORY and _NOFOLLOW and os.open in os.supports_dir_fd:
                    parent = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, parent)
                else:
                    directory = directory / part
                    info = directory.lstat()
                    if not stat.S_ISDIR(info.st_mode) or _reparse_point(info):
                        raise FacadeError(NOT_FOUND)
            filename = _FILENAMES[artifact]
            path = filename if parent is not None else directory / filename
            info = os.lstat(path, dir_fd=parent)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _reparse_point(info):
                raise FacadeError(NOT_FOUND)
            yield path, parent, info
    except OSError as err:
        if err.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES):
            raise FacadeError(NOT_FOUND) from None
        raise FacadeError(UPSTREAM_ERROR) from None


def _version(exp_id: str, artifact: str, info: os.stat_result) -> str:
    # On Windows, stat and fstat use different meanings of ctime.
    stamp = info.st_birthtime_ns if os.name == "nt" else info.st_ctime_ns
    identity = (exp_id, artifact, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp, info.st_nlink)
    return hashlib.sha256(repr(identity).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class ReleasedFile:
    """A specific version of one released artifact. Inspecting it reads no file content."""

    _home: Path = field(repr=False)
    _exp_id: str
    _artifact: str
    version: str
    size: int

    def _verify(self, info: os.stat_result) -> None:
        if _version(self._exp_id, self._artifact, info) != self.version:
            raise FacadeError(FILE_CHANGED)

    def read(self) -> bytes:
        """Return the entire inspected version, or fail if it was replaced, changed, or withdrawn."""
        try:
            with _location(self._home, self._exp_id, self._artifact) as (path, parent, info):
                self._verify(info)
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | _NOFOLLOW
                flags |= getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(path, flags, dir_fd=parent), "rb") as source:
                    self._verify(os.fstat(source.fileno()))
                    # A concurrent writer must not turn this into an unlimited read.
                    data = source.read(self.size + 1)
                    self._verify(os.fstat(source.fileno()))
            # Recheck the published path independently of the already opened directory handles.
            current = inspect_released(self._home, self._exp_id, self._artifact)
            if current != self or len(data) != self.size:
                raise FacadeError(FILE_CHANGED)
            return data
        except FacadeError as err:
            if err.code == NOT_FOUND:
                raise FacadeError(FILE_CHANGED) from None
            raise


def inspect_released(home: Path, exp_id: str, artifact: str) -> ReleasedFile:
    if not isinstance(exp_id, str) or not EXP_ID_PATTERN.fullmatch(exp_id):
        raise FacadeError(INVALID_ARGUMENT)
    if not isinstance(artifact, str) or artifact not in _FILENAMES:
        raise FacadeError(INVALID_ARGUMENT)
    with _location(home, exp_id, artifact) as (_, _, info):
        return ReleasedFile(home, exp_id, artifact, _version(exp_id, artifact, info), info.st_size)
