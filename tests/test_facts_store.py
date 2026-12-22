"""The facts store: where it is, what may be in it, and how it goes away.
Nothing here measures a database (tests/test_facts_measure.py does)."""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import stat
from pathlib import Path

import pytest

from truequery import cli, facts as F, project as P, settings

SECRET = "zebra-quartz-7731"
NAMES = {"main", "main.orders", "main.old", "id", "status", "day", "TEXT", "INTEGER",
         "DATE", "string", "integer", "date"}
AT = "2026-01-02T03:04:05+00:00"


def doc(values=True):
    columns = {"id": {"nulls": 0, "distinct": 30, "whole": True},
               "day": {"nulls": 0, "distinct": 30, "min": "2024-01-01",
                       "max": "2024-01-30"},
               "status": {"nulls": 0, "distinct": 2, "max_length": 17,
                          "digits": False, "values": [SECRET, "paid"]}}
    out = {
        "version": 1, "truequery": "0.0.0", "kind": "sqlite", "database": "main",
        "started": AT, "finished": AT, "values": True,
        "tables": {"main.orders": {
            "type": "table",
            "declared": {"columns": {
                "id": {"type": "integer", "native": "INTEGER", "nullable": False},
                "day": {"type": "date", "native": "DATE", "nullable": False},
                "status": {"type": "string", "native": "TEXT", "nullable": True}},
                "keys": []},
            "measured": {"at": AT, "rows": 30, "all_rows": True,
                         "columns": columns, "keys": [["id"]]}}},
        "links": [], "near_copies": [], "not_checked": [],
        "read": {"queries": 3, "rows": 90}, "digests": {},
    }
    if not values:
        F.strip_values(out)
    return out


def project(tmp_path: Path, name="proj", db="shop.sqlite") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nconnections:\n"
        f"  shop: {{kind: sqlite, path: {db}}}\n"
        "  my: {kind: mysql, dsn_env: FACTS_MY}\n"
        "  pg: {kind: postgres, dsn_env: FACTS_PG}\n"
        "  duck: {kind: duckdb, path: x.duckdb}\n```\n", encoding="utf-8")
    con = sqlite3.connect(root / "shop.sqlite")
    con.execute("CREATE TABLE orders (id INTEGER, status TEXT)")
    con.commit()
    con.close()
    return root


def conns(root: Path) -> dict:
    return P.load_config(str(root))["connections"]


def filled(root: Path, name="shop") -> F.Store:
    target = F.resolve(str(root), name, conns(root))
    store = F.Store(target.id)
    store.set_meta(kind=target.kind, database=target.database, values=True,
                   connection_id=target.connection_id)
    store.write_facts(doc(), NAMES)
    return store


# -- where --------------------------------------------------------------------

