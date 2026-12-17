"""A column a contract marks `pii` stays hidden however the mark is written,
and when the contract has a mistake somewhere else."""
import json
import os
import sqlite3

import pytest
import yaml

from truequery import cli
from truequery import project as P
from truequery import resultcheck as RC
from truequery.contract_v2 import pii_marks

HIDDEN = "every value is hidden: the pii marks of contracts/people.yaml can't"
HEAD = "table: people\ngrain: one row per id\nkeys: [id]\n"
V2P = "version: 2\ndataset: people\nkind: table\ngrain: one row per id\nkeys: [id]\n"


@pytest.fixture
def shop(tmp_path, monkeypatch):
    (tmp_path / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: s.db}\n```\n")
    db = sqlite3.connect(tmp_path / "s.db")
    db.executescript(
        "create table people(id integer primary key, shade text, town text);"
        "insert into people values (1,'Zsecret','Oslo'),(2,'Zother','Bergen');"
        "create table towns(town text, shade text); insert into towns values ('Oslo','Zpublic');"
        "create table three(u integer, v text, w text); insert into three values (1,'a','b');"
        "create table other(id integer, shade text); insert into other values (1,'Yopen');")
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
    "version: 2\ncolums:\n  shade: {type: string, pii: true}\n",
    "pii_columns: [shade]\n",
])
def test_a_mistake_elsewhere_doesnt_show_the_column(shop, capsys, extra):
    out = shop(HEAD + extra, capsys)
    assert "Zsecret" not in out and "Oslo" not in out     # no guess at what is marked
    assert HIDDEN in out and "contracts/people.yaml is not valid" in out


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
    assert HIDDEN in out and "Ask the user to fix it" in out
    out = shop(text, capsys, "--json", "--rows")
    assert "Zsecret" not in out and HIDDEN in json.loads(out)["warnings"][-1]


@pytest.mark.parametrize("extra", [
    "", "pii: []\n", "pii: false\n", "pii: null\n", "quirks: [pii is gone]\n", "keys: [pii_id]\n",
    "version: 2\ncolumns:\n  shade: {type: string, pii: false, description: no pii here}\n",
    "version: 2\nmeaning: was pii once\n",
    "version: 2\ncolumns:\n  shade: {type: string, pii: false, meaning: replaces the pii one}\n"])
def test_a_broken_contract_without_marks_hides_nothing(shop, capsys, extra):
    out = shop(HEAD.replace("keys: [id]\n", "") + "typo: 1\n" + extra, capsys)
    assert "Zsecret" in out and "contracts/people.yaml is not valid" in out


def test_a_mistake_in_a_contract_with_marks_hides_every_table(shop, capsys):
    """Which table it is about can be the mistake."""
    (shop.root / "q.sql").write_text("select town, shade from towns\n")
    assert "Zpublic" not in shop(HEAD + "pii: shade\ntypo: 1\n", capsys)
    assert "Zpublic" in shop(HEAD + "pii: shade\n", capsys)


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
    assert contracts.left_out == [] and contracts.unreadable == [
        "contracts/people.yaml (a link out of the project)"] and problems


def test_a_column_called_pii_is_no_mark():
    assert pii_marks({"columns": {"pii": {"type": "string"}, "a": {"pii": False}}}) == (frozenset(), False)
    assert pii_marks({"columns": {"pii": {"type": "string", "pii": True}}}) == (frozenset({"pii"}), False)


def test_every_name_is_marked_when_marks_cant_be_read():
    assert "anything" in RC.EVERY_NAME
    assert json.dumps(sorted(RC.contract_pii({}, None))) == "[]"


V2 = "version: 2\nkind: table\ngrain: one row per id\nkeys: [id]\ncolumns:\n  id: {type: integer}\n  shade: {type: string, pii: true}\n"


@pytest.mark.parametrize("contract", [
    "table: main.people\ngrain: one row per id\nkeys: [id]\npii: [shade]\n",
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
    "with people as (select * from main.people) select * from people",
    "with people as (select id, shade as z from main.people) select z from people",
    "with p as (select 1 as a), people as (select * from main.people) select q.* from p join people q on true",
    "select * from three union all select * from people",
    "with a as (select * from three union all select id, town, shade from people) select w from a",
    "with a as (select * from three union all select * from people) select * from a",
    "select *, upper(shade) from people",
    "select three.*, (select shade from people where id = u) from three",
    "select t.*, upper(p.shade), t.* from three t join people p on p.id = t.u",
    "select a.*, b.* from people a join people b on a.id = b.id",
    "with a as (select a.*, b.* from people a join people b on a.id = b.id) select * from a",
    "select max(z) from (select shade || 'x' as z from people)",
    "select case when id = 1 then shade end from people",
    "with recursive a(z, y, n) as (select 'q', shade, 1 from people union all select y, y, n + 1 from a where n < 3) select z from a",
    "select value from people, json_each(json_array(shade))",
    "select min(shade) over (order by id) from people",
    "select (select max(p.shade) from people p where p.id <= o.id) from people o",
    "select x.* from (select a.town, b.shade as town from people a join people b on a.id = b.id) x join three on true",
    "select x.* from (select id, upper(shade) from people) x join three on true",
    "with t as (select id, count(*) as n from people group by id) select * from people join t using (id)",
    "with c as (select shade as z, id from people) select * from other join c using (id)",
    "with c as (select shade as z, id from people), o as (select id, 1 as n from other) select * from o join c using (id)",
    "with c as (select shade as z, id from people) select * from three natural join other join c on true",
    "select c.* from three join (select shade as z, id from people) c on true natural join other",
    "with b as (select x as y from a), a as (select shade as x from people) select y from b",
    "select three.*, printf('%s', p.shade), other.* from three join people p on true join other on true",
    "select three.*, cast(p.shade as text), other.* from three join people p on true join other on true",
    "select * from (select * from (select a.*, b.* from people a join people b on true) join people on true) join three on true",
    "select shade from people intersect select shade from people",
])
def test_a_column_under_another_name(shop, capsys, sql):
    (shop.root / "q.sql").write_text(sql + "\n")
    out = shop(HEAD + "pii: [shade]\n", capsys)
    assert "<pii>" in out and "Zsecret" not in out and "Zother" not in out


@pytest.mark.parametrize("sql", [
    "with people as (select id, town from main.people) select * from people",
    "select town from people where shade = 'Zsecret'",
    "select count(*) as n, town from people group by town",
    "with a(i, t) as (select id, town from people) select * from a",
    "select *, upper(town) from (select id, town from people)",
])
def test_columns_that_hold_no_marked_one_are_shown(shop, capsys, sql):
    (shop.root / "q.sql").write_text(sql + "\n")
    out = shop(HEAD + "pii: [shade]\n", capsys)
    assert "<pii>" not in out and "Oslo" in out


@pytest.mark.parametrize("sql,names,hidden", [
    ("select p from people p", ["p"], {0}),
    ("select people from people", ["people"], {0}),
    ("select 1 as a, to_json(p) from people p", ["a", "to_json(p)"], {1}),
    ("select x.p.shade from (select p from people p) x", ["shade"], {0}),
    ("select columns('s.*') from people", ["shade"], {0}),
    ("from people", ["id", "shade", "town"], {1}),
    ("select lower(shade) as m, split_part(m, '@', 1) as who, town from people", ["m", "who", "town"], {0, 1}),
    ("select z: shade, y: z, town from people", ["z", "y", "town"], {0, 1}),
    ("select * from (select shade as m, m || 'x' as n, town from people)", ["m", "n", "town"], {0, 1}),
    ("select #2 from people", ["shade"], {0}),
    ("with o as (select id, 1 as n from other) select c.*, lower(c.shade), o.* exclude (id) from people c join o on true",
     ["id", "shade", "town", "lower(c.shade)", "n"], {0, 1, 2, 3, 4}),   # no telling where it is
    ("with f as (select town, count(distinct shade) from people group by 1) select f.town, count(*) as n from f group by 1",
     ["town", "n"], set()),
    ("with f as (select town, upper(shade) from people) select * from f", ["town", "upper(shade)"], {1}),
    ("select shade.lower() as m, town from people", ["m", "town"], {0}),
    ("select people.shade.upper() u from people", ["u"], {0}),
    ("select s.a from (select {'a': shade} as s from people)", ["a"], {0}),
    ("select v.k, v.val from people a cross join lateral (values ('x', a.shade)) v(k, val)", ["k", "val"], {0, 1}),
    ("select id, lower(shade) from people union all by name select 1 as id", ["id", "lower(shade)"], {0, 1}),
    ("select * exclude (id) from (select id, upper(shade) from people)", ["upper(shade)"], {0}),
    ("select * from (select shade as z, id from people) c semi join other using (id)", ["z", "id"], {0}),
    ("select * rename (shade as z) from people", ["id", "z"], {1}),
    ("select * exclude (id) from people", ["shade", "town"], {0}),
    ("select * replace (shade as town) from people", ["id", "shade", "town"], {1, 2}),
    ("select z from people, lateral (select shade) t(z)", ["z"], {0}),
    ("select u from people, unnest([shade]) t(u)", ["u"], {0}),
    ("(select id, shade as k from people)", ["id", "k"], {1}),
    ("select id, town as k from people union all by name select shade as k, id from people", ["id", "k"], {1}),
    ("with a as (select a.*, b.* from people a join people b using (id)) select * from a",
     ["id", "shade", "town", "shade_1", "town_1"], {1, 3}),
])
def test_shapes_only_some_databases_have(sql, names, hidden):
    contracts = P.Contracts(people={"table": "people", "pii": ["shade"]})
    assert RC.masked_columns(sql, "duckdb", names, contracts) == hidden


def test_a_query_that_cant_be_read_shows_nothing():
    contracts = P.Contracts(people={"table": "people", "pii": ["shade"]})
    assert RC.masked_columns("select from where (", "sqlite", ["a", "b"], contracts) == {0, 1}
    assert RC.masked_columns("select from where (", "sqlite", ["a", "b"], P.Contracts()) == set()


def test_hints_and_example_keys_hide_it_too(shop, capsys):
    (shop.root / "folk.sql").write_text("select id, shade as tone from people where shade = 'zsecret'\n")
    (shop.root / "contracts" / "f.yaml").write_text(
        "table: folk\ngrain: one row per id\nkeys: [id]\npii: [tone]\n")
    cli.main(["verify", "--query", "folk.sql", "--connection", "shop"])
    out = capsys.readouterr().out
    assert "value-not-in-column" in out and "Zsecret" not in out
    (shop.root / "folk.sql").write_text("select id, shade as tone from people\n")
    (shop.root / "u.sql").write_text("select shade as id, 'q' as tone from other union all select id, shade from people\n")
    (shop.root / "r.sql").write_text("select 'none' as tone, 5 as id\n")
    for side, marked in (("folk.sql", None), ("u.sql", "shade")):
        if marked:
            (shop.root / "contracts" / "f.yaml").write_text(HEAD + "pii: [shade]\n")
        cli.main(["verify", "--reconcile", side, "r.sql", "--keys", "tone", "--connection", "shop"])
        out = capsys.readouterr().out
        assert "examples not shown" in out and "Zsecret" not in out, side


@pytest.mark.parametrize("extra", [
    "allowed_values: {classification: [public, pii]}", "allowed_values: {pii: ['yes', 'no']}",
    "partition_key: pii", "quirks: [late rows, pii]"])
def test_the_word_elsewhere_is_no_mark(shop, capsys, extra):
    assert "Zsecret" in shop(HEAD + extra + "\n", capsys)
    assert cli.main(["contract", "validate"]) == 0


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
                     {"keys": ["pii"], "table": "pii", "quirks": {"no_pii": True}}, {"columns": {"a": {"non_pii": True}}},
                     {"columns": {"a": {"values": ["public", "pii"]}}},
                     {"columns": {"pii_flag": {"type": "boolean"}}}, {"allowed_values": {"kind": ["a", "b"]}}):
        assert pii_marks(contract) == (frozenset(), False), contract


@pytest.mark.parametrize("name", ["No", "on", "off", "yes", "null", "none", "false", "True"])
def test_a_column_whose_name_yaml_reads_as_a_word(tmp_path, name):
    """`[No]` is `[False]` to YAML; in quotes it is a word the top of the file
    takes for "none"."""
    (tmp_path / "contracts").mkdir()
    for mark in (f"pii: [{name}]", f"pii: ['{name}']", f"columns: {{{name}: {{type: string, pii: true}}}}",
                 f"columns: {{'{name}': {{type: string, pii: true}}}}",
                 f"columns: [{{name: {name}, type: string, pii: true}}]"):
        (tmp_path / "contracts" / "a.yaml").write_text(HEAD + mark + "\n")
        contracts, _ = P.load_contracts_reporting(tmp_path)
        assert contracts.unreadable or name.lower() in RC.contract_pii(contracts, ["people"]), mark


@pytest.mark.parametrize("name", ["shade ", " shade", '"shade"', "[shade]", "x", "y", "1", "on", "yes"])
def test_a_column_name_as_it_is_written(tmp_path, name):
    """Names from a spreadsheet can end in a space, and `y` in a list is a
    column, not a yes."""
    (tmp_path / "contracts").mkdir()
    for mark in ({"pii": ["town", name]}, {"columns": {name: {"type": "string", "pii": True}}},
                 {"columns": [{"name": name, "pii": True}]}):
        (tmp_path / "contracts" / "a.yaml").write_text(HEAD + yaml.safe_dump(mark))
        contracts, problems = P.load_contracts_reporting(tmp_path)
        assert not problems and not contracts.unreadable, (mark, problems)
        assert name in RC.contract_pii(contracts, ["people"]), mark


def test_a_query_that_cant_be_traced_says_so(shop, capsys):
    """Columns no contract marks are hidden here too: don't call them marked."""
    (shop.root / "q.sql").write_text(
        "select * from people union all select id, shade, town from people\n")
    out = shop(HEAD + "pii: [shade]\n", capsys)
    assert "Zsecret" not in out and "or one that can't be told apart from it" in out


def test_a_list_that_says_all_columns_is_a_mistake(shop, capsys):
    for word in ("all", "any", "'*'"):
        out = shop(HEAD + f"pii: [{word}]\n", capsys)
        assert "Zsecret" not in out and HIDDEN in out, word


@pytest.mark.parametrize("contract", [
    HEAD + "columns: {shade: !pii string}\n",
    V2P + "location: {connection: shop, relation: people}\ncolumns:\n  shade: {type: string, !pii: true}\n",
    V2P + "location: {connection: shop, relation: people}\ncolumns:\n  shade: {type: string, &pii: true}\n"])
def test_a_mark_written_as_a_yaml_tag(shop, capsys, contract):
    out = shop(contract, capsys)
    assert "Zsecret" not in out and HIDDEN in out
    assert cli.main(["contract", "validate"]) == 1


def test_a_column_named_like_a_contract_key_in_a_file_with_a_mistake():
    for name in ("notes", "description", "key", "values"):
        assert name in pii_marks({"colums": {name: {"type": "string", "pii": True}}})[0]


def test_nothing_the_names_hide_is_shown():
    """The trace only adds to what goes by name."""
    contracts = P.Contracts(people={"table": "people", "pii": ["shade"]})
    for sql, names in (("select p.town, t.shade from people p join other t on true", ["town", "shade"]),
                       ("select t.* from people p, other t", ["id", "shade"]),
                       ("with a(i) as (select town as shade from people) select i as shade from a", ["shade"])):
        assert names.index("shade") in RC.masked_columns(sql, "sqlite", names, contracts)


FOLK = ("version: 2\ndataset: folk\nkind: table\ngrain: one row per id\nkeys: [id]\n"
        "columns:\n  id: {type: integer}\n  shade: {type: string, pii: true}\n")


@pytest.mark.parametrize("where", [
    "location: {connection: shop, relaton: main.people}\n",
    "location: {connection: shop, relation: '[main].[people]'}\n",
    "location: {connection: shop, relation: 'main.people;'}\n",
    "loction: {connection: shop, relation: main.people}\n",
    "location: main.people\n",
    "location: {connection: shop, relation: [main.people]}\n", "relation: main.people\n"])
def test_a_mistake_in_the_line_that_names_the_table(shop, capsys, where):
    """`folk` is no table, and the contract can't say that it is `people`."""
    for name in ("people", "main.people"):
        (shop.root / "q.sql").write_text(f"select id, shade, town from {name}\n")
        for contract in (FOLK, FOLK.replace("dataset:", "table:")):
            out = shop(contract + where, capsys)
            assert "Zsecret" not in out and HIDDEN in out
            assert "contracts/people.yaml is not valid" in out
    (shop.root / "q.sql").write_text("select count(*) n from people where shade = 'zsecret'\n")
    assert "Zsecret" not in shop(FOLK + where, capsys)




@pytest.mark.parametrize("contract, key", [
    (V2P + "columns:\n  shade: {type: string, pii: true}\n  shade: {type: string}\n", "shade"),
    (V2P + "columns:\n  shade: {type: string, pii: true}\ncolumns:\n  id: {type: integer}\n", "columns"),
    (V2P + "columns:\n  shade: {type: string, pii: true, pii: false}\n", "pii"),
    (HEAD + "pii: [shade]\npii: []\n", "pii"),
])
def test_a_key_written_twice_is_a_mistake(shop, capsys, contract, key):
    """YAML keeps the last one, so a mark can disappear without a word."""
    out = shop(contract, capsys)
    assert "Zsecret" not in out and HIDDEN in out
    assert f"'{key}' is written twice in the same place (line " in out
    assert cli.main(["contract", "validate"]) == 1
    assert f"'{key}' is written twice" in capsys.readouterr().out


def test_a_shared_block_is_no_key_written_twice(shop, capsys):
    out = shop(V2P + "columns:\n  id: &c {type: integer}\n  shade: {<<: *c, type: string, pii: true}\n",
               capsys)
    assert "Zsecret" not in out and "Oslo" in out and "not valid" not in out


@pytest.mark.parametrize("contract", [
    "table: {name: people, pii: [shade]}\ngrain: one row per id\nkeys: [id]\n",
    "dataset: {people: {shade: {pii: true}}}\n", "keys: {shade: {pii: true}}\n",
    "contract:\n  table: people\n  pii: [shade]\n",
    HEAD + "---\npii: [shade]\n", HEAD + "1: x\nfoo: y\npii: [shade]\n",
    HEAD + "pii: [shade]\nx: !!bool 'q'\n",
    HEAD + "version: 2\ncolumns:\n  shade: 'string, pii'\n",
    HEAD + "version: 2\ncolumns:\n  shade: {type: string, pii:true}\n",      # no space: a key `pii:true`
    HEAD + "version: 2\ncolumns:\n  shade: {string, pii}\n",
    HEAD + "version: 2\ncolumns:\n  shade: {type: string, is_pii}\n",
    HEAD + "version: 2\ncolumns:\n  shade:\n    pii:\n    type: nosuch\n",
    V2P + "columns:\n  id: {type: integer}\n  shade:\n    type: string\n    pii:\n",
    HEAD + "columns: {shade: {type: string, pii:shade}}\n",
    HEAD + "typo: 1\ncolumns: {notes: pii}\n", HEAD + "typo: 1\ncolumns: {path: 'string, pii'}\n",
    HEAD + "typo: 1\ncolumns: {key: [string, pii]}\n", HEAD + "pii: [shade]\nx: !!int ''\n",
    HEAD + "version: 2\ncolumns:\n  shade: {type: string, tags: 'pii, gdpr'}\n",
    HEAD + "x: " + "[" * 3000 + "]" * 3000 + "\npii: [shade]\n",
])
def test_marks_in_odd_places(shop, capsys, contract):
    out = shop(contract, capsys)
    assert "Zsecret" not in out and HIDDEN in out
    assert cli.main(["contract", "validate"]) == 1


@pytest.mark.parametrize("columns", [
    "{shade: 'string, pii, not null'}", "{shade: {tags: 'pii, gdpr'}}", "|\n  shade: pii",
    "{shade: [string, pii]}", "[id, 'shade: pii']", "{shade: {pii: {level: high}}}",
    "{shade: {type: string, pii:true}}", "{shade: {string, pii}}", "[id, pii]",
    "[{shade: 'string, pii'}]", "{shade: {type: string, pii: null}}", "{shade: {pii: ~}}",
    "[{field: id, type: integer}, {field: shade, type: string, classification: pii}]",
    "[{field: shade, meta: {pii: true}}]", "[{column_name: shade, type: pii}]",
    "[{Name: shade, classification: pii}]", "[{id: integer, shade: pii}]"])
def test_version_1_columns_that_mention_pii_are_a_mistake(shop, capsys, columns):
    """They can be anything there, so what they mean isn't guessed; `contract
    validate` says what to write."""
    out = shop(HEAD + f"columns: {columns}\n", capsys)
    assert "Zsecret" not in out and HIDDEN in out
    assert cli.main(["contract", "validate"]) == 1
    said = capsys.readouterr().out
    assert "write `pii: true` or `pii: false`" in said and "'None'" not in said


@pytest.mark.parametrize("contract, hidden", [
    (HEAD + "columns: {shade: {type: string, pii: true, comment: pii of the guest}}\n", True),
    (HEAD + "columns: {shade: pii}\n", True), (HEAD + "columns: {shade: {tags: [pii]}}\n", True),
    (HEAD + "columns: [{name: shade, pii: true}]\n", True),
    (HEAD + "columns:\n- id: {type: integer}\n- shade: {type: string, pii: true}\n- town: string\n", True),
    (HEAD + "columns:\n- id: integer\n- shade: pii\n", True),
    (HEAD + "columns:\n- {id: {type: integer}, shade: {type: string, pii: true}}\n", True),
    (HEAD + "pii: null\ncolumns: {shade: string}\n", False),
    (HEAD + "pii: no\n", False), (HEAD + "pii: []\n", False),
    (HEAD + "columns: {shade: {type: string, label: piiri}}\n", False),
    (HEAD + "pii: [x, shade, y]\ncolumns: {shade: 'string, pii'}\n", True),
    (HEAD + "columns: [{name: Shade of hair, column: shade, type: string, pii: true}]\n", True),
    (HEAD + "columns:\n- id: integer\n- pii_flag: boolean\n", False),
    (HEAD + "columns: [id, pii_flag, shade]\n", False),
    (HEAD + "columns: {people.shade: {type: string, pii: true}}\n", True),
    (HEAD + "columns: {'`shade`': {pii: true}}\n", True), (HEAD + "columns: {'\"shade\"': {pii: true}}\n", True),
    (HEAD + "pii: [shade]\ncolumns: {shade: 'string, pii'}\n", True),
    (HEAD + "columns: {shade: {type: string, pii: false, comment: not pii}}\n", False),
    (HEAD + "columns: {shade: {type: string, description: the pii is gone}}\n", False),
    (HEAD + "columns: {pii_id: integer, shade: string}\n", False),
    (V2P + "columns:\n  id: {type: integer}\n  shade: {type: string, pii: false, meaning: replaces the pii one}\n", False),
    (V2P + "columns:\n  id: {type: integer}\n  shade: {type: string, pii: false, description: no pii}\n", False),
    (V2P + "columns:\n  id: &a {type: integer}\n  town: &b {nullable: true}\n"
           "  shade: {<<: *a, <<: *b, type: string, pii: true}\n", True),
])
def test_valid_contracts_are_as_before(shop, capsys, contract, hidden):
    out = shop(contract, capsys)
    assert ("Zsecret" not in out) == hidden and "Oslo" in out and "not valid" not in out
    assert cli.main(["contract", "validate"]) == 0


def test_every_way_to_hide_names_the_file(shop, capsys):
    why = "the pii marks of contracts/people.yaml can't be read, or can't be relied on"
    (shop.root / "q.sql").write_text("select count(*) n from people where shade = 'zsecret'\n")
    assert f"not shown ({why}" in shop(HEAD + "pii: shade\ntypo: 1\n", capsys)
    (shop.root / "l.sql").write_text("select shade as tone from people\n")
    (shop.root / "r.sql").write_text("select 'x' as tone\n")
    args = ["verify", "--reconcile", "l.sql", "r.sql", "--keys", "tone", "--connection", "shop"]
    cli.main(args)
    out = capsys.readouterr().out
    assert f"examples not shown: {why}" in out and "Zsecret" not in out
    cli.main([*args, "--json"])
    out = capsys.readouterr().out
    assert why in json.loads(out)["examples_hidden"] and "Zsecret" not in out


def test_the_extension_can_be_in_capitals(shop, capsys):
    out = shop(HEAD + "pii: [shade]\n", capsys, name="people.YAML")
    assert "Zsecret" not in out and "Oslo" in out


def test_the_data_check_goes_by_a_contract_that_lost_its_table(shop, capsys):
    """A key's values, printed and kept as evidence by `truequery verify`."""
    db = sqlite3.connect(shop.root / "s.db")
    db.executescript("create table logins(shade text); insert into logins values "
                     "('Zsecret'),('Zsecret');")
    db.close()
    (shop.root / "contracts" / "logins.yaml").write_text(
        "version: 2\ndataset: logins\nkind: table\ngrain: one row per shade\nkeys: [shade]\n"
        "location: {connection: shop, relation: main.logins}\ncolumns:\n  shade: {type: string}\n")
    (shop.root / "contracts" / "folk.yaml").write_text(FOLK + "location: {relaton: main.logins}\n")
    cli.main(["verify"])
    got = capsys.readouterr()
    evidence = (shop.root / ".truequery" / "evidence.jsonl").read_text()
    assert "logins" in got.out and "Zsecret" not in got.out + got.err + evidence


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="needs a folder that can't be read")
def test_a_contracts_folder_that_cant_be_read_hides_everything(shop, capsys):
    folder = shop.root / "contracts"
    shop(HEAD + "pii: shade\n", capsys)
    folder.chmod(0o000)
    try:
        cli.main(["verify", "--query", "q.sql", "--connection", "shop"])
        got = capsys.readouterr()
        assert cli.main(["contract", "validate"]) == 2
        assert cli.main(["contract", "validate", "contracts"]) == 2
    finally:
        folder.chmod(0o755)
    assert "Zsecret" not in got.out + got.err and "Oslo" not in got.out
    assert "the pii marks of contracts/ can't be read" in got.out


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_a_contracts_link_that_leads_nowhere_hides_everything(shop, capsys):
    (shop.root / "contracts").rmdir()
    (shop.root / "contracts").symlink_to(shop.root / "gone")
    cli.main(["verify", "--query", "q.sql", "--connection", "shop"])
    out = capsys.readouterr().out
    assert "Zsecret" not in out and "the pii marks of contracts/ can't be read" in out
    assert cli.main(["contract", "validate"]) == 2
