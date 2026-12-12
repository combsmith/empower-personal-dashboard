"""
_safe_io.py — Directory-anchored file I/O that resists path-swap races.

Path guards such as ``client._safe_fs_path`` validate a pathname, but a later
``open``/``os.replace`` on that same pathname resolves it again. A local actor
who renames an ancestor and plants a symlink in between redirects the write
(CWE-367). :class:`PinnedDir` closes that window: it opens the validated
directory one component at a time with ``O_NOFOLLOW`` (refusing a symlink
anywhere in the chain) and then performs every create, replace and read
relative to the resulting directory file descriptor, so later renames of the
path cannot change which directory is used.

Platforms without ``dir_fd`` / ``O_NOFOLLOW`` support (e.g. Windows) cannot
hold a directory open for relative operations from pure Python: ``os`` exposes
no ``openat``-style calls there. The fallback instead checks every component
with ``lstat`` (refusing symlinks and Windows junctions, creating missing
components one at a time), records the directory's ``(st_dev, st_ino)``
identity (refusing a directory whose ``st_ino`` is 0, since such an identity
cannot reveal a swap), and repeats both checks before every operation. That
refuses a swap made between pinning and use, but a swap landing inside one
operation's own check-then-use window cannot be ruled out without native
handle-relative APIs.
"""

import errno
import os
import stat
import uuid
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Optional, Tuple, Union

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
# Windows: keep the fd binary so the text layer alone handles newlines.
_O_BINARY = getattr(os, "O_BINARY", 0)
# Open reads non-blocking so a FIFO planted at the path cannot hang the reader.
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
# Open directories for search only (Linux O_PATH, macOS/BSD O_SEARCH) so an
# ancestor that grants execute but not read permission can still be traversed,
# as it can with a plain pathname; O_RDONLY (0) otherwise.
_O_DIR_SEARCH = getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY

# ``os.replace`` shares ``renameat`` with ``os.rename`` but is not listed in
# ``os.supports_dir_fd`` on every Python build, so probe ``os.rename`` instead.
DIR_FD_SUPPORTED = (
    bool(_O_NOFOLLOW and _O_DIRECTORY)
    and all(fn in os.supports_dir_fd for fn in (os.open, os.mkdir, os.rename, os.unlink, os.stat))
    and os.listdir in os.supports_fd
)

# errno values an ``O_NOFOLLOW`` open reports for a symlinked component
# (ELOOP on Linux/macOS, EMLINK on FreeBSD; ENOTDIR for a non-directory).
_SYMLINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})


def _check_name(name: str) -> None:
    """Accept only a single, plain path component."""
    if not name or name in (".", "..") or "/" in name or os.sep in name or "\x00" in name:
        raise ValueError(f"Invalid file name: {name!r}")


# Windows reparse tags with the "name surrogate" bit set (symlinks, junctions /
# mount points) redirect a path elsewhere, exactly like a POSIX symlink.
_REPARSE_NAME_SURROGATE = 0x20000000
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


def is_link_like(st: Any) -> bool:
    """True when an ``lstat`` result is a symlink or a redirecting reparse point."""
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_reparse_tag", 0) & _REPARSE_NAME_SURROGATE)