def test_outside_the_project_private_and_atomic(tmp_path, isolated_home):
    root = project(tmp_path)
    before = sorted(os.listdir(root))
    store = filled(root)
    store.add_piece({"piece": "table", "digest": "0" * 32, "name": "main.orders",
                     "values": True}, NAMES)
    assert Path(store.folder).parent == isolated_home / ".cache/truequery/facts"
    assert sorted(os.listdir(root)) == before
    assert not [n for n in os.listdir(store.folder) if n.endswith(".tmp")]
    if os.name != "nt":
        for folder in (store.folder, os.path.dirname(store.folder)):
            assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700
        for name in os.listdir(store.folder):
            assert stat.S_IMODE(os.stat(store.path(name)).st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_a_folder_others_could_read_is_closed(tmp_path, isolated_home):
    (isolated_home / ".cache/truequery/facts").mkdir(parents=True, mode=0o755)
    store = filled(project(tmp_path))
    assert stat.S_IMODE(os.stat(os.path.dirname(store.folder)).st_mode) == 0o700


def test_no_home_folder_is_refused(tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    monkeypatch.setattr(os.path, "expanduser", lambda p: p)
    with pytest.raises(F.FactsError, match="no home folder"):
        filled(root)
    monkeypatch.chdir(root)
    assert cli.main(["facts", "status"]) == 2
    assert "no home folder" in capsys.readouterr().err


@pytest.mark.parametrize("where", ["truequery", "truequery/facts", "id", "file"])
def test_a_link_is_never_followed(tmp_path, isolated_home, monkeypatch, capsys, where):
    root = project(tmp_path)
    target = F.resolve(str(root), "shop", conns(root))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine", encoding="utf-8")
    cache = isolated_home / ".cache"
    spot = cache / {"id": f"truequery/facts/{target.id}",
                    "file": f"truequery/facts/{target.id}/progress.jsonl"
                    }.get(where, where)
    spot.parent.mkdir(parents=True)
    victim = outside / "keep.txt" if where == "file" else outside
    try:
        spot.symlink_to(victim, target_is_directory=where != "file")
    except OSError:
        pytest.skip("no symbolic links here")
    store = F.Store(target.id)
    with pytest.raises(F.FactsError, match="symbolic link"):
        store.add_piece({"piece": "table"}, NAMES)
    monkeypatch.chdir(root)
    cli.main(["facts", "status", "--connection", "shop"])
    cli.main(["facts", "forget", "--connection", "shop"])
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "mine"
    assert os.listdir(outside) == ["keep.txt"]


@pytest.mark.parametrize("where", ["cache", "deep", "home", "link", "same"])
def test_never_inside_the_project(tmp_path, monkeypatch, where):
    root = project(tmp_path)
    inside = {"cache": root / ".cache", "deep": root / "a" / "b", "same": root,
              "home": root, "link": tmp_path / "link"}[where]
    if where == "link":
        (root / "real").mkdir()
        try:
            inside.symlink_to(root / "real", target_is_directory=True)
        except OSError:
            pytest.skip("no symbolic links here")
    if where == "home":
        monkeypatch.delenv("XDG_CACHE_HOME")
        monkeypatch.setenv("HOME", str(inside))
        monkeypatch.setenv("USERPROFILE", str(inside))
    else:
        monkeypatch.setenv("XDG_CACHE_HOME", str(inside))
    before = sorted(p for p in root.rglob("*"))
    with pytest.raises(F.FactsError, match="set (it|XDG_CACHE_HOME) to") as err:
        F.require_outside(str(root))
    assert "XDG_CACHE_HOME" in str(err.value) and "inside the project" in str(err.value)
    target = F.resolve(str(root), "shop", conns(root))
    store = F.Store(target.id, target.root)        # and the writer itself
    for write in (lambda: store.set_meta(values=True),
                  lambda: store.write_facts(doc(), NAMES),
                  lambda: F.turn_values_off(target)):
        with pytest.raises(F.FactsError, match="inside the project"):
            write()
    assert sorted(p for p in root.rglob("*")) == before


def test_a_project_inside_the_home_folder_is_fine(tmp_path, monkeypatch):
    root = project(tmp_path)
    (tmp_path / ".git").mkdir()          # many people keep their home in Git
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "project.cache"))
    F.require_outside(str(root))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    target = F.resolve(str(root), "shop", conns(root))
    F.turn_values_off(target)
    assert F.Store(target.id, target.root).meta()["values"] is False


# -- which database -------------------------------------------------------------

def test_identity_never_uses_the_password(tmp_path, monkeypatch):
    root = project(tmp_path)

    def ident(dsn, schema=None):
        monkeypatch.setenv("FACTS_MY", dsn)
        return F.resolve(str(root), "my", conns(root), schema)
    seen = []
    real = F._hash
    monkeypatch.setattr(F, "_hash", lambda parts: seen.append(parts) or real(parts))
    one = ident("mysql://ro:hunter2@DB.example:3306/shop")
    assert one == ident("mysql://ro:other@db.example/shop")
    assert "hunter2" not in json.dumps(seen)
    for other in ("mysql://rw:hunter2@db.example/shop",
                  "mysql://ro:hunter2@db2.example/shop",
                  "mysql://ro:hunter2@db.example:3307/shop",
                  "mysql://ro:hunter2@db.example/crm",
                  "mysql://ro:hunter2@/shop?unix_socket=/tmp/my.sock"):
        assert ident(other).id != one.id
    assert ident("mysql://ro:x@db.example/shop", "shop") == one
    crm = ident("mysql://ro:x@db.example/shop", "crm")
    assert crm.id != one.id and crm.connection_id == one.id and crm.database == "crm"
    with pytest.raises(F.FactsError, match="--schema"):
        ident("mysql://ro:x@db.example/")


def test_two_projects_share_a_database_and_a_third_cant_reach_it(tmp_path, monkeypatch):
    a = project(tmp_path, "a")
    b = project(tmp_path, "b")
    monkeypatch.setenv("FACTS_MY", "mysql://ro:x@db.example/shop")
    ids = {F.resolve(str(r), "my", conns(r)).id for r in (a, b)}
    assert len(ids) == 1
    assert F.resolve(str(a), "shop", conns(a)).id != F.resolve(str(b), "shop", conns(b)).id
    monkeypatch.delenv("FACTS_MY")
    with pytest.raises(F.FactsError, match="FACTS_MY isn't set"):
        F.resolve(str(a), "my", conns(a))
    there = F.resolve(str(a), "shop", conns(a))
    (a / "shop.sqlite").unlink()
    with pytest.raises(F.FactsError, match="isn't there"):
        F.resolve(str(a), "shop", conns(a))
    assert F.resolve(str(a), "shop", conns(a), must_exist=False) == there


def test_one_file_has_one_store_however_it_is_spelled(tmp_path):
    root = project(tmp_path)
    (root / "data").mkdir()
    (root / "shop.sqlite").rename(root / "data" / "shop.sqlite")
    if not (root / "DATA" / "Shop.sqlite").exists():
        pytest.skip("this disk tells upper case from lower")
    spelled = {F.resolve(str(r), "x", {"x": {"kind": "sqlite", "path": p}}).id
               for r, p in ((root, "data/shop.sqlite"), (root, "Data/SHOP.sqlite"),
                            (tmp_path / "PROJ", "data/shop.sqlite"))}
    assert len(spelled) == 1


