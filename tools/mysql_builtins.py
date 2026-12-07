#!/usr/bin/env python3
"""Generate plugin/engine/src/truequery/adapters/mysql_builtins.py from
MySQL's reference manuals and from probes of real MySQL servers, read
from files in tools/data/mysql-builtins/ (no network).

The read-only gate lets a MySQL query call only MySQL's built-in
functions (`sql_gate.py`). This tool turns two kinds of input, per MySQL
release series, into the lists the gate reads.

1. manual-<series>.txt: names extracted from three pages of that series'
   manual (the pages themselves aren't committed: MySQL's documentation
   has its own licence). Sections:

       [functions]        "Built-In Function and Operator Reference"
                          (built-in-function-reference.html)
       [introduced]       its "Introduced" column (9.x): NAME VERSION
       [reserved]         words "Keywords and Reserved Words"
                          (keywords.html) marks reserved
       [space_sensitive]  the names "Function Name Parsing and
                          Resolution" (function-resolution.html) lists
                          as special

   To refresh them, download the pages into one folder as `fn-<v>.html`,
   `kw-<v>.html` and `fnp-<v>.html`:

       for v in 8.0 8.4 9.7; do
         for p in fn:built-in-function-reference kw:keywords \\
                  fnp:function-resolution; do
           curl -sL -o "${p%%:*}-$v.html" \\
             "https://dev.mysql.com/doc/refman/$v/en/${p#*:}.html"
         done
       done
       python tools/mysql_builtins.py --extract HTML_DIR

2. probe-<server version>.tsv: what a real server of that version
   answered to `SELECT <NAME>()` (no arguments) for each name, in a
   database with no stored functions: `NAME<TAB>error code`, 0 when it
   ran. 1582 (wrong argument count for a native function) or 0 means the
   server has NAME as a native function, and so does 3566 (access to a
   native function rejected: an internal one only system views may call);
   1305 (FUNCTION does not exist) means it has no such function, and 1123
   (can't initialize function) means NAME is a loadable function (the
   server registers some itself): neither is a built-in. 1064 (syntax
   error) means MySQL's grammar reads `NAME(` itself, so it never
   resolves to a loadable or stored function. Lines starting with # are
   comments.

A name is built-in in a series when
- that series' manual lists it, or its server answered it as native
  (1582, 0 or 3566);
- and its server didn't answer 1305 or 1123 (a manual entry the server
  has no native function for is left out, and reported);
- for a series with no manual of its own (9.1: dev.mysql.com redirects
  the 9.0 to 9.6 manuals to 9.7's), a name its server answered with
  1064 also counts when another series' manual lists it as a function
  (CAST, EXTRACT, ...): the grammar handles it, nothing can replace it.

On top of that, COMPONENT_FUNCTIONS below names functions MySQL moved
out of the server into one of its own components. They count as
built-in in every series, whatever the probes say. This is the owner's
decision, not a probe result, so it is kept apart and printed as such.
MySQL's own versions read only their arguments. From the release that
moved them, the name is no longer reserved for MySQL's function: a
loadable function an administrator installs under it (no privilege
needed to call) or a stored function in the current database (needs
EXECUTE, which the MySQL adapter's role check refuses unless the owner
set allow_write_role) answers instead; with neither, MySQL says
"FUNCTION does not exist".

Then:

    python tools/mysql_builtins.py                  # write
    python tools/mysql_builtins.py DATA_DIR --check  # compare
"""
import argparse
import glob
import html
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "plugin", "engine", "src", "truequery",
                   "adapters", "mysql_builtins.py")
DATA = os.path.join(HERE, "data", "mysql-builtins")
_WORD = re.compile(r"[A-Z_][A-Z0-9_]*")
NATIVE = {"0", "1582", "3566"}
ABSENT = {"1305", "1123"}
KEYWORD = "1064"
SECTIONS = ("functions", "introduced", "reserved", "space_sensitive")
PAGES = {"fn": "built-in-function-reference", "kw": "keywords",
         "fnp": "function-resolution"}

# Functions MySQL moved from the server into one of its own components,
# allowed on every series (owner's decision, 2026-12-06). Each entry: the
# component's name and URN, the release that moved the functions out of
# the server, and where MySQL says so.
COMPONENT_FUNCTIONS = {
    "classic_hashing": {
        "title": "Legacy Hashing Component",
        "urn": "file://component_classic_hashing",
        "names": ("MD5", "SHA", "SHA1"),
        "deprecated_in": "9.4.0",
        "moved_in": "9.6.0",
        "sources": (
            # "Deprecation and Removal Notes": MD5() and SHA1() deprecated
            # as of 9.4.0 (WL #16955)
            "https://dev.mysql.com/doc/relnotes/mysql/9.7/en/news-9-4-0.html",
            # "Security Notes", Important Change: MD5() and SHA1() relocated
            # to a separate component (deprecated in 9.4.0, WL #16955)
            "https://dev.mysql.com/doc/relnotes/mysql/9.7/en/news-9-6-0.html",
            # 7.5.8 Legacy Hashing Component: MD5(), SHA1(), and SHA() as
            # SHA1()'s synonym
            "https://dev.mysql.com/doc/refman/9.7/en/legacy-hashing-component.html",
        ),
    },
}


