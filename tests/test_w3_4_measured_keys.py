"""W3-4: keys measured by `truequery init --from-db --measure` (and the
database's and dbt's) power the double-counting checks.

A measured key is a fact about the data when it was measured. Whenever a
verdict rests on one, it is re-confirmed first by a live uniqueness check
inside the result checks' query budget; when that can't run, or the key no
longer holds, the result is a warning (`not_verified`), never a finding or
a pass. The order is contract, the database's own key, the dbt manifest,
measured. A COUNT(*) over a LEFT JOIN on a key of the joined table counts
right, so `verify --query` replaces that static finding with a pass line.

The database here is generic, written for these tests: a club with
accounts, their orders, a few regions and tags; nothing declares a key.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from truequery import cli, hookquery, keylookup
from truequery import project as P
from truequery import resultcheck as RC

REPO = Path(__file__).resolve().parent.parent
SRC = str(REPO / "plugin" / "engine" / "src")
SENTINEL = "zq-sentinel-region"

WRONG = ("SELECT a.region, SUM(a.credit) AS credit\n"
         "FROM accounts a JOIN orders o ON o.account_id = a.account_id\n"
         "GROUP BY a.region\n")
RIGHT = ("SELECT a.region, SUM(o.amount) AS spent\n"
         "FROM orders o JOIN accounts a ON a.account_id = o.account_id\n"
         "GROUP BY a.region\n")


def build(path: Path, *, primary_key: bool = False) -> None:
    """60 accounts (51 to 60 have no orders), 150 orders, 6 regions, tags
    keyed by (account_id, tag). Credit and amount repeat on purpose."""
    con = sqlite3.connect(path)
    pk = " PRIMARY KEY" if primary_key else ""
    con.execute(f"CREATE TABLE accounts (account_id INTEGER{pk}, region TEXT, "
                "credit INTEGER)")
    con.execute("CREATE TABLE orders (order_id INTEGER, account_id INTEGER, "
                "amount INTEGER)")
    con.execute("CREATE TABLE regions (code TEXT, label TEXT)")
    con.execute("CREATE TABLE tags (account_id INTEGER, tag TEXT, weight INTEGER)")
    regions = ["north", "south", "east", SENTINEL]
    con.executemany("INSERT INTO accounts VALUES (?, ?, ?)",
                    [(i, regions[i % 4], 10 * (i % 7)) for i in range(1, 61)])
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)",
                    [(i, 1 + (i * 7) % 50, 5 * (i % 9)) for i in range(1, 151)])
    con.executemany("INSERT INTO regions VALUES (?, ?)",
                    [(c, c.title()) for c in ("n", "s", "e", "w", "c", "x")])
    con.executemany("INSERT INTO tags VALUES (?, ?, ?)",
                    [(a, t, (a + i) % 3) for a in range(1, 31)
                     for i, t in enumerate(("gold", "new", "late")[: 1 + a % 3])])
    con.commit()
    con.close()


def project(root: Path, *, primary_key: bool = False) -> Path:
    root.mkdir(parents=True)
    (root / "data").mkdir()
    build(root / "data" / "club.sqlite", primary_key=primary_key)
    (root / "DATA.md").write_text(
        "# Data\n\n```tq-config\ndefault_connection: club\nconnections:\n"
        "  club: {kind: sqlite, path: data/club.sqlite}\n```\n", encoding="utf-8")
    (root / "q").mkdir()
    (root / "q" / "wrong.sql").write_text(WRONG, encoding="utf-8")
    (root / "q" / "right.sql").write_text(RIGHT, encoding="utf-8")
    return root


def run(root: Path, *argv) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0, {SRC!r}); from truequery.cli import main; "
         "sys.exit(main(sys.argv[1:]))", *argv],
        cwd=root, capture_output=True, text=True, timeout=120, env=os.environ.copy())
    return proc.returncode, proc.stdout, proc.stderr


def measure(root: Path) -> None:
    code, out, err = run(root, "init", "--from-db", "club", "--measure")
    assert code == 0, out + err
    shutil.rmtree(root / "contracts", ignore_errors=True)   # its drafts


@pytest.fixture
def club(tmp_path, isolated_home) -> Path:
    root = project(tmp_path / "club")
    measure(root)
    return root


def fanout(doc: dict) -> list[dict]:
    return [c for c in doc["result_checks"] if c["rule"] == RC.FANOUT]


def verify(root: Path, rel: str) -> tuple[int, dict]:
    code, out, err = run(root, "verify", "--query", rel, "--json")
    assert out.strip().startswith("{"), out + err
    return code, json.loads(out)


def change(root: Path, *statements: str) -> None:
    con = sqlite3.connect(root / "data" / "club.sqlite")
    for s in statements:
        con.execute(s)
    con.commit()
    con.close()


# -- a measured key finds the double count, and passes the right query ---------------

def test_a_measured_key_finds_the_double_count(club):
    code, doc = verify(club, "q/wrong.sql")
    assert code == 1
    [acc] = fanout(doc)
    assert acc["status"] == "fail"
    m = acc["metrics"]
    assert (m["table"], m["key"], m["key_source"]) == ("accounts", ["account_id"],
                                                       "measured")
    assert m["reconfirmed"] is True and m["measured_rows"] == 60 and m["rows_now"] == 60
    assert len(m["measured_at"]) == 10
    assert acc["why"].endswith(
        f"(key account_id: measured by truequery init --from-db --measure on "
        f"{m['measured_at']} over 60 rows, re-confirmed now over 60 rows)")


def test_the_receipt_names_the_measured_key(club):
    code, out, _ = run(club, "verify", "--query", "q/wrong.sql")
    assert code == 1
    [line] = [x for x in out.splitlines() if x.startswith("Keys used")]
    assert line.split(None, 2)[2].startswith("accounts (account_id): measured on ")
    assert line.endswith("over 60 rows, re-confirmed now over 60 rows")


def test_a_measured_key_passes_the_right_query(club):
    code, doc = verify(club, "q/right.sql")
    assert code == 0
    [orders] = fanout(doc)
    assert orders["status"] == "pass" and orders["metrics"]["key_source"] == "measured"
    assert orders["metrics"]["table"] == "orders"


def test_without_facts_there_is_no_confirmed_key(tmp_path, isolated_home):
    root = project(tmp_path / "bare")
    code, doc = verify(root, "q/wrong.sql")
    assert code == 0
    assert {c["why"] for c in fanout(doc)} == {"no confirmed key for accounts"}


def test_a_table_too_small_to_measure_gets_no_key(club):
    (club / "q" / "regions.sql").write_text(
        "SELECT SUM(LENGTH(r.label)) AS n FROM regions r "
        "JOIN accounts a ON a.region = r.code\n", encoding="utf-8")
    code, doc = verify(club, "q/regions.sql")
    assert {c["why"] for c in fanout(doc)} == {"no confirmed key for regions"}


def test_a_two_column_measured_key(club):
    (club / "q" / "tags.sql").write_text(
        "SELECT t.tag, SUM(t.weight) AS w FROM tags t "
        "JOIN orders o ON o.account_id = t.account_id GROUP BY t.tag\n",
        encoding="utf-8")
    code, doc = verify(club, "q/tags.sql")
    assert code == 1
    [tags] = fanout(doc)
    assert tags["metrics"]["key"] == ["account_id", "tag"]
    assert tags["metrics"]["key_source"] == "measured"


# -- the data changed since measuring --------------------------------------------------

def test_rows_added_since_measuring_are_re_confirmed(club):
    change(club, "INSERT INTO accounts SELECT account_id + 1000, region, credit "
                 "FROM accounts WHERE account_id <= 10")
    code, doc = verify(club, "q/wrong.sql")
    assert code == 1
    [acc] = fanout(doc)
    assert acc["metrics"]["rows_now"] == 70 and acc["metrics"]["measured_rows"] == 60
    assert "re-confirmed now over 70 rows" in acc["why"]


def test_a_key_that_repeats_now_is_a_warning_not_a_finding(club):
    change(club, "INSERT INTO accounts SELECT * FROM accounts WHERE account_id = 5")
    code, doc = verify(club, "q/wrong.sql")
    assert code == 0                        # exit code unchanged: not a finding
    [acc] = fanout(doc)
    assert acc["status"] == "not_verified"
    assert acc["metrics"]["reconfirmed"] is False
    assert acc["why"].startswith(
        "the key accounts (account_id) measured on ")
    assert acc["why"].endswith("wasn't re-confirmed, so it isn't used: its values "
                               "repeat now (61 rows, 60 different values)")
    assert acc["fix"] == ("tell the user: accounts has no one row per account_id "
                          "now, so nothing may rest on it as a key")


def test_the_same_row_count_with_a_repeated_key_is_a_warning(club):
    # An UPDATE: the count is unchanged, yet the key no longer holds.
    change(club, "UPDATE accounts SET account_id = 2 WHERE account_id = 3")
    code, doc = verify(club, "q/wrong.sql")
    assert code == 0
    [acc] = fanout(doc)
    assert acc["status"] == "not_verified" and acc["metrics"]["rows_now"] == 60


def test_the_receipt_lists_the_warning_under_not_verified(club):
    change(club, "UPDATE accounts SET account_id = 2 WHERE account_id = 3")
    code, out, _ = run(club, "verify", "--query", "q/wrong.sql")
    assert code == 0
    [line] = [x for x in out.splitlines() if x.startswith("Not verified")]
    assert line.startswith("Not verified result/join-fanout on accounts: the key "
                           "accounts (account_id) measured on ")
    assert not [x for x in out.splitlines() if x.startswith("Keys used")]


def test_a_key_with_empty_cells_now_is_a_warning(club):
    change(club, "UPDATE accounts SET account_id = NULL WHERE account_id = 3")
    code, doc = verify(club, "q/wrong.sql")
    [acc] = fanout(doc)
    assert acc["status"] == "not_verified"
    assert "it has empty cells now (60 rows, 1 without a value)" in acc["why"]


def _checks_with_budget(root: Path, sql: str, budget: int) -> list:
    from truequery import adapters
    cfg = P.load_config(str(root))
    adapter = adapters.connect(str(root), "club", cfg["connections"])
    try:
        keys = keylookup.result_keys(str(root), None, {}, None, sql, "sqlite",
                                     adapter, "club", cfg["connections"])
        runner = RC.Runner(adapter, "sqlite", 100, 10_000, time.monotonic(),
                           max_probes=budget)
        return RC.check_fanout(RC.parse_shape(sql, "sqlite"), runner, keys,
                               "q", "club")
    finally:
        adapter.close()


def test_the_live_check_past_the_budget_is_a_warning(club):
    [acc] = _checks_with_budget(club, WRONG, 0)
    assert acc.status == "not_verified" and acc.metrics["reconfirmed"] is False
    assert acc.why.endswith("wasn't re-confirmed, so it isn't used: the result "
                            "checks' budget of 0 extra queries per verify was "
                            "used up before this check could run")
    [acc] = _checks_with_budget(club, WRONG, 2)
    assert acc.status == "fail"


def test_the_live_check_runs_once_per_table(club):
    from truequery import adapters
    cfg = P.load_config(str(club))
    adapter = adapters.connect(str(club), "club", cfg["connections"])
    try:
        keys = keylookup.result_keys(str(club), None, {}, None, WRONG, "sqlite",
                                     adapter, "club", cfg["connections"])
        runner = RC.Runner(adapter, "sqlite", 100, 10_000, time.monotonic())
        node = RC.parse_shape(WRONG, "sqlite").sources["a"][1]
        first = RC.usable_key("accounts", node, keys, runner)
        again = RC.usable_key("accounts", node, keys, runner)
    finally:
        adapter.close()
    assert first == again and runner.attempts == 1


# -- order and scope ----------------------------------------------------------------

def test_the_databases_key_comes_before_the_measured_one(tmp_path, isolated_home):
    root = project(tmp_path / "pk", primary_key=True)
    measure(root)
    code, doc = verify(root, "q/wrong.sql")
    assert code == 1
    [acc] = fanout(doc)
    assert acc["metrics"]["key_source"] == "database"
    assert "measured" not in acc["why"] and "reconfirmed" not in acc["metrics"]
    code, out, _ = run(root, "verify", "--query", "q/wrong.sql")
    assert not [x for x in out.splitlines() if x.startswith("Keys used")]


class _NoCatalog:
    dialect = "sqlite"

    def introspect_schema(self, **_):
        return []


class _Tier(dict):
    info: dict = {}


def test_a_dbt_key_comes_before_a_measured_one():
    import sqlglot
    node = sqlglot.parse_one("select * from t", read="sqlite").find(
        sqlglot.exp.Table)
    keys = RC.KeyIndex({}, later=[(RC.DBT, {"t": [["a"]]}),
                                  (RC.MEASURED, _Tier(t=[["b"]]))])
    assert RC.key_and_source("t", node, keys, _NoCatalog(), "sqlite") == (("a",), "dbt")
    keys = RC.KeyIndex({}, later=[(RC.DBT, {}), (RC.MEASURED, _Tier(t=[["b"]]))])
    assert RC.key_and_source("t", node, keys, _NoCatalog(), "sqlite") == (
        ("b",), "measured")


def test_facts_of_another_file_are_never_used(club, tmp_path):
    other = project(tmp_path / "other")    # the same tables, another file
    code, doc = verify(other, "q/wrong.sql")
    assert code == 0
    assert {c["why"] for c in fanout(doc)} == {"no confirmed key for accounts"}


def test_a_confirmed_contracts_key_comes_first(club):
    (club / "contracts").mkdir()
    (club / "contracts" / "accounts.yaml").write_text(
        "version: 2\ndataset: accounts\ngrain: one row per account and region\n"
        "location: {relation: main.accounts}\nkeys: [[account_id, region]]\n"
        "columns:\n  account_id: {type: integer}\n  region: {type: string}\n",
        encoding="utf-8")
    code, doc = verify(club, "q/wrong.sql")
    [acc] = fanout(doc)
    assert acc["metrics"]["key_source"] == "contract"
    assert acc["metrics"]["key"] == ["account_id", "region"]
    code, out, _ = run(club, "verify", "--query", "q/wrong.sql")
    [line] = [x for x in out.splitlines() if x.startswith("Keys used")]
    assert line == ("Keys used    accounts (account_id, region): a confirmed "
                    "contract")


def test_unreadable_facts_add_nothing(club):
    for path in (Path(os.environ["XDG_CACHE_HOME"]) / "truequery" / "facts").glob(
            "*/facts.json"):
        path.write_text("{not json", encoding="utf-8")
    code, doc = verify(club, "q/wrong.sql")
    assert code == 0
    assert {c["why"] for c in fanout(doc)} == {"no confirmed key for accounts"}


# -- values never leave the facts store ------------------------------------------------

def test_no_value_from_the_facts_is_in_any_output(club):
    """The sentinel region is in the facts' value lists and in the result
    table (stdout, the person's own data), and nowhere else: not in --json
    (no rows asked for), the evidence, the receipt or a finding's text."""
    facts_text = "".join(p.read_text() for p in (
        Path(os.environ["XDG_CACHE_HOME"]) / "truequery" / "facts").glob("*/facts.json"))
    assert SENTINEL in facts_text
    for rel in ("q/wrong.sql", "q/right.sql"):
        assert SENTINEL not in run(club, "verify", "--query", rel, "--json")[1]
        out = run(club, "verify", "--query", rel)[1]
        receipt = out.split("TrueQuery receipt", 1)[1]
        findings = [x for x in out.splitlines() if "[result/" in x]
        assert SENTINEL not in receipt and not any(SENTINEL in x for x in findings)
    assert SENTINEL not in (club / ".truequery" / "evidence.jsonl").read_text()


# -- the hook ---------------------------------------------------------------------------

def _hook_check(root: Path, rel: str):
    sql = (root / rel).read_text()
    return hookquery.run_check(str(root), P.load_config(str(root)), {},
                               connection="club", sql=sql, rel=rel,
                               deadline=hookquery.Deadline())


def test_the_hook_finds_the_same_double_count(club):
    outcome = _hook_check(club, "q/wrong.sql")
    assert outcome.status == "finding" and RC.FANOUT in outcome.open_slugs
    assert "(key account_id: measured by truequery init --from-db --measure on " in outcome.lines[0]


def test_the_hook_takes_an_unconfirmed_key_as_not_a_clean_pass(club):
    change(club, "UPDATE accounts SET account_id = 2 WHERE account_id = 3")
    outcome = _hook_check(club, "q/wrong.sql")
    assert outcome.status == "not_run"
    assert outcome.reason == "a measured key not re-confirmed"
    assert hookquery.SKIP_WORDS[outcome.reason]


def test_the_hook_reads_facts_only_when_a_table_has_no_other_key(club):
    """The hook may load the facts store lazily, read-only; it never loads
    the code that measures."""
    for event, tool, loaded in (
            ("PostToolUse", {"tool_name": "Bash", "tool_input": {
                "command": "sqlite3 data/club.sqlite < q/wrong.sql"}}, True),
            ("PostToolUse", {"tool_name": "Bash", "tool_input": {
                "command": "sqlite3 data/club.sqlite "
                           "'SELECT region FROM accounts WHERE account_id = 1'"}},
             False)):
        payload = {"hook_event_name": event, "cwd": str(club),
                   "session_id": "w3-4-lazy", **tool}
        code = f"""
import sys
sys.path.insert(0, {SRC!r})
from truequery.cli import main
main(["hook", "--harness", "claude"])
print("MODULES", sorted(m for m in sys.modules if m.startswith("truequery.measure")
                        or m in ("truequery.facts", "truequery.factstool")),
      file=sys.stderr)
"""
        proc = subprocess.run([sys.executable, "-c", code], cwd=club, timeout=60,
                              input=json.dumps(payload), capture_output=True,
                              text=True)
        line = proc.stderr.strip().splitlines()[-1]
        assert line == ("MODULES ['truequery.facts']" if loaded else "MODULES []"), \
            proc.stderr


# -- COUNT(*) over a LEFT JOIN on a key -------------------------------------------------

COUNT_STAR = ("SELECT COUNT(CASE WHEN c.label = 'Blue' THEN 1 END) * 100.0 / "
              "COUNT(*) AS blue_share\n"
              "FROM heroes h LEFT JOIN colours c ON c.id = h.colour_id\n")


def colour_project(root: Path, *, primary_key: bool) -> Path:
    root.mkdir(parents=True)
    con = sqlite3.connect(root / "heroes.sqlite")
    pk = " PRIMARY KEY" if primary_key else ""
    con.execute(f"CREATE TABLE colours (id INTEGER{pk}, label TEXT)")
    con.execute("CREATE TABLE heroes (id INTEGER, colour_id INTEGER, name TEXT)")
    con.executemany("INSERT INTO colours VALUES (?, ?)",
                    [(i, ("Blue", "Red", "Green")[i % 3]) for i in range(1, 31)])
    con.executemany("INSERT INTO heroes VALUES (?, ?, ?)",
                    [(i, None if i % 9 == 0 else 1 + i % 35, f"h{i}")
                     for i in range(1, 121)])
    con.commit()
    con.close()
    (root / "DATA.md").write_text(
        "# Data\n\n```tq-config\ndefault_connection: club\nconnections:\n"
        "  club: {kind: sqlite, path: heroes.sqlite}\n```\n", encoding="utf-8")
    (root / "share.sql").write_text(COUNT_STAR, encoding="utf-8")
    return root


def test_detect_still_flags_count_star_without_data(tmp_path, isolated_home):
    root = colour_project(tmp_path / "h", primary_key=True)
    code, out, _ = run(root, "detect", "share.sql")
    assert code == 1 and "sql/count-star-after-left-join" in out


def test_verify_replaces_count_star_on_the_databases_key(tmp_path, isolated_home):
    root = colour_project(tmp_path / "h", primary_key=True)
    code, out, _ = run(root, "verify", "--query", "share.sql")
    assert code == 0, out
    assert "[sql/count-star-after-left-join]" not in out
    assert ("COUNT(*) counts each row once: checked on the data, the LEFT JOIN of "
            "colours keeps one row per heroes row") in out
    code, doc = verify(root, "share.sql")
    assert not [f for f in doc["static_findings"]
                if f["rule"] == "sql/count-star-after-left-join"]
    [passed] = [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]
    assert passed["status"] == "pass" and "key_source" not in passed["metrics"]


def test_verify_replaces_count_star_with_or_without_a_measured_key(tmp_path, isolated_home):
    """Fix round 4: the data decides COUNT(*), so a measured key changes
    nothing: the same pass before and after measuring, naming no key."""
    root = colour_project(tmp_path / "h", primary_key=False)
    code, before = verify(root, "share.sql")
    measure(root)
    code2, doc = verify(root, "share.sql")
    assert code == code2 == 0
    [a] = [c for c in before["result_checks"] if c["rule"] == RC.COUNT_STAR]
    [passed] = [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]
    assert a["why"] == passed["why"] and passed["status"] == "pass"
    assert "measured" not in passed["why"] and "key_source" not in passed["metrics"]


def test_count_star_stays_when_the_measured_key_repeats_now(tmp_path, isolated_home):
    root = colour_project(tmp_path / "h", primary_key=False)
    measure(root)
    con = sqlite3.connect(root / "heroes.sqlite")
    con.execute("INSERT INTO colours VALUES (4, 'Blue again')")
    con.commit()
    con.close()
    code, doc = verify(root, "share.sql")
    assert code == 1
    assert [f["rule"] for f in doc["static_findings"]] == [
        "sql/count-star-after-left-join"]


def test_count_star_stays_when_the_join_is_not_on_the_key(tmp_path, isolated_home):
    root = colour_project(tmp_path / "h", primary_key=True)
    (root / "share.sql").write_text(
        "SELECT COUNT(*) AS n FROM heroes h "
        "LEFT JOIN colours c ON c.label = h.name\n", encoding="utf-8")
    code, doc = verify(root, "share.sql")
    assert code == 1
    assert not [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]


def test_count_star_over_a_right_join_reads_its_left_side(tmp_path, isolated_home):
    """Since W3-3 a RIGHT JOIN's nullable side is its left item: here
    colours, joined on its key, so heroes are counted once each (fix round
    3; before the rebase this test said a RIGHT JOIN is never settled)."""
    root = colour_project(tmp_path / "h", primary_key=True)
    (root / "share.sql").write_text(
        "SELECT COUNT(*) AS n FROM colours c "
        "RIGHT JOIN heroes h ON c.id = h.colour_id\n", encoding="utf-8")
    code, doc = verify(root, "share.sql")
    [line] = [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]
    assert line["status"] == "pass" and "the RIGHT JOIN of colours keeps one row per heroes row" in line["why"]
    assert code == 0


def test_cli_module_still_imports():
    assert callable(cli.main)


# -- an average within one row of the table ------------------------------------------

AVG_PER_ACCOUNT = ("SELECT a.account_id, AVG(a.credit) AS credit, COUNT(o.order_id) AS n\n"
                   "FROM accounts a JOIN orders o ON o.account_id = a.account_id\n"
                   "GROUP BY a.account_id\n")


def test_a_reconfirmed_measured_key_settles_an_average_within_its_group(club):
    """Grouped by the key, each group is one accounts row: AVG over its
    repeats is that row's value. A measured key re-confirmed now proves it,
    as the database's own key does."""
    (club / "q" / "avg.sql").write_text(AVG_PER_ACCOUNT, encoding="utf-8")
    code, doc = verify(club, "q/avg.sql")
    acc = [c for c in fanout(doc) if c["metrics"].get("table") == "accounts"]
    assert [c["status"] for c in acc] == ["pass"], acc
    assert acc[0]["metrics"]["avg_within_key"] is True
    assert acc[0]["metrics"]["key_source"] == "measured"
    assert acc[0]["metrics"]["reconfirmed"] is True
    assert "re-confirmed now over 60 rows" in acc[0]["why"]
    assert code == 0


def test_a_key_that_doesnt_hold_now_settles_no_average(club):
    (club / "q" / "avg.sql").write_text(AVG_PER_ACCOUNT, encoding="utf-8")
    change(club, "INSERT INTO accounts VALUES (1, 'north', 99)")
    code, doc = verify(club, "q/avg.sql")
    acc = [c for c in fanout(doc) if c["metrics"].get("table") == "accounts"]
    assert [c["status"] for c in acc] == ["not_verified"], acc
    # The second account 1 really repeats its orders, and orders' own key
    # still holds: that one is a finding.
    [orders] = [c for c in fanout(doc) if c["metrics"].get("table") == "orders"]
    assert orders["status"] == "fail" and code == 1


def test_count_star_rests_on_no_key(tmp_path, isolated_home):
    """A dbt tier gives colours two keys, (label) first by name. Fix round
    4: neither is used; the pass comes from the two counts on the data."""
    import time as _time
    from truequery import adapters
    root = colour_project(tmp_path / "h", primary_key=False)
    cfg = P.load_config(str(root))
    adapter = adapters.connect(str(root), "club", cfg["connections"])
    try:
        runner = RC.Runner(adapter, "sqlite", 100, 5_000, _time.monotonic())
        keys = RC.KeyIndex({}, [(RC.DBT, {"colours": [["label"], ["id"]]})])
        [passed] = RC.check_count_star(COUNT_STAR, runner, keys, "share.sql", "club")
    finally:
        adapter.close()
    assert passed.status == "pass"
    assert "key" not in passed.metrics and "key_source" not in passed.metrics
    assert passed.metrics["kept_rows"] == passed.metrics["joined_rows"]
    assert "checked on the data" in passed.why