# -- what may be in it -------------------------------------------------------------

@pytest.mark.parametrize("change", [
    lambda c: c.update(example=SECRET),                 # an unknown field
    lambda c: c.update(sample=[SECRET]),
    lambda c: c.update(nulls=SECRET),                   # text in a count
    lambda c: c.update(personal=SECRET),                # text that isn't our word
    lambda c: c.update(not_measured={"reason": SECRET}),
    lambda c: c.update(not_measured={"reason": "query failed", "code": SECRET}),
    lambda c: c.update(personal="by its name"),         # a value beside the reason
    lambda c: c.update(values=[str(i) for i in range(51)]),
    lambda c: c.update(values=["x" * 201]),
])
def test_the_writer_refuses_a_value_anywhere_else(tmp_path, change):
    store = filled(project(tmp_path))
    before = Path(store.path("facts.json")).read_bytes()
    bad = doc()
    change(bad["tables"]["main.orders"]["measured"]["columns"]["status"])
    with pytest.raises(ValueError) as err:
        store.write_facts(bad, NAMES)
    assert SECRET not in str(err.value)
    assert Path(store.path("facts.json")).read_bytes() == before


def test_the_writer_refuses_names_the_catalog_doesnt_have(tmp_path):
    store = filled(project(tmp_path))
    for path in (["tables", "main.orders", "measured", "keys"], ["near_copies"]):
        bad = doc()
        node = bad
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = [[SECRET]] if path[-1] == "keys" else [{"tables": [SECRET]}]
        with pytest.raises(ValueError, match="catalog") as err:
            store.write_facts(bad, NAMES)
        assert SECRET not in str(err.value)


def test_values_off_means_the_writer_refuses_one(tmp_path):
    store = filled(project(tmp_path))
    bad = doc()
    bad["values"] = False
    with pytest.raises(ValueError, match="values are off"):
        store.write_facts(bad, NAMES)
    piece = {"piece": "table", "values": False,
             "table": copy.deepcopy(doc()["tables"]["main.orders"])}
    with pytest.raises(ValueError, match="values are off"):
        store.add_piece(piece, NAMES)


def test_no_field_holds_text_unless_it_is_listed():
    """Every leaf the format knows either refuses free text or is one of
    VALUE_FIELDS."""
    loose = []

    def walk(spec, where):
        if isinstance(spec, dict):
            for k, v in spec.items():
                walk(v, f"{where}.{k}")
        elif isinstance(spec, list):
            walk(spec[0], where)
        elif isinstance(spec, F._Map):
            walk(spec.of, where)
        elif spec is not F._Name:
            if spec(SECRET) or spec([SECRET]):
                loose.append(where.rsplit(".", 1)[1])
    walk(F._FACTS, "facts")
    walk(F._PIECE, "piece")
    assert set(loose) == {"min", "max", "values"} and set(loose) < set(F.VALUE_FIELDS)


def test_drop_values_reaches_every_file(tmp_path):
    store = filled(project(tmp_path))
    store.add_piece({"piece": "table", "values": True, "name": "main.orders",
                     "table": doc()["tables"]["main.orders"]}, NAMES)
    Path(store.path("facts.json.123.tmp")).write_text(SECRET, encoding="utf-8")
    with store.lock():
        assert store.drop_values() is True
        assert store.drop_values() is False
    for name in os.listdir(store.folder):
        assert SECRET not in Path(store.path(name)).read_text(encoding="utf-8")
    assert store.facts()["tables"]["main.orders"]["measured"]["columns"][
        "status"]["distinct"] == 2
    assert len(store.pieces()) == 1


def test_a_marked_column_loses_its_values_at_once(tmp_path):
    store = filled(project(tmp_path))
    piece = {"piece": "table", "values": True, "name": "main.orders",
             "table": doc()["tables"]["main.orders"]}
    store.add_piece(piece, NAMES)
    with store.lock():
        assert store.mark({"Orders": {"STATUS"}}) == {"orders": ["status"]}
    for name in os.listdir(store.folder):
        assert SECRET not in Path(store.path(name)).read_text(encoding="utf-8")
    for table in (store.facts()["tables"]["main.orders"], store.pieces()[0]["table"]):
        assert table["measured"]["columns"]["status"]["personal"] == F.MARKED
        assert table["measured"]["columns"]["day"]["min"] == "2024-01-01"
    # The mark outlives store.json: the facts say it too.
    Path(store.path("store.json")).write_text("", encoding="utf-8")
    with store.lock():
        assert store.mark({}) == {"main.orders": ["status"]}