def _key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


# -- reading the manual's HTML (--extract) ------------------------------------

def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


def _title_version(page: str) -> str:
    m = re.search(r"MySQL (\d+\.\d+) Reference Manual", page)
    return m.group(1) if m else "?"


def _reference_table(page: str) -> str:
    start = page.find('summary="A reference that lists all built-in functions '
                      'and operators."')
    if start < 0:
        raise SystemExit("no function reference table in the page")
    return page[start:page.find("</table>", start)]


def functions(page: str, reserved: set[str]) -> set[str]:
    """`NAME()` entries of the reference table, plus single words listed
    without parentheses that aren't reserved words (the 8.x manuals list
    LAST_DAY that way)."""
    out = set()
    for row in re.findall(r"<tr>(.*?)</tr>", _reference_table(page), re.S):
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
    if len(out) < 300:
        raise SystemExit("too few functions read: the page changed")
    return out


def introduced(page: str) -> dict[str, str]:
    """Names the reference table marks with an "Introduced" version (the
    9.x manuals have that column; 8.0 and 8.4 don't)."""
    table = _reference_table(page)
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


def manual_text(series: str, html_dir: str) -> str:
    """The manual-<series>.txt text for one series' three pages."""
    def page(kind: str) -> str:
        with open(os.path.join(html_dir, f"{kind}-{series}.html"),
                  encoding="utf-8") as handle:
            text = handle.read()
        if _title_version(text) != series:
            raise SystemExit(f"{kind}-{series}.html is the manual for "
                             f"{_title_version(text)}, not {series}")
        return text
    fn, kw, fnp = page("fn"), page("kw"), page("fnp")
    reserved = reserved_words(kw)
    parts = {
        "functions": sorted(functions(fn, reserved)),
        "introduced": [f"{k} {v}" for k, v in sorted(introduced(fn).items())],
        "reserved": sorted(reserved),
        "space_sensitive": sorted(space_sensitive(fnp)),
    }
    lines = [f"# MySQL {series} Reference Manual: names extracted by "
             "tools/mysql_builtins.py --extract from",
             *(f"# https://dev.mysql.com/doc/refman/{series}/en/{p}.html"
               for p in PAGES.values())]
    for section in SECTIONS:
        lines += ["", f"[{section}]", *parts[section]]
    return "\n".join(lines) + "\n"


# -- reading the committed inputs ---------------------------------------------

