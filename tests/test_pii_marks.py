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
    "[{column: shade, masking: hash}]", "[{shade: hash}]"])
def test_every_way_to_name_a_column(shop, capsys, pii):
    out = shop(HEAD + f"pii: {pii}\n", capsys)
    assert "<pii>" in out and "Zsecret" not in out and "Oslo" in out
    assert P.load_contracts_reporting(str(shop.root))[1] == []   # still a valid contract


@pytest.mark.parametrize("pii", ["[]", "", "false", "{}"])
def test_nothing_marked_stays_nothing(shop, capsys, pii):
    assert "Zsecret" in shop(HEAD + f"pii: {pii}\n", capsys)


@pytest.mark.parametrize("extra", [
    "pii: [shade]\ntypo: 1\n",                                   # an unknown key
    "PII: [shade]\n",
    "version: 2\ncolumns:\n  shade: {type: string, pii: 'yes'}\n",
    "version: 2\ncolums:\n  shade: {type: string, pii: true}\n",
    "version: 2\ncolumns:\n- {name: shade, pii: true}\n",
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
])
def test_marks_no_one_can_read_hide_everything(shop, capsys, text):
    out = shop(text, capsys)
    assert "Zsecret" not in out and "Oslo" not in out
    assert "the pii marks of contracts/people.yaml can't be read" in out
    assert "Zsecret" not in shop(text, capsys, "--json", "--rows")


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