@pytest.mark.parametrize("marks,relation,want", [
    ({"people": ["x"]}, "main.people", {"x"}),
    ({"main.a.b": ["x"]}, "main.a.b", {"x"}),
    ({"a.b": ["x"]}, "main.a.b", {"x"}),
    ({"b": ["x"], "main.a.b": ["y"]}, "Main.A.b", {"x", "y"}),
    ({"main.other": ["x"]}, "main.people", set()),
])
def test_a_mark_is_found_however_the_table_is_spelled(marks, relation, want):
    assert F.marked_columns(marks, relation) == want


def test_an_unreadable_choice_means_no_values(tmp_path):
    store = filled(project(tmp_path))
    assert not store.meta_lost()
    for text in ("", "not json", '{"version": 2, "values": true}', None):
        if text is None:
            os.unlink(store.path("store.json"))
        else:
            Path(store.path("store.json")).write_text(text, encoding="utf-8")
        assert store.meta_lost()
    keep, said = F.choose_values(store.meta(), None, store.meta_lost())
    assert keep is False and "can't be read" in said and "--values" in said
    assert F.choose_values({}, True, True) == (True, None)
    store.remove("facts.json")
    assert not store.meta_lost()         # nothing here: a first build


def test_values_go_before_anything_else_can_fail(tmp_path):
    root = project(tmp_path)
    store = filled(root)
    (root / "shop.sqlite").unlink()
    target = F.resolve(str(root), "shop", conns(root), must_exist=False)
    assert F.turn_values_off(target) is True and F.turn_values_off(target) is False
    assert store.meta()["values"] is False
    assert SECRET not in Path(store.path("facts.json")).read_text(encoding="utf-8")


