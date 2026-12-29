"""`allow_write_role` comes only from the person's own config, keyed by
project folder and connection name; DATA.md's `true` is refused (exit 2)
with the fix. Offline: Postgres is a stand-in adapter (a read-only SQLite
file that says its role can write), so the real role gate in
`adapters.postgres.open_connection` decides."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

from resultcheck_shop import run_cli
from truequery import adapters, settings
from truequery import project as P
from truequery.adapters import errors as AE
from truequery.adapters.base import RoleCheckResult
from truequery.adapters.sqlite import SQLiteAdapter

ENV = "TQ_FAKE_PG_DSN"


def _data_md(root: Path, conns: str, default: str = "shop_pg") -> None:
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nconnections:\n" + conns +
        f"default_connection: {default}\n```\n", encoding="utf-8")


def _project(tmp_path: Path, name: str = "shop", pg_extra: str = "",
             lite_extra: str = "") -> Path:
    root = tmp_path / name
    (root / "data").mkdir(parents=True)
    con = sqlite3.connect(root / "data" / "shop.sqlite")
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, amount INTEGER)")
    con.execute("INSERT INTO orders (id, amount) VALUES (1, 5), (2, 7)")
    con.commit()
    con.close()
    _data_md(root,
             f"  shop_pg: {{kind: postgres, dsn_env: {ENV}{pg_extra}}}\n"
             f"  lite: {{kind: sqlite, path: data/shop.sqlite{lite_extra}}}\n")
    return root


def _user_config(text: str) -> Path:
    path = Path(settings.user_config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _allow(folder, names) -> Path:
    return _user_config(yaml.safe_dump(
        {"allow_write_role": {str(folder): list(names)}}))


@pytest.fixture
def fake_pg(monkeypatch):
    """Postgres stand-in: connects to the project's SQLite file and reports
    a role that can write. Records each connection opened."""
    from truequery.adapters import postgres as PG
    opened: list[str] = []
    real = PG.PostgresAdapter

    class FakePostgres(SQLiteAdapter):
        role_words = real.role_words

        def __init__(self, conninfo="", *, connection_name, params=None,
                     timeout_ms=0):
            opened.append(connection_name)
            super().__init__(os.path.join(os.getcwd(), "data", "shop.sqlite"),
                             connection_name=connection_name)
            self.allow_write_role = False
            self.role = None

        def check_role_readonly(self):
            return RoleCheckResult(
                read_only=False, how="stand-in",
                problems=("it can change 1 table through its membership in "
                          "another role",),
                fix_sql=("CREATE ROLE truequery_ro LOGIN PASSWORD '…';",))

    monkeypatch.setattr(PG, "PostgresAdapter", FakePostgres)
    monkeypatch.setenv(ENV, "postgresql://stand-in@nowhere/db")
    return opened


def _expected_refusal(root: Path) -> str:
    snippet = settings.write_role_snippet(str(root), "shop_pg")
    if sys.platform != "win32":
        assert settings.user_config_label() == "~/.config/truequery/config.yaml"
        assert snippet == f"allow_write_role: {{{os.path.realpath(root)}: [shop_pg]}}"
    return (
        "truequery: connection shop_pg: allow_write_role in DATA.md is no "
        "longer read, because DATA.md is shared with the project. If you want "
        "TrueQuery to use this user anyway, add it to your own config "
        f"({settings.user_config_label()}): {snippet}. Then remove the line "
        "from DATA.md.")


def test_the_snippet_is_valid_yaml_for_any_folder(tmp_path):
    for name in ("shop", "my shop", "a: b", "#x", "[y]", "it's"):
        folder = tmp_path / name
        snippet = settings.write_role_snippet(str(folder), "shop_pg")
        assert "\n" not in snippet
        assert yaml.safe_load(snippet) == {
            "allow_write_role": {os.path.realpath(folder): ["shop_pg"]}}


# -- DATA.md ---------------------------------------------------------------------

def test_data_md_true_is_refused_with_the_exact_message(tmp_path, monkeypatch,
                                                          fake_pg):
    root = _project(tmp_path, pg_extra=", allow_write_role: true")
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"],
                             monkeypatch, root)
    assert code == 2 and out == ""
    assert err.strip() == _expected_refusal(root)
    assert fake_pg == []  # refused before anything connects


@pytest.mark.parametrize("argv", [
    ["init", "--from-db", "shop_pg"],
    ["verify", "--schema"],
    ["verify"],
    ["review", "--data", "."],
])
def test_every_command_that_connects_refuses(tmp_path, monkeypatch, fake_pg,
                                             argv):
    root = _project(tmp_path, pg_extra=", allow_write_role: true")
    (root / "contracts").mkdir()
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\nkind: table\nlocation: {connection: "
        "shop_pg, relation: orders}\ngrain: one row per order\nkeys: [id]\n"
        "columns:\n  id: {type: integer}\n  amount: {type: integer}\n",
        encoding="utf-8")
    code, out, err = run_cli(argv, monkeypatch, root)
    assert code == 2, (argv, out, err)
    assert _expected_refusal(root) in err, argv
    assert "Traceback" not in err and fake_pg == []


LITE_WARNING = ("truequery: connection lite: allow_write_role in DATA.md "
                "changes nothing for a sqlite file (TrueQuery opens it "
                "read-only), so the line can be removed")
NOTE = ("DATA.md says allow_write_role: true, which is no longer read; only "
        "the person on this machine can allow a database user that can write, "
        "in their own config, so don't change it yourself: tell the user")


def _without_warning(err: str) -> list[str]:
    return [line for line in err.splitlines() if line != LITE_WARNING]


def test_data_md_true_on_sqlite_warns_and_carries_on(tmp_path, monkeypatch):
    """SQLite and DuckDB have no database user: the line changes nothing, so
    it is a one-line warning on stderr, and everything else is as before."""
    root = _project(tmp_path, lite_extra=", allow_write_role: true")
    plain = _project(tmp_path, name="plain")
    argv = ["verify", "--sql", "SELECT COUNT(*) AS n FROM orders",
            "--connection", "lite"]
    code, out, err = run_cli(argv, monkeypatch, root)
    code0, out0, err0 = run_cli(argv, monkeypatch, plain)
    assert code == code0 == 0
    assert err.splitlines().count(LITE_WARNING) == 1
    assert _without_warning(err) == err0.splitlines()
    # The receipt names it as a Warning; nothing else differs.
    note = LITE_WARNING.removeprefix("truequery: ")
    assert [line for line in out.splitlines() if note not in line] == \
        out0.splitlines()
    assert f"Warning      {note}" in out
    assert "role" not in LITE_WARNING.replace("allow_write_role", "")
    code, out, err = run_cli(argv + ["--json"], monkeypatch, root)
    doc = json.loads(out)
    assert note in doc["warnings"] and note in doc["evidence_record"]["warnings"]


@pytest.mark.parametrize("argv", [
    ["verify"], ["verify", "--json"], ["verify", "--schema"],
    ["review", "--data", "."], ["init", "--from-db", "lite", "--json"],
])
def test_data_md_true_on_sqlite_every_command_warns_once(tmp_path, monkeypatch,
                                                          argv):
    root = _project(tmp_path, lite_extra=", allow_write_role: true")
    _data_md(root, "  lite: {kind: sqlite, path: data/shop.sqlite, "
             "allow_write_role: true}\n", default="lite")
    (root / "contracts").mkdir()
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\nkind: table\nlocation: {connection: "
        "lite, relation: orders}\ngrain: one row per order\nkeys: [id]\n"
        "columns:\n  id: {type: integer}\n  amount: {type: integer}\n",
        encoding="utf-8")
    code, out, err = run_cli(argv, monkeypatch, root)
    assert code in (0, 1), (argv, out, err)
    note = LITE_WARNING.removeprefix("truequery: ")
    # On stderr where the command opens the connection itself, else as the
    # receipt's Warning (or in --json's warnings), as other notices are.
    assert note in out + err, (argv, out, err)
    if "--json" not in argv:
        assert (out + err).count(note) == 1, (argv, out, err)
    assert "Traceback" not in err


def test_data_md_true_doesnt_break_the_rest_of_data_md(tmp_path, monkeypatch):
    """Static checks, context and other connections keep working."""
    root = _project(tmp_path, pg_extra=", allow_write_role: true")
    (root / "q.sql").write_text("SELECT id FROM orders\n", encoding="utf-8")
    code, out, err = run_cli(["review", "q.sql"], monkeypatch, root)
    assert code in (0, 1) and "Traceback" not in err
    code, out, err = run_cli(["verify", "--sql", "SELECT COUNT(*) AS n FROM "
                              "orders", "--connection", "lite"],
                             monkeypatch, root)
    assert code == 0, err
    code, out, err = run_cli(["context"], monkeypatch, root)
    assert code == 0
    # An agent reads this line: it says who decides, not the user's fix.
    assert f"TABLES on shop_pg (postgres): not read: {NOTE}" in out
    assert "TABLES on lite (sqlite): not read" not in out


def test_data_md_false_is_fine(tmp_path, monkeypatch):
    root = _project(tmp_path, pg_extra=", allow_write_role: false",
                    lite_extra=", allow_write_role: false")
    code, out, err = run_cli(["verify", "--sql", "SELECT COUNT(*) AS n FROM "
                              "orders", "--connection", "lite"],
                             monkeypatch, root)
    assert code == 0, err
    conns = P.load_config(str(root))["connections"]
    assert "allow_write_role" not in conns["shop_pg"]
    assert "allow_write_role_in_data_md" not in conns["shop_pg"]


def test_data_md_false_still_refuses_a_role_that_can_write(
        tmp_path, monkeypatch, fake_pg):
    root = _project(tmp_path, pg_extra=", allow_write_role: false")
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"],
                             monkeypatch, root)
    assert code == 2
    assert "the role can write, so TrueQuery won't use it" in err
    assert settings.write_role_snippet(str(root), "shop_pg") in err
    assert "config.yaml), not DATA.md" in err


def test_a_raw_spec_with_allow_write_role_true_is_not_honoured(
        tmp_path, monkeypatch, fake_pg):
    """Only the user config sets it: a caller that passes the key itself
    (no marker) gets it dropped, and the role is refused."""
    root = _project(tmp_path)
    monkeypatch.chdir(root)
    with pytest.raises(AE.AdapterError) as info:
        adapters.connect(str(root), "shop_pg", {"shop_pg": {
            "kind": "postgres", "dsn_env": ENV, "allow_write_role": True}})
    assert type(info.value).__name__ == "RoleRefused"


# -- the user config ---------------------------------------------------------------

def test_user_config_allows_it_and_every_run_says_so(tmp_path, monkeypatch,
                                                      fake_pg):
    root = _project(tmp_path)
    _allow(root, ["shop_pg"])
    code, out, err = run_cli(["verify", "--sql", "SELECT COUNT(*) AS n FROM "
                              "orders"], monkeypatch, root)
    assert code == 0, err
    assert "\nWarning      connection shop_pg uses a role that can write" in out
    assert "(allowed by `allow_write_role` in your own config)" in out
    assert "uses a role that can write" in err
    code, out, err = run_cli(["verify", "--sql", "SELECT COUNT(*) AS n FROM "
                              "orders", "--json"], monkeypatch, root)
    doc = json.loads(out)
    assert doc["warnings"] and doc["evidence_record"]["warnings"]
    assert "role that can write" in doc["evidence_record"]["warnings"][0]
    code, out, err = run_cli(["init", "--from-db", "shop_pg", "--json"],
                             monkeypatch, root)
    assert code == 0, err
    assert json.loads(out)["write_role"] is True
    assert "allow_write_role" not in (root / "DATA.md").read_text()


def test_not_for_another_project_folder(tmp_path, monkeypatch, fake_pg):
    root = _project(tmp_path)
    other = _project(tmp_path, name="other")
    _allow(other, ["shop_pg"])
    code, _, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                           root)
    assert code == 2 and "the role can write" in err
    # nor a folder inside the allowed one
    inner = _project(other, name="vendor")
    code, _, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                           inner)
    assert code == 2 and "the role can write" in err


def test_not_for_another_connection_name(tmp_path, monkeypatch, fake_pg):
    root = _project(tmp_path)
    _allow(root, ["other_pg", "lite"])
    code, _, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                           root)
    assert code == 2 and "the role can write" in err


def test_not_through_a_link_that_resolves_elsewhere(tmp_path, monkeypatch,
                                                    fake_pg):
    root = _project(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    _allow(link, ["shop_pg"])
    code, _, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                           root)
    assert code == 2 and "the role can write" in err
    # The project reached through a link is the same project.
    link2 = tmp_path / "link2"
    link2.symlink_to(root, target_is_directory=True)
    _allow(link2, ["shop_pg"])
    assert settings.write_role_allowed(str(root), "shop_pg")
    _allow(root, ["shop_pg"])
    assert settings.write_role_allowed(str(link2), "shop_pg")


def test_trailing_slash_and_case(tmp_path):
    root = _project(tmp_path)
    _allow(str(root) + os.sep, ["shop_pg"])
    assert settings.write_role_allowed(str(root), "shop_pg")
    swapped = str(root).swapcase()
    _allow(swapped, ["shop_pg"])
    case_blind = os.path.exists(swapped)
    assert settings.write_role_allowed(str(root), "shop_pg") is case_blind


def test_xdg_config_home_is_respected(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert settings.user_config_path() == str(
        tmp_path / "xdg" / "truequery" / "config.yaml")
    assert not settings.write_role_allowed(str(root), "shop_pg")
    _allow(root, ["shop_pg"])
    assert (tmp_path / "xdg" / "truequery" / "config.yaml").exists()
    assert settings.write_role_allowed(str(root), "shop_pg")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg2"))
    assert not settings.write_role_allowed(str(root), "shop_pg")


ABS = object()  # a full path, filled in per test


@pytest.mark.parametrize("value,words", [
    ("allow_write_role: [", "not valid YAML"),
    (True, "must be a mapping of project folder"),
    (None, "must be a mapping of project folder"),
    (["/abs/shop"], "must be a mapping of project folder"),
    ({"relative/shop": ["shop_pg"]}, "isn't a full path"),
    ({"~/shop": ["shop_pg"]}, "starts with ~"),
    ({"": ["shop_pg"]}, "must be a mapping of project folder"),
    ({ABS: "shop_pg"}, "must be a list of connection"),
    ({ABS: None}, "must be a list of connection"),
    ({ABS: ["shop pg!"]}, "isn't a connection name"),
    ({ABS: [{"a": 1}]}, "an entry isn't a connection"),
])
def test_a_broken_user_config_is_a_clear_error(tmp_path, monkeypatch, fake_pg,
                                               value, words):
    root = _project(tmp_path)
    if isinstance(value, str):
        _user_config(value)
    else:
        if isinstance(value, dict):
            value = {(str(tmp_path / "abs") if k is ABS else k): v
                     for k, v in value.items()}
        _user_config(yaml.safe_dump({"allow_write_role": value}))
    with pytest.raises(P.ConfigError) as info:
        settings.write_role_allowed(str(root), "shop_pg")
    assert words in str(info.value)
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                             root)
    assert code == 2 and "Traceback" not in err and words in err
    if not isinstance(value, str):
        # (Broken YAML stops every command earlier, with the same words.)
        assert err.startswith("truequery: connection shop_pg: your own "
                              "config isn't valid: ")


def test_an_empty_list_allows_nothing(tmp_path, monkeypatch, fake_pg):
    root = _project(tmp_path)
    _allow(root, [])
    code, _, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                           root)
    assert code == 2 and "the role can write" in err


def test_sqlite_and_hooks_never_read_the_user_config(tmp_path, monkeypatch):
    """A broken user config doesn't touch a SQLite connection: local files
    have no role to check, and the hooks open only those."""
    root = _project(tmp_path)
    _user_config("allow_write_role: [")
    spec = adapters.write_role_spec(str(root), "lite",
                                    {"kind": "sqlite", "path": "data/x"})
    assert spec == {"kind": "sqlite", "path": "data/x"}
    spec = adapters.write_role_spec(
        str(root), "lite", {"kind": "sqlite", "path": "data/x",
                            "allow_write_role_in_data_md": True})
    assert spec == {"kind": "sqlite", "path": "data/x",
                    "notices": (LITE_WARNING.removeprefix("truequery: "),)}


# -- MCP -------------------------------------------------------------------------------

def _mcp(root, name, arguments):
    from truequery import mcp_server
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
    res = resp["result"]
    return res["content"][0]["text"], res["isError"]


def test_mcp_gives_the_same_refusal(tmp_path, monkeypatch, fake_pg):
    root = _project(tmp_path, pg_extra=", allow_write_role: true",
                    lite_extra=", allow_write_role: true")
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, "truequery_verify_query", {"sql": "SELECT 1 AS x"})
    assert is_error
    assert text.splitlines()[0] == "not run: " + NOTE
    assert text.splitlines()[0].endswith("tell the user")
    assert _expected_refusal(root).removeprefix("truequery: ") in text
    text, is_error = _mcp(root, "truequery_verify_query",
                          {"sql": "SELECT COUNT(*) AS n FROM orders",
                           "connection": "lite"})
    assert not is_error, text
    assert LITE_WARNING.removeprefix("truequery: ") in text
    assert fake_pg == []


@pytest.mark.parametrize("tool,args", [
    ("truequery_verify", {}),
    ("truequery_review", {"paths": ["."], "data": True}),
])
def test_mcp_verify_and_review_name_the_refusal(tmp_path, monkeypatch,
                                                fake_pg, tool, args):
    root = _project(tmp_path, pg_extra=", allow_write_role: true")
    (root / "contracts").mkdir()
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\nkind: table\nlocation: {connection: "
        "shop_pg, relation: orders}\ngrain: one row per order\nkeys: [id]\n"
        "columns:\n  id: {type: integer}\n  amount: {type: integer}\n",
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, tool, args)
    assert is_error, text
    assert text.splitlines()[0] == "tool could not run: " + NOTE
    assert fake_pg == []


def test_mcp_with_the_user_config_warns(tmp_path, monkeypatch, fake_pg):
    root = _project(tmp_path)
    _allow(root, ["shop_pg"])
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, "truequery_verify_query",
                          {"sql": "SELECT COUNT(*) AS n FROM orders"})
    assert not is_error, text
    assert "uses a role that can write" in text


def test_the_skill_never_tells_an_agent_to_set_it():
    skills = Path(__file__).resolve().parents[1] / "plugin" / "skills"
    for path in skills.rglob("*.md"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "allow_write_role" in line:
                assert "never add" in line, (path, line)



@pytest.mark.parametrize("sql", ["SELECT id FROM orders",
                                 "SELECT id FROM orders WHERE id = 99"])
def test_the_hook_is_unchanged_and_reads_no_user_config(tmp_path, capsys, sql):
    """The hook opens only SQLite and DuckDB. The old line in DATA.md changes
    nothing for it (same outcome, nothing printed), and a broken user
    config changes nothing either."""
    from truequery import hookquery as HQ
    _user_config("allow_write_role: [")
    outcomes = []
    for name, extra in (("with", ", allow_write_role: true"), ("plain", "")):
        root = _project(tmp_path, name=name, lite_extra=extra)
        _data_md(root, f"  lite: {{kind: sqlite, path: data/shop.sqlite"
                 f"{extra}}}\n", default="lite")
        outcomes.append(HQ._run_check(
            str(root), P.load_config(str(root)), {}, connection="lite",
            sql=sql, rel="q.sql", deadline=HQ.Deadline()))
    with_line, plain = outcomes
    assert with_line.status == plain.status != "not_run"
    assert with_line.lines == plain.lines
    assert with_line.open_slugs == plain.open_slugs
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_the_agent_note_is_the_same_in_the_mcp_server():
    from truequery import mcp_server
    assert mcp_server.AGENT_WRITE_ROLE_NOTE == adapters.AGENT_WRITE_ROLE_NOTE


def test_the_user_config_follows_the_connection_name_not_its_target(
        tmp_path, monkeypatch, fake_pg):
    """Documented limit: the allowance names a project folder and a
    connection; if DATA.md later points that connection elsewhere, the
    allowance follows the name."""
    root = _project(tmp_path)
    _allow(root, ["shop_pg"])
    _data_md(root, "  shop_pg: {kind: postgres, dsn_env: OTHER_DSN}\n")
    monkeypatch.setenv("OTHER_DSN", "postgresql://x@elsewhere/db")
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"],
                             monkeypatch, root)
    assert code == 0 and "uses a role that can write" in err


# -- MySQL: refused like Postgres ----------------------------------------------------

MY_ENV = "TQ_FAKE_MY_DSN"


@pytest.fixture
def fake_mysql(monkeypatch):
    """MySQL stand-in: answers from the project's SQLite file, and its user
    check says the user can do more than read. The real gate in
    `adapters.mysql.open_connection` decides."""
    from truequery.adapters import mysql as MY
    opened: list[str] = []

    class FakeMySQL(SQLiteAdapter):
        dialect = "mysql"

        def __init__(self, params, *, connection_name, timeout_ms=0):
            opened.append(connection_name)
            super().__init__(os.path.join(os.getcwd(), "data", "shop.sqlite"),
                             connection_name=connection_name)
            self.allow_write_role = False
            self.notices = ()
            self.role = None

        def check_role_readonly(self):
            return RoleCheckResult(
                read_only=False, how="stand-in",
                problems=("it can change data (INSERT) on 1 table",),
                fix_sql=("CREATE USER 'truequery_ro'@'%' IDENTIFIED BY '…';",))

        def resolve_relation(self, name):
            return None

    monkeypatch.setattr(MY, "MySQLAdapter", FakeMySQL)
    monkeypatch.setenv(MY_ENV, "mysql://ro:pw@127.0.0.1:3306/shop")
    return opened


def _my_project(tmp_path: Path, extra: str = "") -> Path:
    root = _project(tmp_path)
    _data_md(root, f"  shop_my: {{kind: mysql, dsn_env: {MY_ENV}{extra}}}\n",
             default="shop_my")
    return root


def test_mysql_data_md_true_is_refused(tmp_path, monkeypatch, fake_mysql):
    root = _my_project(tmp_path, ", allow_write_role: true")
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"],
                             monkeypatch, root)
    assert code == 2 and out == ""
    assert err.strip() == (
        "truequery: connection shop_my: allow_write_role in DATA.md is no "
        "longer read, because DATA.md is shared with the project. If you want "
        "TrueQuery to use this user anyway, add it to your own config "
        f"({settings.user_config_label()}): "
        f"{settings.write_role_snippet(str(root), 'shop_my')}. Then remove "
        "the line from DATA.md.")
    assert fake_mysql == []
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, "truequery_verify_query", {"sql": "SELECT 1 AS x"})
    assert is_error and text.splitlines()[0] == "not run: " + NOTE


def test_mysql_user_that_can_write_is_refused_with_the_user_config_fix(
        tmp_path, monkeypatch, fake_mysql):
    root = _my_project(tmp_path)
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"],
                             monkeypatch, root)
    assert code == 2
    assert "the user can do more than read its data" in err
    assert ("you can let TrueQuery use this user anyway in your own config "
            f"({settings.user_config_label()}), not DATA.md: "
            f"{settings.write_role_snippet(str(root), 'shop_my')}.") in err
    assert "allow_write_role: true" not in err


def test_mysql_user_config_entry_allows_it(tmp_path, monkeypatch, fake_mysql):
    root = _my_project(tmp_path)
    _allow(root, ["shop_my"])
    code, out, err = run_cli(["verify", "--sql", "SELECT COUNT(*) AS n FROM "
                              "orders"], monkeypatch, root)
    assert code == 0, err
    assert "\nWarning      connection shop_my uses a role that can write" in out
    _allow(root, ["other_my"])
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch,
                             root)
    assert code == 2 and "the user can do more than read its data" in err


def _lite_only_project(tmp_path: Path, name: str, extra: str) -> Path:
    root = _project(tmp_path, name=name)
    _data_md(root, "  lite: {kind: sqlite, path: data/shop.sqlite"
             f"{extra}}}\n", default="lite")
    (root / "contracts").mkdir()
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\nkind: table\nlocation: {connection: "
        "lite, relation: orders}\ngrain: one row per order\nkeys: [id]\n"
        "columns:\n  id: {type: integer}\n  amount: {type: integer}\n",
        encoding="utf-8")
    return root


def test_review_data_on_sqlite_only_adds_a_warning(tmp_path, monkeypatch):
    """The SQLite notice is a Warning, never "Not verified": the review
    receipt and the MCP verdict are those of a project without the line."""
    root = _lite_only_project(tmp_path, "with", ", allow_write_role: true")
    plain = _lite_only_project(tmp_path, "plain", "")
    note = LITE_WARNING.removeprefix("truequery: ")
    code, out, err = run_cli(["review", "--data", "."], monkeypatch, root)
    code0, out0, err0 = run_cli(["review", "--data", "."], monkeypatch, plain)
    assert code == code0
    assert f"Warning      {note}" in out
    assert "Not verified" not in out0 and "Not verified" not in out
    assert [line for line in out.splitlines() if note not in line] == \
        out0.splitlines()
    monkeypatch.chdir(tmp_path)
    text, _ = _mcp(root, "truequery_review", {"paths": ["."], "data": True})
    text0, _ = _mcp(plain, "truequery_review", {"paths": ["."], "data": True})
    assert text.splitlines()[0] == text0.splitlines()[0]
    assert "(other data was not checked)" not in text.splitlines()[0]


def test_refused_role_lines_for_agents_say_tell_the_user(tmp_path,
                                                          monkeypatch,
                                                          fake_pg):
    root = _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, "truequery_verify_query", {"sql": "SELECT 1 AS x"})
    assert is_error
    assert text.splitlines()[0] == (
        "not run: the connection's role can write, so TrueQuery won't use "
        "it: give the user the fix below; don't change DATA.md or their "
        "config yourself: tell the user")
    code, out, err = run_cli(["context"], monkeypatch, root)
    assert ("TABLES on shop_pg (postgres): not read: the role can write, so "
            "TrueQuery won't use it; run `truequery verify --schema` for the "
            "fix and give it to the user (don't change DATA.md or their "
            "config yourself)") in out


def test_a_role_that_can_do_more_than_read_gets_the_same_agent_lines(
        tmp_path, monkeypatch, fake_pg):
    from truequery.adapters import postgres as PG
    monkeypatch.setattr(PG.PostgresAdapter, "check_role_readonly",
                        lambda self: RoleCheckResult(
                            read_only=False, how=PG.MORE_THAN_READ,
                            problems=("it can create and change roles (CREATEROLE)",),
                            fix_sql=("CREATE ROLE truequery_ro LOGIN PASSWORD '…';",)))
    root = _project(tmp_path)
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch, root)
    assert code == 2
    assert ("connection shop_pg: the role can do more than read, so TrueQuery "
            "won't use it") in err
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, "truequery_verify_query", {"sql": "SELECT 1 AS x"})
    assert is_error
    assert text.splitlines()[0] == (
        "not run: the connection's role can do more than read, so TrueQuery "
        "won't use it: give the user the fix below; don't change DATA.md or "
        "their config yourself: tell the user")
    code, out, err = run_cli(["context"], monkeypatch, root)
    assert ("TABLES on shop_pg (postgres): not read: the role can do more than "
            "read, so TrueQuery won't use it; run `truequery verify --schema` "
            "for the fix and give it to the user (don't change DATA.md or "
            "their config yourself)") in out


def test_an_allowed_role_that_can_do_more_than_read_is_named_so(
        tmp_path, monkeypatch, fake_pg):
    from truequery.adapters import postgres as PG
    monkeypatch.setattr(PG.PostgresAdapter, "check_role_readonly",
                        lambda self: RoleCheckResult(
                            read_only=False, how=PG.MORE_THAN_READ,
                            problems=("it can create and change roles (CREATEROLE)",),
                            fix_sql=("CREATE ROLE truequery_ro LOGIN PASSWORD '…';",)))
    root = _project(tmp_path)
    _allow(root, ["shop_pg"])
    for args in (["verify", "--sql", "SELECT COUNT(*) AS n FROM orders"],
                 ["init", "--from-db", "shop_pg"]):
        code, out, err = run_cli(args, monkeypatch, root)
        assert "role that can do more than read" in out + err, (args, out, err)
        assert "can write" not in out + err, (args, out, err)
    monkeypatch.chdir(tmp_path)
    text, is_error = _mcp(root, "truequery_verify_query",
                          {"sql": "SELECT COUNT(*) AS n FROM orders"})
    assert not is_error, text
    assert text.splitlines()[0].endswith(
        "; warning: the connection's role can do more than read (see Warning below)")
    # The schema check and a contract run name it from the run's lists.
    from truequery import dataverify, fromdb
    assert dataverify.write_role_lines({"write_role": ["a", "b"],
                                        "more_than_read": ["b"]}) == [
        "connection a: connected as a role that can write; reads only, in a "
        "read-only transaction (allowed by `allow_write_role` in your own config)",
        "connection b: connected as a role that can do more than read; reads "
        "only, in a read-only transaction (allowed by `allow_write_role` in your "
        "own config)"]
    text = fromdb.render_schema([], ["a", "b"], ["b"])
    assert "connection a: connected as a role that can write;" in text
    assert "connection b: connected as a role that can do more than read;" in text


def test_a_deeply_nested_user_config_is_a_clear_error(tmp_path, monkeypatch,
                                                      fake_pg):
    root = _project(tmp_path)
    _user_config("allow_write_role: " + "[" * 5000 + "]" * 5000 + "\n")
    with pytest.raises(P.ConfigError) as info:
        settings.write_role_allowed(str(root), "shop_pg")
    assert "nested too deeply" in str(info.value) \
        or "must be a mapping" in str(info.value)
