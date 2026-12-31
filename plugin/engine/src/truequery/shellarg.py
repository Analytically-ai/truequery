"""File, dataset and connection names, shown and put into commands.

TrueQuery prints the names of a project's files, datasets and
connections, and puts some of them into commands it suggests
(`truequery verify --query <file>`). So that each line shows one name on
one line, and a suggested command, pasted as written, refers to exactly
that file:

- `shown()` writes control and other unprintable characters as escapes
  (`\\n`, `\\u202e`), so a name always stays on its line;
- `arg()` gives a name as one shell word, quoted as needed, or None when
  no form is safe to paste (a control character; on Windows, a quote mark
  or a character cmd.exe acts on);
- `command()` puts names into a suggested command, in backticks. A name
  with no safe form (or with a backtick, which would end the code span)
  becomes `<file>`, and the line says to quote it.

Plain names (letters, digits and `_ . / : + = -`) stay as they are in
every shell, so ordinary output doesn't change.
"""

from __future__ import annotations

import os
import re
import shlex

# Left bare: the same word in sh, bash, zsh, PowerShell and cmd.exe. Not
# `,` or `@` (PowerShell reads `a,b` as two words and `@x` as splatting),
# not `%` (cmd.exe), not `~`. A leading `=` is a command lookup in zsh.
_PLAIN = re.compile(r"[A-Za-z0-9_./:+=-]+")
# PowerShell takes each of these as a single quote, so none can sit inside
# a single-quoted word there.
_QUOTE_MARKS = "'\u2018\u2019\u201a\u201b"
# Characters cmd.exe acts on even inside single quotes (which it doesn't
# read as quotes). Windows file names can't hold `"`, `<`, `>` or `|`.
_CMD_SPECIAL = "%!^&|<>\""
_NAMED = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}

QUOTE_NOTE = ("(quote the name for your shell first: it has characters a "
              "shell would act on)")


def shown(text) -> str:
    """`text` on one line: control and other unprintable characters as
    escapes (`\\n`, `\\x1b`, `\\u202e`). Everything else unchanged."""
    text = str(text)
    if text.isprintable():
        return text
    return "".join(c if c.isprintable() else _escape(c) for c in text)


def _escape(c: str) -> str:
    if c in _NAMED:
        return _NAMED[c]
    n = ord(c)
    if n < 0x100:
        return f"\\x{n:02x}"
    return f"\\u{n:04x}" if n < 0x10000 else f"\\U{n:08x}"


def arg(value, windows: bool | None = None) -> str | None:
    """`value` as one shell word that names it and runs nothing, or None
    when there is no form safe to paste. A relative name that starts with
    `-` gets `./` in front, so no command reads it as an option. A name
    with a backtick gets None too: commands are shown in backticks, and it
    would end the code span."""
    value = str(value)
    if not value or not value.isprintable() or "`" in value:
        return None
    if value.startswith("-"):
        value = "./" + value
    if _PLAIN.fullmatch(value) and not value.startswith("="):
        return value
    if os.name == "nt" if windows is None else windows:
        # Single quotes keep everything literal in bash (Git Bash) and
        # PowerShell; cmd.exe doesn't read them, so nothing it acts on may
        # be inside.
        if any(c in _QUOTE_MARKS or c in _CMD_SPECIAL for c in value):
            return None
        return f"'{value}'"
    word = shlex.quote(value)
    # shlex leaves `=x` bare, which zsh reads as a command lookup.
    return f"'{word}'" if word.startswith("=") else word


def command(template: str, placeholders: dict | None = None,
            **values) -> str:
    """`template` in backticks, each `{key}` replaced by its value as one
    shell word (`command("truequery verify --query {file}", file=rel)`).
    When a value has no safe form, the command shows `<key>` (or the
    placeholder given for it) and says to quote the name first."""
    # A backtick would end the code span the command is shown in.
    words = {key: (None if word is None or "`" in word else word)
             for key, word in ((k, arg(v)) for k, v in values.items())}
    if all(word is not None for word in words.values()):
        return "`" + template.format(**words) + "`"
    names = placeholders or {}
    filled = {key: word if word is not None else names.get(key, f"<{key}>")
              for key, word in words.items()}
    return "`" + template.format(**filled) + "` " + QUOTE_NOTE