def _is_junction(path: Union[str, Path]) -> bool:
    """True when ``path`` is a Windows junction (never true on POSIX).

    ``Path.is_symlink()`` does not report junctions. ``Path.is_junction()``
    (Python 3.12+) does; older versions read the reparse tag from ``lstat``.
    """
    p = Path(path)
    detector = getattr(p, "is_junction", None)
    if detector is not None:
        return bool(detector())
    try:
        return getattr(os.lstat(p), "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, ValueError):
        return False


def is_link_like_path(path: Union[str, Path]) -> bool:
    """True when ``path`` itself (not followed) is a symlink or a Windows junction.

    Call this on a user-supplied path and each of its parents *before*
    ``Path.resolve()``, which silently follows both.
    """
    p = Path(path)
    return p.is_symlink() or _is_junction(p)


def _link_component_error(path: Path) -> ValueError:
    """Build the error raised when a path component is a link or not a directory."""
    return ValueError(f"Refusing to use directory with a symlinked, junctioned or non-directory component: {path}")


def _open_dir_at(parent_fd: int, name: str, create: bool, display: Path) -> int:
    """Open directory ``name`` relative to ``parent_fd`` without following a symlink."""
    _check_name(name)
    flags = _O_DIR_SEARCH | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        try:
            return os.open(name, flags, dir_fd=parent_fd)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(name, dir_fd=parent_fd)
            except FileExistsError:
                pass
            return os.open(name, flags, dir_fd=parent_fd)
    except OSError as e:
        if e.errno in _SYMLINK_ERRNOS:
            raise _link_component_error(display) from e
        raise


def _walk_path(path: Path, create: bool) -> Tuple[int, int]:
    """Path fallback: ``lstat`` each component, refusing links; return the leaf identity.

    Missing components are created one at a time (``create=True``), each only
    after its parent passed the check.
    """
    current = Path(path.anchor)
    st = os.lstat(current)
    for name in path.parts[1:]:
        _check_name(name)
        current = current / name
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(current)
            except FileExistsError:
                pass
            st = os.lstat(current)
        if is_link_like(st) or _is_junction(current) or not stat.S_ISDIR(st.st_mode):
            raise _link_component_error(path)
    return (st.st_dev, st.st_ino)


class PinnedDir:
    """A directory held open by file descriptor (or by re-checked identity as a fallback).

    ``path`` must be absolute and already validated by the caller. With
    ``create=True`` missing components are created (default mode, umask
    applied), each one relative to its already-opened (or checked) parent.
    """

    def __init__(self, path: Union[str, Path], *, create: bool = False) -> None:
        """Pin ``path`` (absolute), optionally creating missing components."""
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError(f"Directory path must be absolute: {self.path}")
        self.fd: Optional[int] = None
        self._identity: Optional[Tuple[int, int]] = None
        if DIR_FD_SUPPORTED:
            self.fd = self._open_nofollow(create)
        else:
            identity = _walk_path(self.path, create)
            if identity[1] == 0:
                # (st_dev, 0) is shared by every directory on such a filesystem,
                # so the re-check below could never notice a swap.
                raise ValueError(f"Refusing to pin directory with no stable identity (st_ino is 0): {self.path}")
            self._identity = identity

    @classmethod
    def _from_fd(cls, path: Path, fd: int) -> "PinnedDir":
        """Wrap an already-open directory descriptor."""
        obj = cls.__new__(cls)
        obj.path = path
        obj.fd = fd
        obj._identity = None
        return obj

    def _open_nofollow(self, create: bool) -> int:
        """Open every component with no-follow semantics, returning the final fd."""
        flags = _O_DIR_SEARCH | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
        parts = self.path.parts
        fd = os.open(parts[0], flags)
        try:
            for name in parts[1:]:
                nxt = _open_dir_at(fd, name, create, self.path)
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        return fd

    def close(self) -> None:
        """Close the pinned descriptor (idempotent)."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "PinnedDir":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _revalidate(self) -> None:
        """Path fallback: refuse if the directory changed since it was pinned."""
        try:
            identity: Optional[Tuple[int, int]] = _walk_path(self.path, create=False)
        except (OSError, ValueError):
            identity = None
        if identity is None or identity != self._identity:
            raise ValueError(f"Refusing to use directory that changed since it was pinned: {self.path}")

    def _target(self, name: str) -> str:
        """Name to pass to ``os`` calls: bare when fd-relative, else the re-checked full path."""
        if self.fd is not None:
            return name
        self._revalidate()
        return str(self.path / name)

    def _dir_kw(self) -> Dict[str, int]:
        return {"dir_fd": self.fd} if self.fd is not None else {}

    def _refuse_link_leaf_without_fd(self, name: str) -> None:
        """Path fallback: ``O_NOFOLLOW`` may be missing, so check the leaf first."""
        if self.fd is None:
            st = self.lstat(name)
            if st is not None and (is_link_like(st) or _is_junction(self.path / name)):
                raise OSError(errno.ELOOP, "Refusing to open symlinked file", str(self.path / name))

    def subdir(self, name: str, *, create: bool = False) -> "PinnedDir":
        """Pin child directory ``name`` relative to this one (the caller closes it)."""
        _check_name(name)
        if self.fd is None:
            self._revalidate()
            return PinnedDir(self.path / name, create=create)
        return PinnedDir._from_fd(self.path / name, _open_dir_at(self.fd, name, create, self.path / name))

    def lstat(self, name: str) -> Optional[os.stat_result]:
        """``lstat`` ``name`` inside the directory; ``None`` when it does not exist."""
        _check_name(name)
        try:
            return os.stat(self._target(name), follow_symlinks=False, **self._dir_kw())
        except FileNotFoundError:
            return None

    def listdir(self) -> List[str]:
        """Sorted entry names of the pinned directory."""
        if self.fd is None:
            self._revalidate()
            return sorted(os.listdir(self.path))
        # The pin may be a search-only (O_PATH) descriptor; open the same
        # directory for reading relative to it.
        fd = os.open(".", os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC, dir_fd=self.fd)
        try:
            return sorted(os.listdir(fd))
        finally:
            os.close(fd)

    def replace(self, src: str, dst: str) -> None:
        """Atomically rename ``src`` over ``dst``, both inside the directory."""
        _check_name(src)
        _check_name(dst)
        if self.fd is not None:
            os.replace(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            os.replace(self._target(src), self._target(dst))

    def unlink(self, name: str, *, missing_ok: bool = True) -> None:
        """Remove ``name`` inside the directory; absence is ignored when ``missing_ok``."""
        _check_name(name)
        try:
            os.unlink(self._target(name), **self._dir_kw())
        except FileNotFoundError:
            if not missing_ok:
                raise

    def _discard(self, name: str) -> None:
        """Best-effort cleanup that never masks the error being handled."""
        try:
            self.unlink(name)
            return
        except PermissionError:
            pass
        except (OSError, ValueError):
            return
        # A read-only temp file cannot be unlinked on Windows: clear the
        # attribute on this owned file and retry.
        try:
            os.chmod(self._target(name), 0o600, **self._dir_kw())
            self.unlink(name)
        except (OSError, ValueError):
            pass

    def open_text(self, name: str, encoding: str = "utf-8") -> IO[str]:
        """Open ``name`` for reading, refusing a symlinked or non-regular file."""
        _check_name(name)
        flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY | _O_NONBLOCK
        try:
            self._refuse_link_leaf_without_fd(name)
            fd = os.open(self._target(name), flags, **self._dir_kw())
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.EMLINK):
                raise ValueError(f"Refusing to read symlinked file: {self.path / name}") from e
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"Refusing to read non-regular file: {self.path / name}")
            if _O_NONBLOCK:
                os.set_blocking(fd, True)
            return os.fdopen(fd, "r", encoding=encoding)
        except BaseException:
            os.close(fd)
            raise

    def open_private_append(self, name: str) -> int:
        """Open ``name`` for appending, owner-only (``0o600``), never through a symlink.

        Returns the raw descriptor. An existing file is tightened to owner-only
        bits; a symlink raises ``OSError`` (``ELOOP``) and a non-regular file
        (e.g. a FIFO, opened non-blocking so it cannot hang) ``ValueError``.
        """
        _check_name(name)
        self._refuse_link_leaf_without_fd(name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY | _O_NONBLOCK
        fd = os.open(self._target(name), flags, 0o600, **self._dir_kw())
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refusing to open non-regular file: {self.path / name}")
            if _O_NONBLOCK:
                os.set_blocking(fd, True)
            if hasattr(os, "fchmod"):
                os.fchmod(fd, st.st_mode & 0o600)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def write_temp(
        self,
        name: str,
        write_body: Callable[[IO[str]], Any],
        *,
        mode: Optional[int] = None,
        newline: Optional[str] = None,
    ) -> str:
        """Write a new exclusive sibling temp file for ``name`` and return its name.

        The file is created owner-only (``0o600``); ``mode`` forces other
        permission bits before any content is written. The temp file is
        removed if writing fails; on the pathname fallback that cleanup is
        best-effort, because a directory renamed after pinning fails the
        identity check and the temp file is then left in the renamed directory
        (the original error still propagates).
        """
        _check_name(name)
        tmp_name = f".{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY
        fd = os.open(self._target(tmp_name), flags, 0o600, **self._dir_kw())
        try:
            # closefd=False: this method closes ``fd`` exactly once, in the
            # ``finally`` below, whether or not ``fchmod`` or ``fdopen`` fails.
            try:
                if mode is not None and hasattr(os, "fchmod"):
                    os.fchmod(fd, mode)
                f = os.fdopen(fd, "w", encoding="utf-8", newline=newline, closefd=False)
                try:
                    write_body(f)
                    f.flush()
                    os.fsync(fd)
                finally:
                    f.close()
            finally:
                os.close(fd)
            if mode is not None and not hasattr(os, "fchmod"):
                # No fchmod (Windows, Python < 3.13): apply the mode (e.g. the
                # read-only attribute) once the content is written and closed.
                # Only owner bits can matter here (read-only attribute), so never
                # widen the file to group/other.
                os.chmod(self._target(tmp_name), mode & 0o600, **self._dir_kw())
        except BaseException:
            self._discard(tmp_name)
            raise
        return tmp_name

    def write_atomic(
        self,
        name: str,
        write_body: Callable[[IO[str]], Any],
        *,
        mode: Optional[int] = None,
        newline: Optional[str] = None,
    ) -> Path:
        """Write ``name`` via an exclusive sibling temp file and an atomic replace.

        ``mode`` forces the final permission bits (e.g. ``0o600``) and is set
        before any content is written. With ``mode=None`` a new file is created
        owner-only (``0o600``) and an existing regular file keeps only its owner
        read/write bits (e.g. ``0o640`` becomes ``0o600``). A symlink planted at ``name`` is replaced, never followed.
        """
        _check_name(name)
        final_mode = mode
        if final_mode is None:
            st = self.lstat(name)
            if st is not None and stat.S_ISREG(st.st_mode):
                # Permission bits only: never carry setuid/setgid/sticky over.
                final_mode = stat.S_IMODE(st.st_mode) & 0o600
        tmp_name = self.write_temp(name, write_body, mode=final_mode, newline=newline)
        try:
            self.replace(tmp_name, name)
        except BaseException:
            self._discard(tmp_name)
            raise
        return self.path / name
