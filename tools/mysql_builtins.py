#!/usr/bin/env python3
"""Generate plugin/engine/src/truequery/adapters/mysql_builtins.py from
MySQL's own reference manuals, read from files on disk (no network).

The read-only gate lets a MySQL query call only MySQL's built-in
functions (`sql_gate.py`). This tool turns three pages of the manual, for
each version, into the lists the gate reads:

    built-in-function-reference.html  "Built-In Function and Operator
                                       Reference": BUILTIN_FUNCTIONS (the
                                       union over the versions)
    keywords.html                     "Keywords and Reserved Words":
                                       RESERVED_WORDS (reserved in every
                                       version)
    function-resolution.html          "Function Name Parsing and
                                       Resolution": SPACE_SENSITIVE (the
                                       union)

Download each page for each version into one folder, named
`fn-<v>.html`, `kw-<v>.html` and `fnp-<v>.html`, for example:

    for v in 8.0 8.4 9.7; do
      for p in fn:built-in-function-reference kw:keywords \\
               fnp:function-resolution; do
        curl -sL -o "${p%%:*}-$v.html" \\
          "https://dev.mysql.com/doc/refman/$v/en/${p#*:}.html"
      done
    done

Then:

    python tools/mysql_builtins.py DIR [--help-tsv FILE]          # write
    python tools/mysql_builtins.py DIR [--help-tsv FILE] --check  # compare

`--help-tsv` cross-checks the list with a server's help tables, the
output of
    SELECT t.name, c.name, IFNULL(p.name, '') FROM mysql.help_topic t
    JOIN mysql.help_category c USING (help_category_id)
    LEFT JOIN mysql.help_category p
      ON c.parent_category_id = p.help_category_id
(tab-separated, no header). It only prints the differences: the manual
decides.
"""
import argparse
import glob
import html
import os
import re
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugin",
                   "engine", "src", "truequery", "adapters", "mysql_builtins.py")
_WORD = re.compile(r"[A-Z_][A-Z0-9_]*")


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


def _title_version(page: str) -> str:
    m = re.search(r"MySQL (\d+\.\d+) Reference Manual", page)
    return m.group(1) if m else "?"


def functions(page: str, reserved: set[str]) -> set[str]:
    """`NAME()` entries of the reference table, plus single words listed
    without parentheses that aren't reserved words (the 8.x manuals list
    LAST_DAY that way)."""
    start = page.find('summary="A reference that lists all built-in functions '
                      'and operators."')
    if start < 0:
        raise SystemExit("no function reference table in the page")
    table = page[start:page.find("</table>", start)]
    out = set()
    for row in re.findall(r"<tr>(.*?)</tr>", table, re.S):
        head = re.search(r'<th scope="row">(.*?)</th>', row, re.S)
        if not head:
            continue
        for code in re.findall(r'<code class="literal">(.*?)</code>',
                               head.group(1), re.S):
            name = _text(code).upper()
            if name.endswith("()") and _WORD.fullmatch(name[:-2]):
                out.add(name[:-2])
            elif _WORD.fullmatch(name) and name not in reserved:
                out.add(name)
    return out


def reserved_words(page: str) -> set[str]:
    """Words marked (R) in the page's list for its own version."""
    m = re.search(r'name="keywords-(\d+-\d+)-detailed-A"', page)
    if not m:
        raise SystemExit("no keyword list in the page")
    start = m.start()
    seg = page[start:page.find('name="keywords-new', start)]
    out = set()
    for item in re.findall(r'<li class="listitem"><p>(.*?)</p>', seg, re.S):
        text = _text(item)
        word = text.split(" ")[0]
        if _WORD.fullmatch(word) and "(R)" in text:
            out.add(word)
    if len(out) < 200:
        raise SystemExit("too few reserved words read: the page changed")
    return out


def space_sensitive(page: str) -> set[str]:
    text = _text(page)
    start = text.find("listed as special in")
    end = text.find("For functions not listed as special")
    if start < 0 or end < 0:
        raise SystemExit("no list of whitespace-sensitive names in the page")
    return {w for w in re.findall(r"\b[A-Z][A-Z_]+\b", text[start:end])
            if w not in ("IGNORE_SPACE", "SYM_FN")}


