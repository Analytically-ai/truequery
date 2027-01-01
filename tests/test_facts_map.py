"""`truequery facts map`: every table once, look-alikes grouped with what was
measured, from the stored facts only. The look-alike lists themselves are
tested in tests/test_facts_tool.py."""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import facts_shop as S
import map_planted as M
import pytest

from truequery import cli, facts as F, factstool as T, mcp_server, project as P

ENTRY = re.compile(r"^(  )?- (.+?): ")
GROUP = re.compile(r"^Group (\d+) of (\d+): (\d+) tables(?: that look alike|, each like "
                   r"one listed above it)")


class Built:
    """A project with a measured SQLite database and its own cache folder."""

    def __init__(self, folder: Path, tables: dict | None = None) -> None:
        self.root, self.cache = S.project(folder / "proj"), folder / "cache"
        path = self.root / "data" / "shop.sqlite"
        if tables is None:
            S.sqlite(path)
        else:
            M.write(path, tables)
        code, _, err = self.run("init", "--from-db", "shop", "--measure")
        assert code == 0, err

    def run(self, *argv) -> tuple[int, str, str]:
        out, err, old = io.StringIO(), io.StringIO(), os.getcwd()
        before = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(self.cache)
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            os.chdir(old)
            if before is None:
                os.environ.pop("XDG_CACHE_HOME")
            else:
                os.environ["XDG_CACHE_HOME"] = before
        return code, out.getvalue(), err.getvalue()

    def page(self, n: int = 1) -> str:
        code, out, err = self.run("facts", "map", *(["--page", str(n)] if n > 1 else []))
        assert (code, err) == (0, ""), err
        return out

    def pages(self) -> list[str]:
        out = [self.page()]
        while f"--page {len(out) + 1}" in out[-1]:
            out.append(self.page(len(out) + 1))
        return out

    def tables(self) -> list[str]:
        con = sqlite3.connect(self.root / "data" / "shop.sqlite")
        try:
            return [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")]
        finally:
            con.close()


def entries(pages: list[str]) -> list[tuple[str, int | None]]:
    """[(a table as listed, its group or None)], in order."""
    out, group = [], None
    for page in pages:
        for line in page.splitlines():
            if m := GROUP.match(line):
                group = int(m[1])
            elif m := ENTRY.match(line):
                out.append((m[2], group if m[1] else None))
                if not m[1]:
                    group = None
    return out


def grouped(pages: list[str]) -> dict[str, int]:
    return {name: g for name, g in entries(pages) if g is not None}


@pytest.fixture(scope="module")
def mid(tmp_path_factory) -> Built:
    return Built(tmp_path_factory.mktemp("mid"), M.warehouse(codes=16, logs=10, extra=20))


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> Built:
    return Built(tmp_path_factory.mktemp("shop"))


# -- every table once -------------------------------------------------------------------------

def test_every_table_is_listed_once_in_the_order_of_its_name(mid):
    pages = mid.pages()
    listed = [name for name, _ in entries(pages)]
    assert sorted(listed) == sorted(mid.tables())
    assert len(listed) == len(set(listed))
    # A group stands where its first table's name puts it.
    firsts = [name for i, (name, g) in enumerate(entries(pages))
              if g is None or i == 0 or entries(pages)[i - 1][1] != g]
    assert firsts == sorted(firsts, key=lambda n: (n.casefold(), n))


def test_pages_are_under_the_limit_and_say_which_is_which(mid):
    pages = mid.pages()
    assert len(pages) > 1
    for n, page in enumerate(pages, 1):
        assert len(page) < T.PAGE_CHARS
        assert page.splitlines()[0].startswith("Connection shop, measured ")
        assert page.splitlines()[-1].startswith(f"Page {n} of {len(pages)}.")
    code, out, err = mid.run("facts", "map", "--page", str(len(pages) + 1))
    assert (code, out) == (2, "") and f"the answer has {len(pages)} pages" in err


def test_a_group_is_never_cut_by_a_page(mid):
    for page in mid.pages():
        lines = page.splitlines()
        for at, line in enumerate(lines):
            if m := GROUP.match(line):
                block = list(itertools.takewhile(lambda x: x.startswith("  "),
                                                 lines[at + 1:]))
                assert len([x for x in block if x.startswith("  - ")]) == int(m[3])


def test_the_first_page_says_what_the_map_is_and_the_others_dont(mid):
    first, *later = mid.pages()
    head = first.splitlines()[1]
    assert head.startswith(f"Map: {len(mid.tables())} tables, each once, by name.")
    assert "nobody has checked what they mean" in head
    assert "truequery facts table NAME" in head
    for page in later:
        lines = page.splitlines()
        assert lines[0] == first.splitlines()[0]
        assert ENTRY.match(lines[1]) or GROUP.match(lines[1])


def test_context_names_the_map_with_a_second_connection(mid):
    (mid.root / "DATA.md").write_text(S.DATA_MD.format(
        spec="kind: sqlite, path: data/shop.sqlite}\n  other: {kind: sqlite, path: o.sqlite")
        + "", encoding="utf-8")
    text = mid.run("context")[1]
    (mid.root / "DATA.md").write_text(S.DATA_MD.format(
        spec="kind: sqlite, path: data/shop.sqlite"), encoding="utf-8")
    [line] = [x for x in text.splitlines() if x.startswith("FACTS: shop:")]
    assert "`truequery facts map --connection shop` lists every table, `truequery facts " \
        "search --connection shop <words>` finds some" in line


# -- groups -------------------------------------------------------------------------------

def test_near_copies_cut_down_copies_renamed_copies_and_one_thing_are_grouped(mid):
    g = grouped(mid.pages())
    for a, b in M.PAIRS:
        assert a in g and g.get(a) == g.get(b), (a, b)


def test_what_belongs_to_a_thing_is_not_grouped_with_it(mid):
    g = grouped(mid.pages())
    for a, b in M.APART:
        assert g.get(a) is None or g.get(a) != g.get(b), (a, b)


def test_a_group_has_at_most_so_many_tables_and_names_the_rest(mid):
    pages = mid.pages()
    sizes = [int(m[3]) for p in pages for line in p.splitlines() if (m := GROUP.match(line))]
    assert sizes and max(sizes) <= T.MAP_GROUP
    # 10 event logs of one shape: one group can't hold them
    assert any(line.startswith("  Also like: ") and "(group " in line
               for p in pages for line in p.splitlines())


def test_each_table_in_a_group_says_how_it_differs(mid):
    text = "\n".join(mid.pages())
    staging = text[text.index("  - sales_staging: "):].splitlines()
    assert staging[0] == ("  - sales_staging: 1,900 rows, 7 columns, one row per sale_id, "
                          + staging[0].rsplit(", ", 1)[1])
    assert staging[1].startswith("    near-copy of sales: 7 columns the same; sale_id: ")
    assert "of the values here are in sales" in staging[1]
    near = text[text.index("  - sales_2023: "):].splitlines()[1]
    assert near.startswith("    near-copy of sales: 7 columns the same; only here: batch_no; "
                           "sale_id: no value is in both")
    cut = text[text.index("  - shipments_lite: "):].splitlines()[1]
    assert cut == ("    cut-down copy of shipments (most of its columns are there): 8 "
                   "columns the same; only there: insured, fragile, signed and 2 more; "
                   "shipment_id: 100% of the values here are in shipments, 40% back")
    renamed = text[text.index("  - sales_backup: "):].splitlines()[1]
    assert renamed.startswith("    may hold the same thing as ") and " match (" in renamed


def test_a_table_in_no_group_is_one_short_line(mid):
    pages = mid.pages()
    lines = [x for p in pages for x in p.splitlines()]
    at = next(i for i, x in enumerate(lines) if x.startswith("- returns: "))
    assert lines[at] == "- returns: 200 rows, 4 columns, one row per return_id, " + \
        lines[at].rsplit(", ", 1)[1]
    assert re.search(r", (no links|1 link|\d+ links)$", lines[at])
    assert not lines[at + 1].startswith("  ")


def test_the_groups_come_from_the_lists_table_shows(mid):
    """One source: a table in a group is under Look-alikes or May hold the same
    thing in `facts table` of at least one other table of its group."""
    g = grouped(mid.pages())
    by_group: dict[int, list[str]] = {}
    for name, n in g.items():
        by_group.setdefault(n, []).append(name)
    for names in by_group.values():
        shown = {}
        for name in names:
            code, out, _ = mid.run("facts", "table", name)
            text = out
            page = 2
            while f"--page {page}" in text:
                text += mid.run("facts", "table", name, "--page", str(page))[1]
                page += 1
            alike = text.split("Look-alikes:", 1)[-1] if "Look-alikes:" in text else ""
            maybe = text.split("May hold the same thing", 1)[-1] \
                if "May hold the same thing" in text else ""
            listed = alike + maybe
            shown[name] = {x for x in names if x != name and re.search(
                rf"(^|[ (]){re.escape(x)}[ ,:(]", listed.split("\nJoins:")[0], re.M)}
        for name in names:
            assert any(name in shown[x] or x in shown[name] for x in names if x != name), name


# -- what it never shows -------------------------------------------------------------------

def test_no_value_from_the_data_is_on_the_map(shop, mid):
    for built, values in ((shop, S.SECRETS + ("Region 1", "S001", "SKU-0007")),
                          (mid, ("City 1", "SKU00001", "Thing 1", "Store 1", "2024-",
                                 "view", "click", "retail", "home"))):
        text = "\n".join(built.pages())
        for v in values:
            assert v not in text.replace("view, not measured", ""), v
        assert "'" not in text.replace("isn't", "").replace("can't", "") \
            .replace("doesn't", "").replace("aren't", "")


def test_the_map_reads_only_the_facts_file(mid, tmp_path):
    db = mid.root / "data" / "shop.sqlite"
    moved = tmp_path / "away.sqlite"
    db.rename(moved)
    try:
        assert mid.pages()
    finally:
        moved.rename(db)


def test_without_facts_it_says_how_to_make_them(tmp_path):
    root = S.project(tmp_path / "p")
    out, err = io.StringIO(), io.StringIO()
    old, before = os.getcwd(), os.environ.get("XDG_CACHE_HOME")
    os.environ["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    os.chdir(root)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["facts", "map"])
    finally:
        os.chdir(old)
        if before is None:
            os.environ.pop("XDG_CACHE_HOME")
        else:
            os.environ["XDG_CACHE_HOME"] = before
    assert code == 2 and out.getvalue() == ""
    assert "truequery init --from-db shop --measure" in err.getvalue()


# -- the same every time --------------------------------------------------------------------

def test_the_same_facts_give_the_same_bytes_in_another_process(mid):
    env = dict(os.environ, XDG_CACHE_HOME=str(mid.cache))
    got = set()
    for seed in ("0", "1", "4242"):
        p = subprocess.run([sys.executable, "-m", "truequery.cli", "facts", "map",
                            "--page", "2"], cwd=mid.root, capture_output=True,
                           env={**env, "PYTHONHASHSEED": seed}, timeout=120)
        assert p.returncode == 0, p.stderr
        got.add(p.stdout)
    assert len(got) == 1
    # A child process writes text-mode newlines: "\r\n" on Windows.
    assert got.pop().decode("utf-8").replace("\r\n", "\n") == mid.page(2)


# -- names of any length -------------------------------------------------------------------

def test_long_names_are_shortened_and_a_group_stays_on_one_page(tmp_path):
    long = "x" * 150
    tables = {f"{long}_{n:02d}_{name}": spec for n, (name, spec) in enumerate(
        M.warehouse(codes=12, logs=8).items())}
    built = Built(tmp_path, tables)
    pages = built.pages()
    for page in pages:
        assert len(page) < T.PAGE_CHARS
    listed = [name for name, _ in entries(pages)]
    assert len(listed) == len(tables)
    assert all(len(name) <= T.NAME_CHARS for name in listed)
    assert all("…" in name for name in listed)
    assert "is longer than " in "\n".join(pages)
    test_a_group_is_never_cut_by_a_page(built)


def test_a_full_group_of_the_longest_names_and_keys_stays_on_one_page(tmp_path):
    cols = [f"c{i}_" + "z" * 70 for i in range(4)]
    spec = ", ".join(f"{c} INTEGER" for c in cols) + f", PRIMARY KEY ({', '.join(cols[:3])})"
    tables = {f"{'y' * 120}_{n}": (spec, [(i, i + n, i * 2, i % 7) for i in range(40)])
              for n in range(T.MAP_GROUP)}
    built = Built(tmp_path, tables)
    pages = built.pages()
    sizes = [int(m[3]) for p in pages for line in p.splitlines() if (m := GROUP.match(line))]
    assert max(sizes) >= 6
    assert all(len(page) < T.PAGE_CHARS for page in pages)
    test_a_group_is_never_cut_by_a_page(built)
    # A full group of them, the first a cut-down copy of every other, with the
    # longest heading: what a page can hold, once its words are shortened.
    os.environ["XDG_CACHE_HOME"], before = str(built.cache), os.environ.get("XDG_CACHE_HOME")
    try:
        facts = T.load(str(built.root), "shop", P.load_config(str(built.root))["connections"])
    finally:
        os.environ.pop("XDG_CACHE_HOME") if before is None else \
            os.environ.__setitem__("XDG_CACHE_HOME", before)
    first, *rest = sorted(facts.tables, key=T._by_name)
    copy = {"kind": F.CUT_DOWN, "tables": [], "columns": [], "only_in": [[], []]}
    group = [(first, None, None), *((t, first, {**copy, "tables": [t.name, first.name]})
                                    for t in rest)]
    head = "\n".join([T.first_line(facts), "x" * 520])
    room = T.PAGE_CHARS - len(head) - 80
    block = T._group_block(facts, 99, 99, group, rest[:3], {}, room)
    assert len(group) == T.MAP_GROUP and sum(len(line) + 1 for line in block) <= room
    # With nothing but each table's kind, its size and how it differs, it
    # fits with room for the largest counts.
    assert sum(len(line) + 1 for line in block) <= room - T.MAP_GROUP * 60
    assert block[-2] == "  Also like: 3 tables elsewhere on the map"
    assert block[-1].startswith("  More near-copies may exist: ")   # the build kept 5 each


def test_a_key_of_many_columns_names_the_first_three(tmp_path):
    cols = ", ".join(f"part_{n} INTEGER" for n in range(5))
    built = Built(tmp_path, {"wide": (cols + ", PRIMARY KEY (part_0, part_1, part_2, part_3, "
                                      "part_4)", [tuple(i * 10 + k for k in range(5))
                                                  for i in range(30)])})
    [line] = [x for x in built.page().splitlines() if x.startswith("- wide: ")]
    assert ", one row per part_0 + part_1 + part_2 + 2 more columns, " in line


def test_one_table_and_an_empty_database_of_tables(tmp_path):
    built = Built(tmp_path, {"only": ("id INTEGER, label TEXT", [(1, "a"), (2, "b")])})
    page = built.page()
    assert "Page 1 of" not in page
    assert [name for name, _ in entries([page])] == ["only"]
    assert "Group " not in page


def test_facts_without_tables_give_a_map_that_says_so():
    facts = T.Facts("shop", [T._database(dict(T._EMPTY), "sqlite", "main", True)])
    head, blocks = T.database_map(facts)
    assert head == T.first_line(facts)
    [[says]] = blocks
    assert says.startswith("Map: 0 tables, each once, by name.")


def test_a_view_is_listed_and_counted(shop):
    text = "\n".join(shop.pages())
    assert "(1 of them a view)" in text.splitlines()[1]
    assert "- paid: a view, not measured, 8 columns" in text


def test_a_map_of_an_unfinished_build_says_so_first(tmp_path, monkeypatch):
    built = Built(tmp_path, {
        "orders": ("id INTEGER, buyer_id INTEGER", [(i, i % 30 * 7 + 600) for i in range(1, 301)]),
        "buyers": ("id INTEGER, label TEXT", [(i * 7 + 600, f"b{i}") for i in range(30)])})
    [file] = built.cache.glob("truequery/facts/*/facts.json")
    doc = json.loads(file.read_text(encoding="utf-8"))
    piece = {"piece": "table", "digest": "0" * 32, "name": "main.orders", "values": True,
             "table": doc["tables"]["main.orders"], "not_checked": []}
    monkeypatch.setenv("XDG_CACHE_HOME", str(built.cache))
    store = F.Store(file.parent.name, str(built.root))
    file.unlink()
    store.add_piece(piece, None)
    page = built.page()
    assert page.splitlines()[1].startswith("The build isn't finished")
    assert page.splitlines()[2].startswith("Map: 1 table, each once")
    assert [name for name, _ in entries([page])] == ["orders"]
    [line] = T.context_lines(str(built.root), P.load_config(str(built.root)))
    assert "the build isn't finished" in line
    assert "`truequery facts map` lists every measured table" in line


# -- MCP -------------------------------------------------------------------------------------

def over_mcp(built: Built, monkeypatch, **arguments) -> tuple[str, bool]:
    monkeypatch.setenv("XDG_CACHE_HOME", str(built.cache))
    server = mcp_server.MCPServer(root=str(built.root))
    result = server._call_tool("truequery_facts", arguments)
    return result["content"][0]["text"], result["isError"]


def test_mcp_gives_the_same_map(mid, monkeypatch):
    text, is_error = over_mcp(mid, monkeypatch, question="map", page=2)
    assert not is_error
    head, _, body = text.partition("\n\n")
    assert head == "answered from facts measured earlier; nothing was run"
    assert body.replace("The next: page: 3", "The next: --page 3") + "\n" == mid.page(2)


@pytest.mark.parametrize("arguments, said", [
    ({"question": "map", "text": "orders"}, "question 'map' takes no 'text'"),
    ({"question": "map", "to": "x"}, "goes with question 'path'"),
    ({"question": "table"}, "missing required argument: text"),
    ({"question": "search"}, "missing required argument: text")])
def test_mcp_map_arguments_are_checked(mid, monkeypatch, arguments, said):
    text, is_error = over_mcp(mid, monkeypatch, **arguments)
    assert is_error and said in text, text


def test_the_tool_lists_the_map():
    [spec] = [t for t in mcp_server.TOOL_SPECS if t["name"] == "truequery_facts"]
    assert "map" in spec["inputSchema"]["properties"]["question"]["enum"]
    assert spec["inputSchema"]["required"] == ["question"]
    assert json.dumps(spec)


# -- large databases ---------------------------------------------------------------------

def _exhaustive(alike, n: int) -> list:
    """What `_Alike._direct` gave before it learnt to skip tables: every
    table that shares anything with this one, scored."""
    t, under, agree = alike.tables[n], alike._under(n), alike._agree(n)
    others = {m for having, some in zip(alike.having, (
        alike.words[n], alike.columns[n], {(id(t.db), k) for k in alike.keys[n]}))
        for x in some for m in having[x]}
    others |= {m for m, x in enumerate(alike.tables) if x.db is t.db and x.name in agree}
    near = {m for m, x in enumerate(alike.tables) if m != n and x.db is t.db and x.name in {
        name for c in t.db.copies.get(t.name, ()) for name in c["tables"]}}
    scored = sorted((-round(alike._score(n, m, under, agree), 6), alike.tables[m].name, m)
                    for m in others - {n, *near})
    return [(s, m) for s, _, m in scored if -s >= max(T.LIKE, -T.LIKE_BEST * scored[0][0])
            ][:T.MAX_LIKE]


@pytest.fixture(scope="module")
def dense(tmp_path_factory) -> Built:
    return Built(tmp_path_factory.mktemp("dense"), M.dense(150))


@pytest.fixture(scope="module")
def agreeing(tmp_path_factory) -> Built:
    return Built(tmp_path_factory.mktemp("agreeing"), M.agreeing(60))


def _facts(built: Built) -> T.Facts:
    before = os.environ.get("XDG_CACHE_HOME")
    os.environ["XDG_CACHE_HOME"] = str(built.cache)
    try:
        config = P.load_config(str(built.root))
        return T.load(str(built.root), "shop", config["connections"], values=False)
    finally:
        if before is None:
            os.environ.pop("XDG_CACHE_HOME")
        else:
            os.environ["XDG_CACHE_HOME"] = before


@pytest.mark.parametrize("which", ["mid", "dense", "agreeing", "shop"])
def test_the_look_alikes_are_those_of_scoring_every_table(which, request):
    alike = _facts(request.getfixturevalue(which)).alike
    for n in range(len(alike.tables)):
        assert alike._direct(n) == _exhaustive(alike, n), alike.tables[n].name


def test_tables_that_only_share_same_value_columns_still_look_alike(agreeing):
    alike = _facts(agreeing).alike
    assert all(alike._direct(n) for n in range(len(alike.tables)))


def test_a_map_of_many_alike_tables_scores_few_pairs(dense, monkeypatch):
    facts, calls = _facts(dense), []
    real = T._Alike._score
    monkeypatch.setattr(T._Alike, "_score", lambda self, *a: calls.append(1) or real(self, *a))
    T.database_map(facts)
    n = len(facts.tables)
    assert len(calls) < 25 * n, f"{len(calls)} pairs scored for {n} tables"


# -- worked out once ------------------------------------------------------------------------

@pytest.fixture
def counted(monkeypatch) -> list:
    calls, real = [], T.database_map
    monkeypatch.setattr(T, "database_map", lambda facts: calls.append(1) or real(facts))
    return calls


def _map_file(built: Built) -> Path:
    [file] = built.cache.glob("truequery/facts/*/facts.json")
    return file.with_name("map.json")


def test_the_map_is_worked_out_once_for_the_same_facts(tmp_path, counted):
    built = Built(tmp_path, M.warehouse())
    pages = built.pages()
    assert len(pages) > 1 and len(counted) == 1
    assert pages == [p + "\n" for p in T.pages(*T.database_map(_facts(built)))]
    if os.name != "nt":
        assert _map_file(built).stat().st_mode & 0o777 == 0o600
    assert built.pages() == pages and len(counted) == 2      # the last call above


def test_new_facts_or_new_code_make_a_new_map(tmp_path, counted, monkeypatch):
    built = Built(tmp_path, M.warehouse())
    first = built.page()
    facts = _map_file(built).with_name("facts.json")
    facts.write_text(json.dumps(json.loads(facts.read_text("utf-8"))) + "\n", "utf-8")
    assert built.page() == first and len(counted) == 2
    monkeypatch.setattr(T, "_CODE", "another build")
    assert built.page() == first and len(counted) == 3
    assert built.page() == first and len(counted) == 3


@pytest.mark.parametrize("text", ["", "not json", '{"version":1,"key":"x', '{"version": 1, "key": "x"}',
                                  "[1]", "[" * 100_000,
                                  '{"version": 1, "key": "K", "head": 1, "blocks": [[2]]}'])
def test_a_damaged_map_file_is_worked_out_again(tmp_path, counted, text):
    built = Built(tmp_path, M.warehouse())
    first = built.page()
    _map_file(built).write_text(text, "utf-8")
    assert built.page() == first and len(counted) == 2
    assert built.page() == first and len(counted) == 2     # replaced: warm again
    assert json.loads(_map_file(built).read_text("utf-8"))["version"] == 1


@pytest.mark.skipif(os.name == "nt", reason="links need privileges on Windows")
def test_the_map_file_is_never_written_through_a_link(tmp_path, counted):
    built = Built(tmp_path, M.warehouse())
    first, outside = built.page(), tmp_path / "outside.txt"
    outside.write_text("mine", "utf-8")
    _map_file(built).unlink()
    _map_file(built).symlink_to(outside)
    assert built.page() == first
    assert outside.read_text("utf-8") == "mine"


def test_an_unfinished_build_keeps_no_map(tmp_path, counted):
    built = Built(tmp_path, M.warehouse())
    kept = _map_file(built)
    kept.with_name("facts.json").unlink()
    built.run("facts", "map")
    assert not kept.exists()


def test_forgetting_the_facts_removes_the_map(tmp_path):
    built = Built(tmp_path, M.warehouse())
    built.page()
    assert _map_file(built).exists()
    code, _, err = built.run("facts", "forget", "--connection", "shop")
    assert code == 0, err
    assert not list(built.cache.glob("truequery/facts/*/*"))


def test_a_small_table_without_a_key_says_what_table_says(tmp_path):
    big = {f"x{i}": i % 5 for i in range(40)}
    built = Built(tmp_path, {
        "codes": ("code INTEGER, label TEXT", [(i, f"c{i}") for i in range(1, 13)]),
        "events": ("kind INTEGER, note TEXT", [(v, "same") for v in big.values()])})
    lines = {m.group(2): line for page in built.pages() for line in page.splitlines()
             if (m := ENTRY.match(line))}
    assert lines["codes"] == "- codes: 12 rows, 2 columns, too few rows to look for a key, no links"
    assert lines["events"] == "- events: 40 rows, 2 columns, no key, no links"
    _, table, _ = built.run("facts", "table", "codes")
    assert "or too few rows to tell" in table


def test_near_copies_the_build_left_out_are_named(dense, agreeing):
    facts = _facts(dense)
    db = facts.databases[0]
    [left] = [x["count"] for x in db.doc["not_checked"] if x["what"] == "near-copies"]
    full = {t.shown for t in facts.tables
            if len(db.copies.get(t.name, ())) >= T.COPIES_PER_TABLE}
    pages = dense.pages()
    assert f"left out {left:,} more near-copy pairs" in pages[0].split("\nGroup ")[0]
    assert f"keeps at most {T.COPIES_PER_TABLE} near-copies for each table" in pages[0]
    said = [line for page in pages for line in page.splitlines()
            if line.startswith("  More near-copies may exist: ")]
    assert said and all(f"the {T.COPIES_PER_TABLE} the build keeps" in line for line in said)
    assert any("each table here has" in line for line in said)
    assert max(len(line) for line in said) < 200
    groups = [block for page in pages for block in page.split("\nGroup ")[1:]]
    for block in groups:
        members = {m.group(2) for line in block.splitlines()
                   if (m := ENTRY.match(line)) and m.group(1)}
        if members & full:
            assert "  More near-copies may exist: " in block
        else:
            assert "More near-copies may exist" not in block
    assert not any("near-copy pairs" in page or "More near-copies" in page
                   for page in agreeing.pages())


@pytest.mark.parametrize("which", ["mid", "dense"])
def test_a_group_says_all_look_alike_only_when_each_pair_does(which, request):
    built = request.getfixturevalue(which)
    facts = _facts(built)
    paired = {frozenset((a.shown, b.shown)) for _, a, b, _ in facts.alike.pairs()}
    kinds = set()
    for page in built.pages():
        for block in page.split("\nGroup ")[1:]:
            head, *lines = block.splitlines()
            members = [m.group(2) for line in lines if (m := ENTRY.match(line)) and m.group(1)]
            every = all(frozenset(p) in paired for p in itertools.combinations(members, 2))
            kinds.add(every)
            assert ("tables that look alike" in head) == every, head
            assert ("each like one listed above it" in head) != every, head
    assert kinds == {True, False} if which == "mid" else kinds


def test_a_cache_inside_the_project_gets_no_map(tmp_path, counted):
    """The build refuses a facts folder inside the project; the map, which
    only reads facts kept there some other way, writes nothing there either."""
    built = Built(tmp_path, M.warehouse())
    first = built.page()
    inside = built.root / ".cache"
    shutil.move(str(built.cache), str(inside))
    built.cache = inside
    for kept in inside.rglob("map.json"):
        kept.unlink()
    before = sorted(p.relative_to(built.root) for p in built.root.rglob("*"))
    assert built.page() == first
    assert sorted(p.relative_to(built.root) for p in built.root.rglob("*")) == before


def test_a_map_worked_out_while_the_facts_are_forgotten_is_not_kept(tmp_path, counted,
                                                                   monkeypatch):
    built = Built(tmp_path, M.warehouse())
    folder = _map_file(built).parent
    real = T.database_map

    def forget_meanwhile(facts):
        for f in folder.iterdir():
            f.unlink()
        return real(facts)
    monkeypatch.setattr(T, "database_map", forget_meanwhile)
    _map_file(built).unlink(missing_ok=True)
    built.page()
    assert not (folder / "map.json").exists()
