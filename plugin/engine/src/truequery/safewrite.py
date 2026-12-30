"""Writes inside a project that never follow a symbolic link.

A cloned repository can commit a link (`.truequery -> elsewhere`,
`DATA.md -> some file`). Every write TrueQuery makes inside a project goes
through here: each folder between the project root and the file, and the
file itself, is checked with `os.lstat` and refused when it is a link (or a
Windows junction), and the real path must stay under the root. Where the OS
has `O_NOFOLLOW`, the file is also opened with it, so a link in the last
place is refused by the kernel too.

A race remains between the check and the open: something that can change
the project's folders between the two can still swap one for a link. That
is acceptable here. The case guarded against is a link that is already in
the repository when TrueQuery runs; anyone who can rewrite the folders
while TrueQuery runs can already write those files themselves.

A `..` part below the root is refused before anything is normalised, and
the one path that was checked is the one handed to `os.open`, `os.mkdir`
and `os.replace`. (The kernel follows a link before it applies a later
`..`, so a path normalised by name for the check but opened raw could
land somewhere else.)

Stdlib only. The project root itself, and the folders above it, are not
checked: the user chose to work there. For the hooks the root is the
harness's `cwd` from the payload, set by the harness, not the repository.
Hard links are out of scope: Git never makes one.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Iterable

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)  # Windows: no newline translation
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_FLAGS = {"w": os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
          "a": os.O_WRONLY | os.O_CREAT | os.O_APPEND,
          "x": os.O_WRONLY | os.O_CREAT | os.O_EXCL}


class UnsafePathError(OSError):
    """A write was refused: a link on the way, or the path leaves the
    project. `str()` is one plain line, e.g. "`.truequery` is a symbolic
    link"."""


def _shown(root: str, path: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def _not_regular(root: str, path: str) -> str:
    return (f"`{_shown(os.path.abspath(root), path)}` is not a regular file "
            "(a pipe or a device)")


def _is_link(st: os.stat_result, path: str) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    # Windows junctions: `os.path.isjunction` (3.12+); before that, the
    # realpath check in `check` catches a junction that leads outside.
    # (Not every reparse point: OneDrive placeholders are reparse points.)
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction is not None and isjunction(path))


def inside(root: str, path: str) -> bool:
    """True when `path` (made absolute) is the root or below it, by name."""
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:  # another drive on Windows
        return False


def _parts(path: str) -> list[str]:
    seps = os.sep + (os.altsep or "")
    return [p for p in re.split("[" + re.escape(seps) + "]", path)
            if p not in ("", os.curdir)]


def bad_name(name: object) -> str | None:
    """Why a repository-supplied name can't become a file name (a `/`,
    `\\`, `..`, `:`, a NUL or a leading `.`), or None when it can."""
    text = str(name)
    if not text.strip():
        return "it is empty"
    for bad in ("/", "\\", ":", "\0"):
        if bad in text:
            return f"it contains `{bad}`" if bad != "\0" else \
                "it contains a NUL character"
    if ".." in text:
        return "it contains `..`"
    if text.startswith("."):
        return "it starts with `.`"
    return None


def _target(root: str, path: str) -> str:
    """The one absolute path to check and use for `path`. Refuses a `..`
    part below the root, before anything is normalised."""
    cwd = os.getcwd()
    raw = _parts(path if os.path.isabs(path) else os.path.join(cwd, path))
    root_abs = os.path.abspath(root)
    rest = None
    for base in (root if os.path.isabs(root) else os.path.join(cwd, root),
                 root_abs):
        base_parts = _parts(base)
        if raw[:len(base_parts)] == base_parts:
            rest = raw[len(base_parts):]
            break
    if rest is None:
        # Not spelled from the root: no `..` anywhere, so normalising by
        # name means the same as the kernel's walk.
        if os.pardir in raw:
            raise UnsafePathError(
                f"`{path.replace(os.sep, '/')}` contains `..`")
        return os.path.abspath(path)
    if os.pardir in rest:
        raise UnsafePathError(f"`{'/'.join(rest)}` contains `..`")
    return os.path.join(root_abs, *rest) if rest else root_abs