def _wrapped(name: str, words: set[str]) -> list[str]:
    lines, line = [f"{name} = frozenset({{"], "   "
    for w in sorted(words):
        item = f' "{w}",'
        if len(line) + len(item) > 79:
            lines.append(line)
            line = "   "
        line += item
    lines.append(line)
    lines.append("})")
    return lines


def render(fns: set[str], reserved: set[str], spaced: set[str],
           versions: list[str]) -> str:
    vs = ", ".join(versions)
    head = f'''"""MySQL's built-in function names, reserved words and whitespace-sensitive
function names, for the read-only gate (`sql_gate.py`). Generated: don't
edit by hand; run tools/mysql_builtins.py.

Source: MySQL's reference manuals, versions {vs}
(https://dev.mysql.com/doc/refman/<version>/en/...):
- BUILTIN_FUNCTIONS: every function in "Built-In Function and Operator
  Reference" (built-in-function-reference.html), in any of the versions.
  Cross-checked with the help tables (mysql.help_topic) of MySQL 8.4.13.
  The gate still refuses the ones on its own list of functions with side
  effects (SLEEP, GET_LOCK, LOAD_FILE, ...).
- RESERVED_WORDS: the words "Keywords and Reserved Words" (keywords.html)
  marks reserved in every one of the versions. MySQL's parser never reads
  an unquoted reserved word as the name of a function to look up.
- SPACE_SENSITIVE: the built-in names "Function Name Parsing and
  Resolution" (function-resolution.html) lists as special: with a space
  before the parenthesis, or in backticks, MySQL looks up a stored or
  loadable function of that name instead of the built-in.
"""
'''
    body = [head]
    body += _wrapped("BUILTIN_FUNCTIONS", fns) + [""]
    body += _wrapped("RESERVED_WORDS", reserved) + [""]
    body += _wrapped("SPACE_SENSITIVE", spaced)
    return "\n".join(body) + "\n"


def help_names(path: str) -> set[str]:
    out = set()
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3 or not any("Function" in p or "Operator" in p
                                         for p in parts[1:]):
                continue
            name = parts[0].strip().upper().removesuffix("()")
            if _WORD.fullmatch(name):
                out.add(name)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folder")
    ap.add_argument("--help-tsv")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    versions = sorted({re.sub(r"^fn-|\.html$", "", os.path.basename(p))
                       for p in glob.glob(os.path.join(args.folder, "fn-*.html"))},
                      key=lambda v: tuple(int(x) for x in v.split(".")))
    if not versions:
        raise SystemExit(f"no fn-<version>.html in {args.folder}")

    def page(kind: str, v: str) -> str:
        with open(os.path.join(args.folder, f"{kind}-{v}.html"),
                  encoding="utf-8") as handle:
            text = handle.read()
        if _title_version(text) != v:
            raise SystemExit(f"{kind}-{v}.html is the manual for "
                             f"{_title_version(text)}, not {v}")
        return text

    reserved_by = {v: reserved_words(page("kw", v)) for v in versions}
    reserved = set.intersection(*reserved_by.values())
    fns: set[str] = set()
    for v in versions:
        fns |= functions(page("fn", v), reserved_by[v])
    spaced: set[str] = set()
    for v in versions:
        spaced |= space_sensitive(page("fnp", v))
    missing = spaced - fns
    if missing:
        raise SystemExit(f"whitespace-sensitive names not in the reference: "
                         f"{sorted(missing)}")
    if args.help_tsv:
        helped = help_names(args.help_tsv)
        print("in the help tables, not in the manual's reference (left out):",
              " ".join(sorted(helped - fns - reserved)) or "none")
        print("in the manual's reference, not in the help tables (kept):",
              " ".join(sorted(fns - helped)) or "none")
    text = render(fns, reserved, spaced, versions)
    print(f"{len(fns)} functions, {len(reserved)} reserved words, "
          f"{len(spaced)} whitespace-sensitive names (MySQL {', '.join(versions)})")
    if args.check:
        with open(OUT, encoding="utf-8") as handle:
            if handle.read() != text:
                print(f"{OUT} differs: run without --check", file=sys.stderr)
                return 1
        print("up to date")
        return 0
    with open(OUT, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
