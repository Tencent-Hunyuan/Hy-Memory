import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from one_memory.imports.access import (
    AuthorizedSourceFile,
    SourceAccessError,
    SourceAccessErrorCode,
    _same_file,
)

# copyfile.h: fcopyfile copies descriptor data and, with COPYFILE_CLONE,
# shares the source's extents on APFS instead of writing them out again.
_COPYFILE_DATA = 1 << 3
_COPYFILE_CLONE = 1 << 24
# uapi/linux/fs.h: FICLONE clones one descriptor's extents onto another.
_FICLONE = 0x40049409
_Fcopyfile = Callable[[int, int, None, int], int]
_FCOPYFILE: _Fcopyfile | None = None


def _macos_fcopyfile() -> _Fcopyfile | None:
    """Resolve fcopyfile from libSystem, or None when it is unavailable."""
    global _FCOPYFILE
    if _FCOPYFILE is None:
        try:
            import ctypes

            library = ctypes.CDLL(None, use_errno=True)
            library.fcopyfile.argtypes = (
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_int,
            )
            library.fcopyfile.restype = ctypes.c_int
            _FCOPYFILE = library.fcopyfile
        except (OSError, AttributeError, ImportError):
            return None
    return _FCOPYFILE


def _reflink_clone_into(source: BinaryIO, target: BinaryIO) -> bool:
    """Try to materialize target as a kernel clone of source.

    Reopening a multi-gigabyte WAL database pays a full write of the main
    file on every open; a clone shares the extents instead. Both call sites
    pass freshly opened descriptors (offsets at zero, target empty), which
    is what the platform calls require: fcopyfile clones from the current
    offset rather than replacing the target, and on a filesystem without
    clone support it silently performs a regular copy - so a True return
    means the bytes are complete, not that extents are actually shared.

    A False return may have left partial bytes in the target or moved the
    descriptor offsets, so the caller must rewind and truncate before its
    fallback copy. A source with no bytes needs no copy at all.
    """
    try:
        source_fd = source.fileno()
        target_fd = target.fileno()
        if os.fstat(source_fd).st_size == 0:
            return True
    except (OSError, ValueError):
        return False
    if sys.platform == "darwin":
        fcopyfile = _macos_fcopyfile()
        if fcopyfile is None:
            return False
        return fcopyfile(source_fd, target_fd, None, _COPYFILE_DATA | _COPYFILE_CLONE) == 0
    if sys.platform.startswith("linux"):
        import fcntl

        try:
            fcntl.ioctl(target_fd, _FICLONE, source_fd)
        except OSError:
            return False
        return True
    return False


def _copy_stream(source: BinaryIO, target: BinaryIO) -> None:
    """Fill target with all of source, cloning when the platform allows it."""
    if _reflink_clone_into(source, target):
        return
    # A failed attempt may have written partial bytes - through the kernel
    # straight to the descriptor, or through this buffered layer - and may
    # have moved either offset. Rewind both and empty the target before the
    # plain copy restarts from zero.
    source.seek(0)
    target.seek(0)
    target.truncate(0)
    shutil.copyfileobj(source, target, length=1024 * 1024)


@contextmanager
def open_sqlite_readonly(
    source_file: AuthorizedSourceFile,
    *,
    timeout: float = 5.0,
) -> Iterator[sqlite3.Connection]:
    # Keep a no-follow descriptor open while SQLite uses the same validated path.
    # Percent-encode "%" so SQLite's URI parser cannot turn a literal filename
    # such as "%2e%2e%2fsecret.db" into path traversal.
    with source_file.open_binary() as source:
        encoded_path = quote(source_file.path.as_posix(), safe="/:")
        wal = source_file.path.with_name(source_file.path.name + "-wal")
        # A plain mode=ro open updates the host's -shm even when only reading.
        # Read the main file plus committed WAL bytes from a private mirror so
        # the host database and its shared-memory file stay byte-for-byte
        # untouched. A missing WAL is a normal single-file snapshot.
        if os.path.lexists(wal):
            with tempfile.TemporaryDirectory(prefix="one-memory-sqlite-read-") as directory:
                mirror = Path(directory) / "store.db"
                with mirror.open("wb") as target:
                    _copy_stream(source, target)
                _copy_sidecar(wal, mirror.with_name(mirror.name + "-wal"))
                # Apply the copied WAL to the private mirror before exposing a
                # cursor. Reading a live WAL directly can observe only the
                # first committed frame under load; checkpointing the copy is
                # safe and gives the parser one stable database image without
                # ever opening or modifying the host's -shm file.
                connection = sqlite3.connect(
                    mirror,
                    timeout=timeout,
                    # The async bridge serializes batches from one iterator,
                    # but its bounded shared pool may resume that iterator on
                    # another worker thread. No two threads use this private
                    # read snapshot concurrently.
                    check_same_thread=False,
                )
                connection.row_factory = sqlite3.Row
                try:
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    connection.execute("PRAGMA query_only = ON")
                    yield connection
                finally:
                    connection.close()
            return
        connection = sqlite3.connect(
            f"file:{encoded_path}?mode=ro",
            uri=True,
            timeout=timeout,
            # See the private-WAL branch above: iterator batches are serial,
            # though the reusable reader pool does not promise thread affinity.
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        try:
            try:
                details = os.lstat(source_file.path)
            except OSError:
                raise SourceAccessError(SourceAccessErrorCode.SOURCE_UNAVAILABLE) from None
            if (
                stat.S_ISLNK(details.st_mode)
                or not stat.S_ISREG(details.st_mode)
                or not _same_file(
                    details,
                    file_identity=source_file.file_identity,
                    changed_ns=source_file.changed_ns,
                )
            ):
                raise SourceAccessError(SourceAccessErrorCode.SOURCE_UNAVAILABLE)
            connection.execute("PRAGMA query_only = ON")
            yield connection
        finally:
            connection.close()


def _copy_sidecar(source: Path, target: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(source, flags)
    except OSError:
        raise SourceAccessError(SourceAccessErrorCode.SOURCE_UNAVAILABLE) from None
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise SourceAccessError(SourceAccessErrorCode.NOT_REGULAR_FILE)
        with os.fdopen(descriptor, "rb") as payload, target.open("wb") as destination:
            descriptor = -1
            _copy_stream(payload, destination)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