def check(root: str, path: str) -> str:
    """Raise UnsafePathError when `path` has a `..` part below `root`, or
    `path` or any folder between `root` and it is a symbolic link, or it
    lies outside `root`. Parts that don't exist yet are fine (they will be
    made by `makedirs`). Returns the absolute path that was checked: use
    that one for the write."""
    path = _target(root, path)
    root = os.path.abspath(root)
    if not inside(root, path):
        raise UnsafePathError(f"`{path}` is outside the project")
    rel = os.path.relpath(path, root)
    if rel == os.curdir:
        return path
    current = root
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise UnsafePathError(
                f"`{_shown(root, current)}` can't be checked ({exc.strerror})"
            ) from None
        if _is_link(st, current):
            raise UnsafePathError(
                f"`{_shown(root, current)}` is a symbolic link")
    # Belt and braces (Windows, odd mounts): the real path stays inside.
    real_root = os.path.realpath(root)
    if not inside(real_root, os.path.realpath(path)):
        raise UnsafePathError(f"`{_shown(root, path)}` leads outside the project")
    return path


def makedirs(root: str, path: str, *, perm: int = 0o777) -> None:
    """`os.makedirs(path, exist_ok=True)`, one folder at a time, refusing
    a link at every step. `perm` is for the folders it makes."""
    path = check(root, path)
    root = os.path.abspath(root)
    rel = os.path.relpath(path, root)
    if rel == os.curdir:
        return
    current = root
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        try:
            os.mkdir(current, perm)
        except FileExistsError:
            pass
        st = os.lstat(current)
        if _is_link(st, current):
            raise UnsafePathError(
                f"`{_shown(root, current)}` is a symbolic link")
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(f"`{_shown(root, current)}` is not a folder")


def open_text(root: str, path: str, mode: str = "w", *,
              encoding: str = "utf-8", newline: str | None = None,
              perm: int = 0o644):
    """Like `open(path, mode, encoding=…, newline=…)` for mode "w", "a" or
    "x", after `check`, and with `O_NOFOLLOW` where the OS has it. The
    parent folder must exist (see `makedirs`). `perm` is for a file it
    makes (less the umask)."""
    path = check(root, path)
    try:
        # Non-blocking, so a pipe never waits for a reader; only a regular
        # file is written (checked on the open descriptor).
        fd = os.open(path, _FLAGS[mode] | _NOFOLLOW | _BINARY | _NONBLOCK,
                     perm)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)) and _NOFOLLOW:
            raise UnsafePathError(
                f"`{_shown(os.path.abspath(root), path)}` "
                "is a symbolic link") from None
        if exc.errno == errno.ENXIO:  # a pipe nobody reads, opened non-blocking
            raise UnsafePathError(_not_regular(root, path)) from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePathError(_not_regular(root, path))
        if _NONBLOCK:
            os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, mode, encoding=encoding, newline=newline)


def replace_text(root: str, path: str, text: str | Iterable[str], *,
                 encoding: str = "utf-8", newline: str | None = None,
                 perm: int = 0o644) -> None:
    """Write `text`, whole or in pieces, to `path` atomically (a temp file
    beside it, then `os.replace`). The temp file is made with `O_EXCL |
    O_NOFOLLOW`."""
    path = check(root, path)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        handle = open_text(root, tmp, "x", encoding=encoding, newline=newline,
                           perm=perm)
    except FileExistsError:
        # A temp file left by a crashed run with the same pid. Removing a
        # link removes the link, never its target.
        os.unlink(tmp)
        handle = open_text(root, tmp, "x", encoding=encoding, newline=newline,
                           perm=perm)
    try:
        with handle:
            handle.writelines([text] if isinstance(text, str) else text)
        os.replace(tmp, check(root, path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def rename(root: str, src: str, dst: str) -> None:
    """`os.replace(src, dst)` with both ends checked."""
    os.replace(check(root, src), check(root, dst))