def read_manual(path: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {s: [] for s in SECTIONS}
    section = None
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = re.fullmatch(r"\[(\w+)\]", line)
            if m:
                if m.group(1) not in out:
                    raise SystemExit(f"{path}: unknown section [{m.group(1)}]")
                section = m.group(1)
            elif section is None:
                raise SystemExit(f"{path}: a name before any section")
            else:
                out[section].append(line)
    if len(out["functions"]) < 300 or len(out["reserved"]) < 200:
        raise SystemExit(f"{path}: too few names")
    return out


def read_probe(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for n, raw in enumerate(handle, 1):
            line = raw.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            name, _, code = line.partition("\t")
            if not _WORD.fullmatch(name) or not code.isdigit() or name in out:
                raise SystemExit(f"{path}:{n}: expected NAME<TAB>error code")
            out[name] = code
    if len(out) < 300:
        raise SystemExit(f"{path}: too few names")
    return out


def _series_of(full: str) -> str:
    return ".".join(full.split(".")[:2])


def build(folder: str) -> tuple[str, list[str]]:
    """The module's text, and the report lines."""
    manuals = {re.sub(r"^manual-|\.txt$", "", os.path.basename(p)): read_manual(p)
               for p in glob.glob(os.path.join(folder, "manual-*.txt"))}
    probes: dict[str, tuple[str, dict[str, str]]] = {}
    for p in glob.glob(os.path.join(folder, "probe-*.tsv")):
        full = re.sub(r"^probe-|\.tsv$", "", os.path.basename(p))
        if not re.fullmatch(r"\d+\.\d+\.\d+", full):
            raise SystemExit(f"{os.path.basename(p)}: name it probe-<x.y.z>.tsv")
        series = _series_of(full)
        if series in probes:
            raise SystemExit(f"two probes for MySQL {series}")
        probes[series] = (full, read_probe(p))
    if not manuals:
        raise SystemExit(f"no manual-<series>.txt in {folder}")
    series_all = sorted(set(manuals) | set(probes), key=_key)
    listed = set().union(*(set(m["functions"]) for m in manuals.values()))
    report: list[str] = []
    have: dict[str, set[str]] = {}
    for s in series_all:
        manual = set(manuals[s]["functions"]) if s in manuals else set()
        full, codes = probes.get(s, ("", {}))
        native = {n for n, c in codes.items() if c in NATIVE}
        absent = {n for n, c in codes.items() if c in ABSENT}
        keyword = {n for n, c in codes.items() if c == KEYWORD}
        names = manual | native
        if s not in manuals:
            names |= keyword & listed
        names -= absent
        have[s] = names
        source = (f"manual {s}" if s in manuals else "no manual of its own") \
            + (f", server {full}" if full else ", no server probe")
        report.append(f"MySQL {s} ({source}): {len(names)} built-in names "
                      "(before component functions)")
        if codes:
            other = {n: c for n, c in codes.items()
                     if c not in NATIVE | ABSENT | {KEYWORD}}
            report.append(f"  probe: {len(codes)} names; native {len(native)}, "
                          f"no native function {len(absent)}, keyword "
                          f"{len(keyword)}, other {len(other)}"
                          + (" (" + ", ".join(f"{n} {c}" for n, c in
                                              sorted(other.items())) + ")"
                             if other else ""))
        if codes and s in manuals:
            def line(label: str, found: set[str]) -> None:
                report.append(f"  {label}: " + (" ".join(sorted(found)) or "none"))
            line("in the manual, server has no native function (1305 or "
                 "1123; left out)", manual & absent)
            line("native on the server, not in the manual (added)",
                 native - manual)
            line("in the manual, a grammar keyword on the server",
                 manual & keyword)
            line("in the manual, other answer from the server",
                 {n for n in manual & set(codes)
                  if codes[n] not in NATIVE | ABSENT | {KEYWORD}})
            line("in the manual, not probed", manual - set(codes))
        elif codes:
            report.append("  keyword answers counted (another manual lists "
                          "them): " + " ".join(sorted(keyword & listed)))
            report.append("  other manuals' functions this server doesn't "
                          "have: " + " ".join(sorted(listed & absent)))
    for component, entry in COMPONENT_FUNCTIONS.items():
        names = set(entry["names"])
        for s in series_all:
            added = names - have[s]
            if added:
                report.append(f"MySQL {s}: {' '.join(sorted(added))} allowed as "
                              f"{entry['title']} ({component}) functions, "
                              f"moved out of the server in {entry['moved_in']}")
            have[s] |= names
    fns = set().union(*have.values())
    lacks = {s: fns - have[s] for s in series_all}
    since: dict[str, str] = {}
    reserved_by = []
    spaced: set[str] = set()
    for s in sorted(manuals, key=_key):
        for entry in manuals[s]["introduced"]:
            name, version = entry.split()
            since[name] = version
        reserved_by.append(set(manuals[s]["reserved"]))
        spaced |= set(manuals[s]["space_sensitive"])
    reserved = set.intersection(*reserved_by)
    if spaced - fns:
        raise SystemExit("whitespace-sensitive names not built-in anywhere: "
                         f"{sorted(spaced - fns)}")
    for s in series_all:
        report.append(f"not built-in in {s}: " + (" ".join(sorted(lacks[s])) or "none"))
    report.append("introduced in a patch release: "
                  + (" ".join(f"{k} {v}" for k, v in sorted(since.items())) or "none"))
    for name, version in sorted(since.items()):
        older = [full for full, codes in probes.values()
                 if codes.get(name) in NATIVE and _key(full) < _key(version)]
        if older:
            report.append(f"  {name}: native on MySQL {', '.join(older)} too, "
                          f"but refused below {version} on every series "
                          "(which earlier release added it isn't documented)")
    report.append(f"{len(fns)} functions, {len(reserved)} reserved words, "
                  f"{len(spaced)} whitespace-sensitive names "
                  f"(MySQL {', '.join(series_all)})")
    text = render(fns, reserved, spaced, series_all, lacks, since,
                  sorted(manuals, key=_key),
                  {s: probes[s][0] for s in sorted(probes, key=_key)},
                  COMPONENT_FUNCTIONS)
    return text, report


# -- writing the module -------------------------------------------------------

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
           since: dict[str, str], manual_series: list[str],
           servers: dict[str, str], components: dict) -> str:
    ms = ", ".join(manual_series)
    sv = ", ".join(servers.values()) or "none"
    head = f'''"""MySQL's built-in function names, reserved words and whitespace-sensitive
function names, for the read-only gate (`sql_gate.py`). Generated: don't
edit by hand; run tools/mysql_builtins.py (inputs in
tools/data/mysql-builtins/).

Sources, per release series ({", ".join(versions)}):
- MySQL's reference manuals {ms}
  (https://dev.mysql.com/doc/refman/<series>/en/...); the 9.0 to 9.6
  manuals redirect to 9.7's, so 9.1 has none of its own;
- real servers, MySQL {sv}:
  `SELECT <NAME>()` with no arguments, in a database with no stored
  functions. An "incorrect parameter count in the call to native
  function" error (1582), or a result, means the server has that native
  function; "FUNCTION does not exist" (1305) means it doesn't, and
  "can't initialize function" (1123) means the name is a loadable
  function;
- COMPONENT_FUNCTIONS: functions MySQL moved out of the server into one
  of its own components, allowed on every series by the owner's decision.
  MySQL's own versions read only their arguments. From the release that
  moved them, a loadable function an administrator installs under the
  name, or a stored function in the current database (needs EXECUTE,
  which the role check refuses unless the owner set allow_write_role),
  answers instead; with neither, MySQL says "FUNCTION does not exist".
  Each maps to its component; the comments name the release that moved
  it and MySQL's own pages.

- BUILTIN_FUNCTIONS: every name that is built-in in any of the series:
  in that series' "Built-In Function and Operator Reference"
  (built-in-function-reference.html) or native on its server, and not
  missing (1305) or loadable (1123) on its server; plus every name in
  COMPONENT_FUNCTIONS. The gate still refuses the ones on its own list
  of functions with side effects (SLEEP, GET_LOCK, LOAD_FILE, ...).
- NOT_BUILTIN_IN: for each series, the names of BUILTIN_FUNCTIONS that
  aren't built-in there. On that server the name may be a loadable
  function an administrator installed: the gate refuses it there
  (sql_gate.py maps a server version to these; a version between two
  series gets only the names both have, so 9.2 to 9.6 get what 9.1 and
  9.7 share).
- INTRODUCED: names a manual marks as added in a patch release (only the
  9.x manuals have that column): refused on any server older than that.
- RESERVED_WORDS: the words "Keywords and Reserved Words" (keywords.html)
  marks reserved in every one of the manuals. MySQL's parser never reads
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
    body.append("COMPONENT_FUNCTIONS = {")
    for component, entry in sorted(components.items()):
        body.append(f"    # {entry['title']} ({entry['urn']}):")
        body.append(f"    # deprecated in MySQL {entry['deprecated_in']}, moved out "
                    f"of the server in {entry['moved_in']}.")
        body += [f"    # {url}" for url in entry["sources"]]
        for name in sorted(entry["names"]):
            body.append(f'    "{name}": "{component}",')
    body += ["}", ""]
    body.append("INTRODUCED = {")
    for name in sorted(since):
        body.append(f'    "{name}": "{since[name]}",')
    body += ["}", ""]
    body += _wrapped("RESERVED_WORDS", reserved) + [""]
    body += _wrapped("SPACE_SENSITIVE", spaced)
    return "\n".join(body) + "\n"


def _compare_or_write(path: str, text: str, check: bool) -> int:
    old = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            old = handle.read()
    if check:
        if old != text:
            print(f"{os.path.relpath(path)} differs: run without --check",
                  file=sys.stderr)
            return 1
        print(f"{os.path.relpath(path)} up to date")
        return 0
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    print(f"wrote {os.path.relpath(path)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folder", nargs="?", default=DATA,
                    help="the inputs (default: tools/data/mysql-builtins)")
    ap.add_argument("--extract", metavar="HTML_DIR",
                    help="write manual-<series>.txt into the folder from "
                         "the manual pages in HTML_DIR")
    ap.add_argument("--check", action="store_true",
                    help="compare instead of writing; exit 1 on a difference")
    args = ap.parse_args()
    if args.extract:
        found = sorted({re.sub(r"^fn-|\.html$", "", os.path.basename(p))
                        for p in glob.glob(os.path.join(args.extract, "fn-*.html"))},
                       key=_key)
        if not found:
            raise SystemExit(f"no fn-<series>.html in {args.extract}")
        status = 0
        for s in found:
            status |= _compare_or_write(os.path.join(args.folder, f"manual-{s}.txt"),
                                        manual_text(s, args.extract), args.check)
        return status
    text, report = build(args.folder)
    print("\n".join(report))
    return _compare_or_write(OUT, text, args.check)


if __name__ == "__main__":
    sys.exit(main())