def test_what_is_missing_is_counted_in_one_place(tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    store = filled(root)
    assert store.facts()["missing"] == {"tables": {}, "other": 0}

    def said() -> str:
        monkeypatch.chdir(root)
        cli.main(["facts", "status", "--connection", "shop"])
        return capsys.readouterr().out
    out = said()
    assert "missing" not in out and "build     finished\n" in out
    some = doc()
    some["tables"]["main.old"] = {
        "type": "table", "declared": {"columns": {}, "keys": []},
        "not_measured": {"reason": "not asked for"}}
    store.write_facts(some, NAMES)
    out = said()                         # everything asked for was measured
    assert "missing   1 table (not asked for)" in out
    assert "build     finished\n" in out
    some["tables"]["main.old"]["not_measured"] = {"reason": "query limit"}
    some["tables"]["main.orders"]["measured"]["columns"]["status"] = {
        "not_measured": {"reason": "timed out"}}
    some["links"] = [{"from": {"table": "main.orders", "columns": ["id"]},
                      "to": {"table": "main.old", "columns": ["id"]},
                      "not_measured": {"reason": "query failed"}}]
    some["not_checked"] = [{"what": "links", "table": "main.orders", "count": 3,
                            "reason": "too many"}]
    store.write_facts(some, NAMES)
    assert "not all looked for" not in said()
    assert store.facts()["missing"] == {"tables": {"query limit": 1}, "other": 5}
    out = said()
    assert ("missing   1 table (the limit on queries was reached), "
            "2 smaller things (listed in the file)") in out
    assert "left out  3 pairs of columns or tables by choice" in out
    assert "build     finished, with 3 things not measured" in out
    some["not_checked"] = [{"what": "links", "table": "main.orders", "count": 1200,
                            "reason": "query limit"}]
    store.write_facts(some, NAMES)
    out = said()
    assert ("  links     not all looked for: the limit on queries was reached "
            "with 1,200 pairs of columns still to compare") in out
    assert ("1,200 pairs of columns not compared (the limit on queries was "
            "reached), 2 ") in out
    # Which limit it was, or both.
    some["not_checked"][0]["reason"] = "row limit"
    store.write_facts(some, NAMES)
    assert "looked for: the limit on rows read was reached with" in said()
    some["not_checked"].append({"what": "links", "table": "main.orders",
                                "reason": "query limit"})
    store.write_facts(some, NAMES)
    assert ("the limit on queries was reached and the limit on rows read was "
            "reached with 1,201 pairs") in said()


def test_what_is_kept_for_the_run_after_a_limit_is_no_stopped_build(tmp_path):
    store = filled(project(tmp_path))
    said = lambda: "\n".join(F.status_lines("shop", store))     # noqa: E731
    cut = doc() | {"links_digest": "a" * 32, "not_checked": [
        {"what": "links", "table": "main.orders", "count": 3, "reason": "row limit"}]}
    store.write_facts(cut, NAMES)
    piece = {"piece": "links", "kind": "to a key", "digest": "a" * 32,
             "name": "main.orders", "go_on": True, "links": [],
             "tried": [["id", "main.orders", "status"]],
             "not_checked": cut["not_checked"], "read": {"queries": 0, "rows": 0}}
    store.write_pieces([piece])
    assert store.pieces() == [piece]
    assert f"finished, with 3 things not measured ({F.GO_ON})" in said()
    store.write_pieces([piece, {**piece, "digest": "b" * 32}])
    assert "not finished" in said()
    cut["not_checked"], cut["near_copies"] = [], [
        {"kind": kind, "tables": ["main.orders", "main.orders"], "score": 1,
         "contained": 1, "columns": ["id"]}
        for kind in (F.NEAR_COPY, F.CUT_DOWN, F.CUT_DOWN)]
    store.write_facts(cut, NAMES)
    assert ("1 near-copy pair, 2 pairs where most of the smaller table's columns "
            "are in the larger one") in said()
    assert F.GO_ON not in said()


def test_what_is_left_out_by_choice_isnt_missing(tmp_path):
    store = filled(project(tmp_path))
    said = lambda: "\n".join(F.status_lines("shop", store))     # noqa: E731
    some = doc() | {"not_checked": [
        {"what": "near-copies", "count": 178_200, "reason": "too many"}]}
    store.write_facts(some, NAMES)
    assert "left out  178,200 pairs of columns or tables by choice" in said()
    assert "Running again won't change that" in said()
    assert "missing " not in said() and "build     finished\n" in said()
    some["not_checked"].append({"what": "columns", "table": "main.orders",
                                "columns": ["id"], "reason": "timed out"})
    store.write_facts(some, NAMES)
    assert "missing   1 smaller thing (listed in the file)" in said()
    assert "finished, with 1 thing not measured" in said()
    assert "left out  178,200 pairs" in said()


def test_a_mark_covers_columns_computed_from_others(tmp_path):
    store = filled(project(tmp_path))
    both = doc()
    entry = both["tables"]["main.orders"]
    entry["declared"]["columns"]["norm"] = {
        "type": "string", "native": "TEXT", "nullable": True, "generated": True}
    entry["measured"]["columns"]["norm"] = {
        "nulls": 0, "distinct": 1, "max_length": 17, "digits": False,
        "values": [SECRET]}
    store.write_facts(both, NAMES | {"norm"})
    store.mark({"elsewhere": {"status"}, "orders": {"not_there"}})
    assert store.facts()["tables"]["main.orders"]["measured"]["columns"]["norm"][
        "values"] == [SECRET]
    store.mark({"orders": {"status"}})
    columns = store.facts()["tables"]["main.orders"]["measured"]["columns"]
    assert columns["norm"]["personal"] == F.COMPUTED
    assert columns["day"]["max"] == "2024-01-30"          # not computed, not marked
    assert SECRET not in Path(store.path(F.FACTS)).read_text(encoding="utf-8")


def test_no_message_names_a_flag_there_isnt(tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    monkeypatch.chdir(root)

    def said(*args) -> str:
        try:
            cli.main(list(args))
        except SystemExit:
            pass
        return "".join(capsys.readouterr())
    flags = set(re.findall(r"--[a-z][a-z-]+", said("init", "--help")))
    out = said("facts", "status") + said("facts", "status", "--connection", "shop")
    assert "nothing measured yet" in out
    store = filled(root)
    store.set_meta(values=False)
    store.drop_values()
    out += said("facts", "status") + said("facts", "--help")
    out += said("--help") + said("facts", "forget", "--connection", "shop")
    for meta, lost in (({}, True), ({"values": False}, False)):
        out += F.choose_values(meta, None, lost)[1]
    out += "\n".join(F.status_lines("shop", store))
    for flag in ("--measure", "--values", "--no-values", "--fresh"):
        assert flag not in out or flag in flags, flag


def test_the_choice_is_remembered():
    assert F.choose_values({}, None) == (True, None)
    assert F.choose_values({"values": False}, None)[0] is False
    assert "--values" in F.choose_values({"values": False}, None)[1]
    assert F.choose_values({"values": False}, True) == (True, None)
    assert F.choose_values({"values": True}, False) == (False, None)


def test_a_torn_last_line_and_a_strange_file_are_dropped(tmp_path):
    store = filled(project(tmp_path))
    store.add_piece({"piece": "table", "name": "main.orders"}, NAMES)
    with open(store.path("progress.jsonl"), "a", encoding="utf-8") as handle:
        handle.write('{"piece": "table", "name": "main.ol')
    assert [p["name"] for p in store.pieces()] == ["main.orders"]
    store.remove("progress.jsonl")
    for text in ("not json", "[]", '{"version": 2}', '{"version": 1, "x": 1}'):
        Path(store.path("facts.json")).write_text(text, encoding="utf-8")
        assert store.facts() == {}
        said = "\n".join(F.status_lines("shop", store))
        assert "not readable by this version" in said and "finished" not in said
        assert "values    unknown" in said and store.path("facts.json") in said
    with store.lock():
        store.mark({})                  # it could hold a marked value
    assert "facts.json" not in os.listdir(store.folder)
    assert "nothing measured yet" in F.status_lines("shop", store)[0]


def test_the_file_is_written_piece_by_piece_and_whole_or_not_at_all(
        tmp_path, monkeypatch):
    store = filled(project(tmp_path))
    path = Path(store.path(F.FACTS))
    assert path.read_text() == json.dumps(
        {**doc(), "missing": F.missing(doc())}, indent=1) + "\n"
    before = path.read_bytes()
    bad = doc()
    bad["tables"]["main.orders"]["measured"]["columns"]["day"]["max"] = float("nan")
    monkeypatch.setattr(F, "check", lambda *a: None)
    with pytest.raises(ValueError):
        store.write_facts(bad, NAMES)
    assert path.read_bytes() == before
    assert not [n for n in os.listdir(path.parent) if n.endswith(".tmp")]


def test_one_build_at_a_time(tmp_path):
    root = project(tmp_path)
    store = filled(root)
    with store.lock():
        assert store.locked()
        with pytest.raises(F.FactsError, match="another truequery"):
            with F.Store(os.path.basename(store.folder)).lock():
                pass
        with pytest.raises(F.FactsError, match="another truequery"):
            F.forget(store)
    assert not store.locked()


# -- the commands --------------------------------------------------------------------

def test_status_and_forget(tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    other = filled(project(tmp_path, "elsewhere"))
    monkeypatch.chdir(root)
    assert cli.main(["facts", "status"]) == 0
    out = capsys.readouterr()
    assert "connection shop: nothing measured yet" in out.out
    assert "measuring isn't supported on Postgres yet" in out.out
    assert "FACTS_MY isn't set" in out.err
    assert "1 other database measured on this machine" in out.out

    store = filled(root)
    stranger = Path(store.folder) / "notes.txt"
    stranger.write_text("mine", encoding="utf-8")
    assert cli.main(["facts", "status", "--connection", "shop"]) == 0
    out = capsys.readouterr().out
    for words in ("connection shop, sqlite database main", "1 table measured",
                  AT, "stored: the list of values of 1 column", " KB", store.path("facts.json")):
        assert words in out
    assert SECRET not in out

    assert cli.main(["facts", "forget"]) == 2
    assert cli.main(["facts", "forget", "--all", "--connection", "shop"]) == 2
    capsys.readouterr()
    assert cli.main(["facts", "forget", "--connection", "shop"]) == 0
    out = capsys.readouterr().out
    assert "removed connection shop, database main: 2 files" in out
    assert "1 file TrueQuery didn't write stayed" in out
    assert os.listdir(store.folder) == ["notes.txt"] and other.facts()

    assert cli.main(["facts", "forget", "--all"]) == 0
    assert not os.path.exists(other.folder)
    assert cli.main(["facts", "forget", "--connection", "shop"]) == 0
    assert cli.main(["facts", "status", "--connection", "nope"]) == 2


def test_status_and_forget_never_connect(tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    filled(root)
    from truequery import adapters

    def no(*a, **k):
        raise AssertionError("connected")
    monkeypatch.setattr(adapters, "connect", no)
    monkeypatch.setattr(sqlite3, "connect", no)
    monkeypatch.setenv("FACTS_MY", "mysql://ro:x@127.0.0.1:1/shop")
    monkeypatch.chdir(root)
    assert cli.main(["facts", "status"]) == 0
    assert "connection my: nothing measured yet" in capsys.readouterr().out
    assert cli.main(["facts", "forget", "--connection", "my"]) == 0
    # A database file that is gone still has facts to remove.
    (root / "shop.sqlite").unlink()
    assert cli.main(["facts", "forget", "--connection", "shop"]) == 0
    assert "removed connection shop" in capsys.readouterr().out


def test_a_second_schema_belongs_to_its_connection(tmp_path, monkeypatch, capsys):
    root = project(tmp_path)
    monkeypatch.setenv("FACTS_MY", "mysql://ro:x@db.example/shop")
    crm = F.resolve(str(root), "my", conns(root), "crm")
    store = F.Store(crm.id)
    store.set_meta(kind="mysql", database="crm", connection_id=crm.connection_id)
    store.write_facts(doc(), NAMES)
    monkeypatch.chdir(root)
    cli.main(["facts", "status", "--connection", "my"])
    assert "mysql database crm" in capsys.readouterr().out
    cli.main(["facts", "forget", "--connection", "my"])
    assert "database crm" in capsys.readouterr().out
    assert not os.path.exists(store.folder)


# -- `facts_values: false` in the person's own config ----------------------------------

def config(text) -> Path:
    path = Path(settings.user_config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return path


@pytest.mark.parametrize("text, off", [
    (None, ""), ("", ""), ("# nothing yet\n", ""), ("rules: {}\n", ""),
    ("facts_values: true\n", ""), ("facts_values: yes\n", ""),
    ("facts_values: false\n", "facts_values: false in "),
    ("version: 1\nfacts_values: off\n", "facts_values: false in "),
    ("facts_values: 'false'\n", "must be true or false, so it counts as false"),
    ("facts_values:\n", "must be true or false"), ("facts_values: 1\n", "must be true"),
    ("facts_values: [true]\n", "must be true or false"),
    ("rules: [\n", "can't be read, so it counts as"), ("- facts_values\n", "can't be read"),
    ("just text\n", "can't be read"), (b"\xff\xfe\x00", "can't be read"),
    ("made: 2026-02-31\n", "can't be read"), ("[" * 5000, "can't be read")])
def test_only_the_persons_config_turns_values_off(text, off):
    if text is not None:
        config(text)
    said = settings.facts_values_off()
    assert (off in said) if off else said == ""
    assert not said or settings.user_config_label() in said


def test_a_config_that_is_there_but_cant_be_opened_counts_as_off(tmp_path):
    path = Path(settings.user_config_path())
    path.mkdir(parents=True)                                    # a folder
    assert "can't be read" in settings.facts_values_off()
    path.rmdir()
    assert settings.facts_values_off() == ""
    try:
        path.symlink_to(tmp_path / "away/config.yaml")          # leads nowhere
    except OSError:
        pytest.skip("no symbolic links here")
    assert "can't be read" in settings.facts_values_off()
    path.unlink()
    path.parent.rmdir()
    path.parent.symlink_to(tmp_path / "away")
    assert "can't be read" in settings.facts_values_off()
    path.parent.unlink()
    path.parent.write_text("a file", encoding="utf-8")          # so there's no config
    assert settings.facts_values_off() == ""


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="needs a file its owner can't read")
def test_a_config_without_permission_counts_as_off():
    path = config("rules: {}\n")
    path.chmod(0)
    try:
        assert "can't be read" in settings.facts_values_off()
        path.chmod(0o600)
        path.parent.chmod(0)
        assert "can't be read" in settings.facts_values_off()
    finally:
        path.parent.chmod(0o700)


@pytest.mark.parametrize("line", ["facts_values: false", "facts_values: true"])
def test_a_project_cant_turn_values_on_or_off(tmp_path, line):
    root = project(tmp_path)
    text = (root / "DATA.md").read_text(encoding="utf-8")
    for new, where in (
            (text.replace("connections:", f"{line}\nconnections:"), "facts_values"),
            (text.replace("path: shop.sqlite", f"path: shop.sqlite, {line}"),
             "connections.shop.facts_values")):
        (root / "DATA.md").write_text(new, encoding="utf-8")
        with pytest.raises(P.ConfigError) as caught:
            P.load_config(str(root))
        assert f"{where} can't be set in DATA.md" in str(caught.value)
        assert settings.user_config_label() in str(caught.value)


def holds_values(docs) -> bool:
    return any(F.VALUE_FIELDS.keys() & c.keys() for d in docs for c in F._columns(d))


def test_the_store_answers_as_if_there_were_no_values(tmp_path):
    store = filled(project(tmp_path))
    piece = {"piece": "table", "values": True, "name": "main.orders",
             "table": doc()["tables"]["main.orders"]}
    store.add_piece(copy.deepcopy(piece), NAMES)
    assert holds_values([store.facts()]) and holds_values(store.pieces())
    files = [Path(store.path(n)) for n in (F.FACTS, F.PROGRESS)]
    before = [p.read_bytes() for p in files]
    config("facts_values: false\n")
    assert store.facts()["values"] is False and store.pieces()[0]["values"] is False
    assert not holds_values([store.facts(), *store.pieces()])
    assert store.facts()["tables"]["main.orders"]["measured"]["rows"] == 30
    assert [p.read_bytes() for p in files] == before          # reading changes nothing
    config("facts_values: true\n")
    assert holds_values([store.facts()]) and holds_values(store.pieces())

    # Nothing is written with values either, whoever asks.
    config("rules: [\n")
    store.write_facts(doc(), NAMES)
    store.remove(F.PROGRESS)
    store.add_piece(copy.deepcopy(piece), NAMES)
    assert SECRET not in files[1].read_text(encoding="utf-8")
    store.write_pieces([copy.deepcopy(piece)])
    for path in files:
        assert SECRET not in path.read_text(encoding="utf-8")


def test_values_turned_off_for_all_go_but_arent_a_choice_for_the_database(tmp_path):
    root = project(tmp_path)
    store = filled(root)
    target = F.resolve(str(root), "shop", conns(root))
    config("facts_values: false\n")
    assert F.remove_values(target) == F.REMOVED and F.remove_values(target) == ""
    assert SECRET not in Path(store.path(F.FACTS)).read_text(encoding="utf-8")
    assert store.meta()["values"] is True
    with pytest.raises(F.FactsError, match="--values can't be used: facts_values: false "
                                           "in .*config.yaml. Nothing was changed"):
        F.refuse_values()
    F.forget(store)
    assert F.remove_values(target) == "" and not os.path.exists(store.folder)


def test_status_says_what_is_stored_and_how_to_keep_none(tmp_path):
    store = filled(project(tmp_path))
    more = doc()
    more["tables"]["main.orders"]["measured"]["columns"].update(
        {name: {"nulls": 0, "distinct": 30, "personal": why} for name, why in (
            ("a", F.MARKED), ("b", "by its name"), ("c", F.COMPUTED),
            ("d", F.LONG_TEXT))})
    store.write_facts(more, None)

    def said() -> str:
        text = "\n".join(F.status_lines("shop", store))
        assert SECRET not in text and "paid" not in text
        return text
    where = settings.user_config_label()
    assert ("  values    stored: the list of values of 1 column (at most 50 different), "
            "and the first and last date of 1 column; no value of 4 "
            "other columns: 2 may be personal, 1 marked pii in a contract, 1 long text\n"
            "            to keep none: --no-values for this database, or facts_values: "
            f"false in {where} for all\n") in said()
    config("facts_values: false\n")
    assert (f"  values    not shown (facts_values: false in {where}). Still in the file: "
            "the list of values of 1 column") in said()
    assert "The next --measure removes them first" in said()
    with store.lock():
        store.drop_values()
    assert f"none stored (facts_values: false in {where})" in said()
    store.remove(F.FACTS)
    assert f"No values will be stored (facts_values: false in {where})" in said()


def ranged(numbers=True) -> dict:
    """The facts as a version before this one kept them."""
    old = doc()
    if numbers:
        old["tables"]["main.orders"]["measured"]["columns"]["id"].update(
            min=70012345, max=79954321)
    return old


def test_only_dates_keep_a_smallest_and_largest():
    kept = {t for t in ("date", "timestamp", "integer", "number", "boolean", "string",
                        "DATE", "", None) if F.keeps_range(t)}
    assert kept == {"date", "timestamp"}
    old = ranged()
    del old["tables"]["main.orders"]["declared"]["columns"]["day"]
    assert F.strip_ranges(old) == 2          # nor one whose type isn't known
    assert F.strip_ranges(old) == 0


@pytest.mark.parametrize("text", ["", "facts_values: false\n"])
def test_the_ranges_of_numbers_in_an_older_file(tmp_path, text):
    """Not shown, then gone at the next `--measure`, before it connects."""
    root = project(tmp_path)
    store, plain = filled(root), json.JSONEncoder(indent=1)
    files = [Path(store.path(n)) for n in (F.FACTS, F.PROGRESS, "facts.json.12.tmp")]
    table = ranged()["tables"]["main.orders"]
    files[0].write_text(plain.encode(ranged()), encoding="utf-8")
    files[1].write_text(json.dumps({"piece": "table", "values": True, "table": table,
                                    "name": "main.orders"}) + "\n", encoding="utf-8")
    files[2].write_text(plain.encode(table), encoding="utf-8")

    def extremes(text) -> bool:
        return "70012345" in text or "79954321" in text
    assert all(extremes(f.read_text(encoding="utf-8")) for f in files)
    config(text)
    assert not extremes(repr([store.facts(), store.pieces()]))
    assert store.facts()["tables"]["main.orders"]["measured"]["columns"]["id"] == {
        "nulls": 0, "distinct": 30, "whole": True}
    status = "\n".join(F.status_lines("shop", store))
    assert "The next --measure removes them first" in status and not extremes(status)
    if not text:
        assert ("            not shown: the smallest and largest of 1 number column, "
                "stored by an earlier version. The next") in status
        assert "and the first and last date of 1 column\n" in status
    target = F.resolve(str(root), "shop", conns(root))
    assert F.remove_values(target) == (F.REMOVED if text else F.REMOVED_RANGES)
    assert F.remove_values(target) == ""
    assert not files[2].exists()
    assert not any(extremes(f.read_text(encoding="utf-8")) for f in files[:2])
    assert ("2024-01-30" in files[0].read_text(encoding="utf-8")) is (not text)
    assert store.meta()["values"] is True
    assert "earlier version" not in "\n".join(F.status_lines("shop", store))


def test_an_older_file_with_only_ranges_and_the_switch_off(tmp_path):
    store = filled(project(tmp_path))
    old = ranged()
    columns = old["tables"]["main.orders"]["measured"]["columns"]
    del columns["day"], columns["status"]
    Path(store.path(F.FACTS)).write_text(json.dumps(old), encoding="utf-8")
    said = "\n".join(F.status_lines("shop", store))
    assert "values    none stored\n            not shown: the smallest" in said
    config("facts_values: false\n")
    said = "\n".join(F.status_lines("shop", store))
    assert "Still in the file: the smallest and largest of 1 number column, " in said


def test_a_damaged_file_goes_at_the_next_measure(tmp_path):
    root = project(tmp_path)
    store = filled(root)
    Path(store.path(F.FACTS)).write_text('{"max": 79954321', encoding="utf-8")
    F.remove_values(F.resolve(str(root), "shop", conns(root)))
    assert not os.path.exists(store.path(F.FACTS))
