#!/usr/bin/env python3
"""Generate plugin/engine/src/truequery/adapters/mysql_builtins.py from
MySQL's own reference manuals, read from files on disk (no network).

The read-only gate lets a MySQL query call only MySQL's built-in
functions (`sql_gate.py`). This tool turns three pages of the manual, for
each version, into the lists the gate reads:

    built-in-function-reference.html  "Built-In Function and Operator
                                       Reference": BUILTIN_FUNCTIONS (the
                                       union over the versions) and
                                       NOT_BUILTIN_IN (per version, the
                                       names it lacks)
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

    python tools/mysql_builtins.py DIR            # write
    python tools/mysql_builtins.py DIR --check    # compare

A server's help tables can fill gaps in a version's reference table: put
the output of
    SELECT t.name, c.name, IFNULL(p.name, '') FROM mysql.help_topic t
    JOIN mysql.help_category c USING (help_category_id)
    LEFT JOIN mysql.help_category p
      ON c.parent_category_id = p.help_category_id
(tab-separated, no header) in the folder as `help-<version>.tsv` (for
example help-8.4.13.tsv, from a MySQL 8.4.13 server). A function those
help tables list counts as built-in in that version (8.4) when another
version's reference lists it too (8.4's reference leaves out INET6_ATON,
which its help tables and 8.0's reference have). Names only the help
tables know (enterprise and internal functions) stay out.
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


def introduced(page: str) -> dict[str, str]:
    """Names the reference table marks with an "Introduced" version (the
    9.x manuals have that column; 8.0 and 8.4 don't)."""
    start = page.find('summary="A reference that lists all built-in functions '
                      'and operators."')
    table = page[start:page.find("</table>", start)]
    head = re.search(r"<thead>(.*?)</thead>", table, re.S)
    columns = [_text(c) for c in re.findall(r"<th[^>]*>(.*?)</th>",
                                            head.group(1), re.S)] if head else []
    if "Introduced" not in columns:
        return {}
    at = columns.index("Introduced") - 1   # among the <td>s, after the name
    out = {}
    for row in re.findall(r"<tr>(.*?)</tr>", table, re.S):
        name = re.search(r'<th scope="row">(.*?)</th>', row, re.S)
        cells = re.findall(r"<td>(.*?)</td>", row, re.S)
        if not name or len(cells) <= at:
            continue
        version = _text(cells[at])
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            continue
        for code in re.findall(r'<code class="literal">(.*?)</code>',
                               name.group(1), re.S):
            word = _text(code).upper().removesuffix("()")
            if _WORD.fullmatch(word):
                out[word] = version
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
    lines, line = [f"{name} = frozenset({{" if not name.endswith(":")
                   else f"{name} frozenset({{"], "   "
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
           versions: list[str], missing: dict[str, set[str]],
           helped: dict[str, str], since: dict[str, str]) -> str:
    vs = ", ".join(versions)
    helps = "; ".join(f"{v} with MySQL {full}'s" for v, full in sorted(helped.items()))
    helps = (f"\n  Gaps in a version's reference filled from a server's help tables\n"
             f"  (mysql.help_topic): {helps}.") if helps else ""
    head = f'''"""MySQL's built-in function names, reserved words and whitespace-sensitive
function names, for the read-only gate (`sql_gate.py`). Generated: don't
edit by hand; run tools/mysql_builtins.py.

Source: MySQL's reference manuals, versions {vs}
(https://dev.mysql.com/doc/refman/<version>/en/...):
- BUILTIN_FUNCTIONS: every function in "Built-In Function and Operator
  Reference" (built-in-function-reference.html), in any of the versions.{helps}
  The gate still refuses the ones on its own list of functions with side
  effects (SLEEP, GET_LOCK, LOAD_FILE, ...).
- NOT_BUILTIN_IN: for each version, the names of BUILTIN_FUNCTIONS that
  version's reference doesn't list. On that server the name isn't a
  built-in, so it may be a loadable function an administrator installed:
  the gate refuses it there (sql_gate.py maps a server version to these).
  The lists are per release series, from each series' latest manual.
- INTRODUCED: names a manual marks as added in a patch release (only the
  9.x manuals have that column): refused on any server older than that.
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
    body.append("NOT_BUILTIN_IN = {")
    for v in versions:
        body += ["    " + line for line in _wrapped(f'"{v}":', missing[v])]
        body[-1] += ","
    body += ["}", ""]
    body.append("INTRODUCED = {")
    for name in sorted(since):
        body.append(f'    "{name}": "{since[name]}",')
    body += ["}", ""]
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
    by_version = {v: functions(page("fn", v), reserved_by[v]) for v in versions}
    referenced = set.union(*by_version.values())
    helped: dict[str, str] = {}
    for path in sorted(glob.glob(os.path.join(args.folder, "help-*.tsv"))):
        full = re.sub(r"^help-|\.tsv$", "", os.path.basename(path))
        series = ".".join(full.split(".")[:2])
        if series not in by_version:
            raise SystemExit(f"{os.path.basename(path)}: no manual for {series} "
                             "in the folder")
        names = help_names(path)
        added = (names & referenced) - by_version[series]
        print(f"help tables of MySQL {full}: added to {series}:",
              " ".join(sorted(added)) or "none")
        print("  only in the help tables (left out):",
              " ".join(sorted(names - referenced - reserved)) or "none")
        by_version[series] |= added
        helped[series] = full
    fns = set.union(*by_version.values())
    lacks = {v: fns - by_version[v] for v in versions}
    since: dict[str, str] = {}
    for v in versions:
        since.update(introduced(page("fn", v)))
    spaced: set[str] = set()
    for v in versions:
        spaced |= space_sensitive(page("fnp", v))
    missing = spaced - fns
    if missing:
        raise SystemExit(f"whitespace-sensitive names not in the reference: "
                         f"{sorted(missing)}")
    for v in versions:
        print(f"not built-in in {v}:", " ".join(sorted(lacks[v])) or "none")
    print("introduced in a patch release:",
          " ".join(f"{k} {v}" for k, v in sorted(since.items())) or "none")
    text = render(fns, reserved, spaced, versions, lacks, helped, since)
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
