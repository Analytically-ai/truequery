"""A column a contract marks `pii` stays hidden however the mark is written,
and when the contract has a mistake somewhere else."""
import json
import os
import sqlite3

import pytest

from truequery import cli
from truequery import project as P
from truequery import resultcheck as RC
from truequery.contract_v2 import pii_marks

HEAD = "table: people\ngrain: one row per id\nkeys: [id]\n"


@pytest.fixture
def shop(tmp_path, monkeypatch):
    (tmp_path / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: s.db}\n```\n")
    db = sqlite3.connect(tmp_path / "s.db")
    db.executescript(
        "create table people(id integer primary key, shade text, town text);"
        "insert into people values (1,'Zsecret','Oslo'),(2,'Zother','Bergen');"
        "create table towns(town text, shade text); insert into towns values ('Oslo','Zpublic');")
    db.close()
    (tmp_path / "contracts").mkdir()
    (tmp_path / "q.sql").write_text("select id, shade, town from people\n")
    monkeypatch.chdir(tmp_path)

    def run(contract, capsys, *args, name="people.yaml"):
        (tmp_path / "contracts" / name).write_text(contract)
        cli.main(["verify", "--query", "q.sql", "--connection", "shop", *args])
        got = capsys.readouterr()
        return got.out + got.err
    run.root = tmp_path
    return run


@pytest.fixture(autouse=True)
def no_exit(monkeypatch):
    real = cli.main

    def main(argv):
        try:
            return real(argv)
        except SystemExit as exc:
            return exc.code
    monkeypatch.setattr(cli, "main", main)


@pytest.mark.parametrize("pii", [
    "shade", "[shade]", "Shade", "'shade, id'", "{shade: hash}", "{column: shade, masking: hash}",
    "[{column: shade, masking: hash}]", "[{shade: hash}]", "[{name: shade}]", "{name: shade}",
    "{columns: [shade]}", "[{columns: [shade, email]}]", "{masking: hash, columns: [shade]}",
    "{column: [shade]}", "[people.shade]", "main.people.shade", "shade email", "shade; email", "[[shade]]"])
def test_every_way_to_name_a_column(shop, capsys, pii):
    out = shop(HEAD + f"pii: {pii}\n", capsys)
    assert "<pii>" in out and "Zsecret" not in out and "Oslo" in out
    assert P.load_contracts_reporting(str(shop.root))[1] == []   # still a valid contract


@pytest.mark.parametrize("pii", ["[]", "", "false", "{}", "none", "'no'", "{shade: false}"])
def test_nothing_marked_stays_nothing(shop, capsys, pii):
    assert "Zsecret" in shop(HEAD + f"pii: {pii}\n", capsys)


@pytest.mark.parametrize("extra", [
    "pii: [shade]\ntypo: 1\n",                                   # an unknown key
    "PII: [shade]\n",
    "version: 2\ncolumns:\n  shade: {type: string, pii: 'yes'}\n",
    "version: 2\ncolums:\n  shade: {type: string, pii: true}\n",
    "version: 2\ncolumns:\n- {name: shade, pii: true}\n",
    "version: 2\ncolumns:\n  shade: {type: string, meta: {pii: true}}\n",
    "version: 2\ncolumns:\n  shade: {type: string, tags: [pii]}\n",
    "version: 2\ncolumns:\n  shade: {type: string, is_pii: true}\n",
    "version: 2\ncolumns:\n  shade: pii\n",
    "pii_columns: [shade]\n",
])
def test_a_mistake_elsewhere_doesnt_show_the_column(shop, capsys, extra):
    out = shop(HEAD + extra, capsys)
    assert "Zsecret" not in out and "<pii>" in out and "Oslo" in out
    assert "contracts/people.yaml is not valid" in out


@pytest.mark.parametrize("text", [
    HEAD + "pii: true\n",                                        # which column?
    HEAD + "version: 2\ncolumns:\n  shade:\n  pii: true\n",      # the wrong indent
    HEAD + "pii: [shade\n",                                      # not YAML
    "- pii: shade\n",
    HEAD + "pii: 'true'\n", HEAD + "pii: all\n", HEAD + "pii: '*'\n", HEAD + "pii: 3\n",
    HEAD + "version: 2\ncolums:\n  shade:\n  pii: true\n",
    HEAD + "version: 2\nlocation: {connection: shop, pii: true}\n",
    HEAD + "columns: {shade: null, pii: true}\n",               # version 1 takes any columns
])
def test_marks_no_one_can_read_hide_everything(shop, capsys, text):
    out = shop(text, capsys)
    assert "Zsecret" not in out and "Oslo" not in out
    assert "the pii marks of contracts/people.yaml can't be read. Ask the user" in out
    out = shop(text, capsys, "--json", "--rows")
    assert "Zsecret" not in out and "can't be read" in json.loads(out)["warnings"][-1]


def test_a_broken_contract_without_marks_hides_nothing(shop, capsys):
    assert "Zsecret" in shop(HEAD + "typo: 1\n", capsys)


def test_the_marks_of_an_invalid_contract_are_for_its_table(shop, capsys):
    (shop.root / "q.sql").write_text("select town, shade from towns\n")
    assert "Zpublic" in shop(HEAD + "pii: shade\ntypo: 1\n", capsys)


def test_the_second_contract_for_a_table_still_marks(shop, capsys):
    (shop.root / "contracts" / "a.yaml").write_text(HEAD)
    assert "Zsecret" not in shop(HEAD + "pii: shade\n", capsys)


def test_value_hints_stay_quiet_too(shop, capsys):
    (shop.root / "q.sql").write_text("select count(*) n from people where shade = 'zsecret'\n")
    for contract in (HEAD + "pii: shade\n", HEAD + "pii: shade\ntypo: 1\n", HEAD + "pii: [shade\n"):
        assert "Zsecret" not in shop(contract, capsys)
    assert "Zsecret" in shop(HEAD, capsys)


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_link_out_of_the_project_isnt_followed(shop, capsys, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "c.yaml"
    outside.write_text(HEAD + "typo: 1\npii: [shade]\n")
    (shop.root / "contracts" / "people.yaml").symlink_to(outside)
    contracts, problems = P.load_contracts_reporting(str(shop.root))
    assert contracts.left_out == [] and contracts.unreadable == ["contracts/people.yaml"] and problems


def test_a_column_called_pii_is_no_mark():
    assert pii_marks({"columns": {"pii": {"type": "string"}, "a": {"pii": False}}}) == (frozenset(), False)
    assert pii_marks({"columns": {"pii": {"type": "string", "pii": True}}}) == (frozenset({"pii"}), False)


def test_every_name_is_marked_when_marks_cant_be_read():
    assert "anything" in RC.EVERY_NAME
    assert json.dumps(sorted(RC.contract_pii({}, None))) == "[]"


V2 = "version: 2\nkind: table\ngrain: one row per id\nkeys: [id]\ncolumns:\n  id: {type: integer}\n  shade: {type: string, pii: true}\n"


@pytest.mark.parametrize("contract", [
    "table: main.people\ngrain: one row per id\nkeys: [id]\npii: [shade]\n",
    "table: main.people\ngrain: one row per id\nkeys: [id]\npii: [shade]\ntypo: 1\n",
    V2 + "dataset: main.people\n",
    V2 + "dataset: folk\nlocation: {connection: shop, relation: main.people}\n",
])
@pytest.mark.parametrize("name", ["people", "main.people"])
def test_the_contract_may_name_the_table_its_own_way(shop, capsys, contract, name):
    (shop.root / "q.sql").write_text(f"select id, shade, town from {name}\n")
    out = shop(contract, capsys)
    assert "Zsecret" not in out and "Oslo" in out


def test_a_table_name_with_a_dot_or_a_space(shop, capsys):
    db = sqlite3.connect(shop.root / "s.db")
    db.executescript('create table "a.b"(shade text); insert into "a.b" values (\'Zsecret\');'
                     'create table "my folk"(shade text); insert into "my folk" values (\'Zsecret\');')
    db.close()
    for table in ("a.b", "my folk"):
        (shop.root / "q.sql").write_text(f'select shade from "{table}"\n')
        assert "Zsecret" not in shop(
            V2 + f'dataset: folk\nlocation: {{connection: shop, relation: "main.{table}"}}\n', capsys)


@pytest.mark.parametrize("sql", [
    "with a(z) as (select shade from people) select z from a",
    "with a(z, n) as (select shade, 1 from people) select upper(z) q from a",
    "with recursive a(z, n) as (select shade, 1 from people union all select z, n + 1 from a where n < 2) select z from a",
    "select 1 as b, 'q' as c union all select id, shade from people",
    "select 'q' as c, 2 as b union all select * from (select shade, id from people)",
    "with a(z) as (select * from (select shade from people)) select z from a",
    "select z.c from (select 'q' as c union all select shade from people) z",
    "select * from people union all select * from people",
])
def test_a_column_under_another_name(shop, capsys, sql):
    (shop.root / "q.sql").write_text(sql + "\n")
    out = shop(HEAD + "pii: [shade]\n", capsys)
    assert "<pii>" in out and "Zsecret" not in out and "Zother" not in out


def test_a_union_of_whole_tables_shows_the_rest(shop, capsys):
    (shop.root / "q.sql").write_text("select * from people union all select * from people\n")
    assert "Oslo" in shop(HEAD + "pii: [shade]\n", capsys)


def test_a_file_that_builds_a_marked_dataset(shop, capsys):
    (shop.root / "folk.sql").write_text("select id, shade, town from people\n")
    (shop.root / "contracts" / "f.yaml").write_text(
        "table: folk\ngrain: one row per id\nkeys: [id]\npii: [shade]\n")
    cli.main(["verify", "--query", "folk.sql", "--connection", "shop"])
    out = capsys.readouterr().out
    assert "Zsecret" not in out and "Oslo" in out


def test_the_data_check_uses_the_other_files_marks(shop, capsys):
    db = sqlite3.connect(shop.root / "s.db")
    db.executescript("create table folk(email text); insert into folk values ('SECRETA'),('SECRETA');")
    db.close()
    good = ("version: 2\ndataset: folk\nkind: table\nlocation: {connection: shop, relation: main.folk}\n"
            "grain: one row per email\nkeys: [email]\ncolumns:\n  email: {type: string}\n")
    cdir, evidence = shop.root / "contracts", shop.root / ".truequery" / "evidence.jsonl"
    for second in (good.replace("{type: string}", "{type: string, pii: true}"), "pii: [email\n"):
        (cdir / "a.yaml").write_text(good)
        (cdir / "b.yaml").write_text(second)
        cli.main(["verify"])
        got = capsys.readouterr()
        assert "isn't unique" in got.out + got.err or "not unique" in got.out + got.err
        assert "SECRETA" not in got.out + got.err
        assert not evidence.exists() or "SECRETA" not in evidence.read_text()


def test_notes_that_mention_pii_mark_nothing():
    for contract in ({"quirks": ["no pii here", "the pii flag moved"]}, {"grain": "one row per pii holder"},
                     {"columns": {"a": {"type": "string", "description": "not pii"}}},
                     {"columns": {"pii_flag": {"type": "boolean"}}}, {"allowed_values": {"kind": ["a", "b"]}}):
        assert pii_marks(contract) == (frozenset(), False), contract
