"""Reading the project's own files: regular files only, and only so much.

Every file TrueQuery reads from a project (DATA.md, contracts, metrics,
SQL and Python files, dbt YAML, `.truequery/`) goes through here. A name
that is a pipe, a device or a folder (links followed) is refused before
anything is read, and opening never blocks (non-blocking open, then a
check on the open descriptor). A file over `MAX_BYTES` is refused too.
Both refusals are `OSError`s, so a caller's `except OSError` treats them
like an unreadable file.

`open_text` and `open_bytes` return an in-memory file, so they drop in
where `open(path, encoding=...)` was used (`with`, `.read()`,
`json.load`, `yaml.safe_load`, iterating lines). Text is read as `open`
reads it: universal newlines (`\\r\\n` and `\\r` become `\\n`).
"""

from __future__ import annotations

import codecs
import errno
import io
import os
import stat

MAX_BYTES = 10 * 1024 * 1024  # ~10 MB, as for checked SQL files


class NotRegularFile(OSError):
    """The name is a pipe, a device, a socket or a folder."""


class TooLarge(OSError):
    """The file is over the limit."""


_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read(path: str, limit: int, head: int | None) -> bytes:
    fd = os.open(path, os.O_RDONLY | _NONBLOCK | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFile(errno.EINVAL, "not a regular file", path)
        want = head if head is not None else limit + 1
        chunks, got = [], 0
        while got < want:
            chunk = os.read(fd, min(1 << 20, want - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if head is None and len(data) > limit:
        raise TooLarge(errno.EFBIG, f"over {limit} bytes", path)
    return data


def read_bytes(path: str, limit: int = MAX_BYTES,
               head: int | None = None) -> bytes:
    """The file's bytes; with `head`, at most that many (never TooLarge)."""
    return _read(path, limit, head)


def read_text(path: str, encoding: str = "utf-8", errors: str = "strict",
              limit: int = MAX_BYTES, head: int | None = None,
              newline: str | None = None) -> str:
    """The file's text, newlines as `open` gives them (`newline=""` keeps
    them as they are, as `open(..., newline="")` does). With `head`, the
    text of at most that many bytes (a character cut at the end dropped).
    Raises UnicodeDecodeError as `open(...).read()` would."""
    if newline not in (None, ""):
        raise ValueError("newline must be None or ''")
    data = _read(path, limit, head)
    decoder = codecs.getincrementaldecoder(encoding)(errors)
    text = decoder.decode(data, final=head is None)
    if newline == "":
        return text
    return text.replace("\r\n", "\n").replace("\r", "\n")


def open_text(path: str, encoding: str = "utf-8", errors: str = "strict",
              limit: int = MAX_BYTES, head: int | None = None) -> io.StringIO:
    """`read_text` as a file object, for code written around `open`."""
    return io.StringIO(read_text(path, encoding, errors, limit, head))


def open_bytes(path: str, limit: int = MAX_BYTES) -> io.BytesIO:
    return io.BytesIO(read_bytes(path, limit))


def open_stream(path: str, encoding: str = "utf-8",
                newline: str | None = None):
    """An open text file read as it goes, for data files with no size
    limit (the caller reads a bounded sample). Refused, as above, when the
    name isn't a regular file; opening never blocks."""
    fd = os.open(path, os.O_RDONLY | _NONBLOCK | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFile(errno.EINVAL, "not a regular file", path)
        if _NONBLOCK:
            os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return open(fd, encoding=encoding, newline=newline)
