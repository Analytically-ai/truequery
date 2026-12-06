# Evidence and limits

This page says what we've measured, how we measured it, and what we haven't checked yet. It follows the same rule as
the receipt: a pass never claims more than was verified.

## On vague requests, no silent mistakes

**On vague, real-world requests, TrueQuery made no silent mistakes. Plain
Claude Code made three.** Same model (Claude Opus 5.5), same 10 requests,
typed the way a busy engineer would, graded blind against answers fixed in
advance. With TrueQuery, every build also shipped tests and a contract, for
about 20% more tokens.

The requests were things like "how much money did we make last month?",
"build a daily refunds table" and "can you review the marts before I merge",
asked of a demo shop and a real bank dataset, both with real traps. Both arms
got the same prompt text. The scoring rules were written before any run, and
the answers were graded with the arm hidden.

| | Plain Claude Code | With TrueQuery |
|---|---|---|
| Silently wrong answers | 3 | **0** |
| Builds with tests and a contract | 0 of 1 | **1 of 1** |
| Cost for the 10 tasks | $2.59 | $3.08 (+19%) |

**The three mistakes:**
- a monthly revenue figure that put orders in the wrong month, because the
  warehouse build cuts days in Los Angeles time while the house rule says UTC;
- two answers that reported Czech crowns as dollars, because the data
  dictionary says USD.

**Why TrueQuery avoided them:** `/truequery init` found the time-zone problem
and asked about the currency once, then recorded both in `DATA.md`. Every later request used them. A plain agent
rediscovers the data from scratch each time, and sometimes misses.

**Reviews:** in `/truequery review`, TrueQuery found about 16 of the 18 known
issues in the demo shop's marts, close to what plain Claude Code found. It also quotes
the checker's receipt, checks the code against every house definition, and
labels each finding "confirmed in data" or "by reading".

Everything is published in
[benchmarks/messy-requests](benchmarks/messy-requests/): the rubric, every
answer with the arm hidden, the key, the definitions the TrueQuery arm started
from, and the runner.

**Caveats:**
- One run per task; repeated runs are next.
- The TrueQuery arm started from the definitions of one `/truequery init`
  session per project, which is how the product is meant to be used.
- We built the benchmark and graded it ourselves; it hasn't been
  independently replicated.

## Where it fits

On precisely worded questions, Claude is already accurate, and TrueQuery adds
little there beyond the receipt. Its value is in vague, everyday requests,
where your definitions and the data's traps decide whether the number is
right.

## Checking query results: false alarms and the cost of the self-correction loop

`truequery verify --query` runs the agent's query, then small read-only
queries of its own, and the agent fixes what they find. We measured two
things: how often the checks are wrong, and what the loop costs.

**False alarms: 0 in 30 live runs and 46 replayed answers.** Claude Code
(Sonnet) answered 30 BIRD dev questions on SQLite with the plugin's 0.3.1
answer checks. In one run the checks found something, and they were
right: the query filtered and sorted on a column that is NULL in every
row, so it returned nothing. Separately, the 46 correct answers from an earlier
run of the same 30 questions were replayed through `verify --query` with
no finding.

**The checks themselves add almost no time.** We replayed 59 saved
answers through `verify --query` on SQLite, 0.3.0 and 0.3.1 back to back,
twice. A 60th stops at the 15 s time cap on both versions.

| | 0.3.0 | 0.3.1 |
|---|---|---|
| Time per verify, median | 412 / 406 ms | 413 / 414 ms |
| Extra queries per verify, median (max) | 0 (1) | 5 (13) |
| Time in the extra queries, median (max) | | 1.0 ms (352–364 ms) |

The checks run at most 40 extra queries per verify, inside the query's
time cap; no answer came near that budget.

**The loop costs the agent turns.** After an edit, the end-of-turn hook
asks the agent to run `verify --query`, and the agent runs it itself. In
the 29 live runs where nothing was found, that cost about 22% more per
run than plain Claude Code on the same questions ($0.079 against
$0.065), 1.6 more turns, and about 1.8 times the tokens (mostly cached
input). On SQLite and DuckDB the hook now runs the checks itself instead
(see "Result checks run by the hook" below).

**Caveats:**
- One run per question, one model (Sonnet), one database engine (SQLite).
- BIRD's questions come with hints that give the definitions, and its data
  is mostly clean, so the checks rarely have anything to find there.
- We built the harness and labelled the findings ourselves; the
  transcripts aren't published.

## Result checks run by the hook (on by default)

The hook runs the result checks itself (setting `hook_result_checks`):
after the agent runs a query with `sqlite3` or `duckdb`, and at the end
of the turn on a `.sql` file that wasn't checked. It speaks only when a
check finds something. We measured three things before making it the
default: false alarms, cost, and whether anything the old end-of-turn
nudge covered could slip through.

**False alarms: 0 in 90 live sessions.** Claude Code (Sonnet) answered
30 BIRD dev questions on SQLite, 3 runs each, with the setting on. The
hook reported 8 findings that claim a query is wrong, in 4 sessions.
Two labellers, one of them blind, checked each against the data: all 8
are true. Seven are on one question whose column is NULL in all 72
rows. One is a cross-check total that covered no rows; there zero was
the right answer, and the agent checked why and said so. Separately, it
reported 3 advisories in 2 sessions (`sql/case-without-else-in-aggregate`),
which ask for a practice rather than claim the query is wrong.

**Replayed: 0 false alarms in 390 earlier sessions, after fixing two.**
We also replayed every query and file from 390 earlier sessions through
the hook with the setting on: the same 30 questions with and without
TrueQuery, and 120 runs on tasks of our own (72 with a planted mistake,
48 without). Replay means no new model calls. These sessions aren't
independent of the build: an earlier build raised two false alarms in
them (a value in an `IN` list, and a never-filled column the query only
passed through), and we fixed both before this replay. The hook
reported 27 findings, and both labellers found all 27 true. It also
reported 16 advisories.

**It costs less than asking the agent to run the checks.** A paired
test on 2026-12-04, on an earlier build of the same feature (`40d518d`):
Claude Code (Sonnet), the same 30 questions on SQLite, three ways, 3
runs each, 270 sessions in one random order on one day. Plain Claude
Code cost $0.0649 per question. TrueQuery with the end-of-turn nudge
cost 19.3% more ($0.0775). With the hook running the checks it cost
7.1% more ($0.0695). The hook's saving over the nudge, by a paired
bootstrap over the 30 questions: $0.0079 per question, 95% interval
$0.0059 to $0.0100. With the hook, the agent ran `verify --query`
itself in 3 of 90 runs; with the nudge, in 90 of 90.

**Nothing the nudge covered goes unchecked.** A test
(`tests/test_hook_stop_guarantee.py`) runs 25 situations with the
setting off and on: clean files, findings, write queries, several
statements, parse errors, empty and Jinja files, the time cap, the
query budget, a failed check query, a missing DuckDB, a Postgres default
connection, and files changed after a check. In each, every `.sql` file
the old nudge named is either fully checked by the hook or still named
at the end of the turn.

**Caveats:**
- One model (Sonnet), one engine (SQLite), BIRD dev questions. Their
  hints give the definitions and the data is mostly clean, so the checks
  rarely have anything to find. These runs show the setting is quiet
  when it should be; they don't measure how often it catches a wrong
  answer.
- In two tests where we planted mistakes in drafts and in the data, the
  agent found almost every one itself before any check ran. Only one
  planted mistake reached a check (a column NULL in every row), and both
  ways of running the checks caught it every time. So these tests say
  little about catches.
- The hook doesn't check yet a shell string that holds several
  statements (`sqlite3 db "SELECT …; SELECT …"`), which is how agents
  often look at data, or dot-commands other than `.read`. It checks a `.sql` file or a single inline statement, within
  the time and query caps; at the end of the turn it checks touched
  `.sql` files against the default connection, and asks for `verify
  --query` on any it couldn't check.
- SQLite only. DuckDB is checked the same way where DuckDB is installed
  with the checker, but we didn't measure it; the plugin's own hook
  doesn't install DuckDB.
- We built the harness and labelled the findings ourselves; the
  transcripts aren't published.

## Declared checks: model-free catch tests

Two tests, each pre-registered before it ran, check what the declared
checks catch when the mistake is there. No model is involved: we
planted the mistakes in queries on a generated SQLite shop and ran
`truequery verify --query` and the hook on each, with no flags (the
hook got a dataset file as a file, and a metric query inline).

**Contracts and `metrics/`** (600 orders, 3 statuses; four contracts
and three metrics):
- 4 of 4 duplicate-key mistakes caught by the grain check: a dataset
  file that joins its items or a status history, or groups by one
  column too many.
- 6 of 7 wrong totals in a column named after a metric: 5 by the metric
  check (no status filter, an extra status, a count with no filter, a
  grouped total with no filter, a fan-out that the fan-out check also
  caught), 1 by the value checks (a misspelled status).
- Missed: `status <> 'cancelled'`. The metric check compares only a
  slice made of `=`, `IN`, ranges and `BETWEEN`; `<>` and `NOT IN` are
  left out, and the receipt says the comparison wasn't made.
- 0 of 10 correct versions flagged: the grain link applied and passed on
  the 4 dataset files, the metric link on the 5 metric queries (`ROUND`
  and `COALESCE(…, 0)` included), and a column named `total` linked
  nothing, as intended.

**`reconciles_with`** (600 orders, 45 customers, a payments table, a
ledger):
- 9 of 9 planted mismatches caught, each by the entry it broke: keys
  missing (`equal`, `superset_of`), extra keys (`equal`, `subset_of`),
  totals outside a declared tolerance (16.75 and 9,447.25 over an
  `abs` of 1.0), a total that differs with no tolerance declared, and two
  correct queries checked against a relation declared in the wrong
  direction.
- 0 of 6 correct versions flagged, among them a total 0.50 from the
  ledger's with an `abs` of 1.0: inside the tolerance, so it passed.
- Each finding names its entry, the direction and the contract it was
  declared in.

**Caveats:** planted mistakes on generated data, checked by the checker
alone. These tests show what the declared checks catch when the owner
has declared the facts and the mistake is present. They don't show how
often agents make these mistakes or how often projects declare them.
Amounts in the second test are multiples of 0.25, so the order of
summation can't change a total.

## Earlier results

- **Builds.** In an internal comparison on 8 build tasks, runs with TrueQuery
  shipped tests, a contract and recorded decisions in 7 of 8, against 0 of 8
  without it. We graded these ourselves.
- **Tokens.** In one hands-on test, a single pass used about 2.6 times the
  tokens, but reaching merge-ready work took about 260k tokens with TrueQuery
  against about 454k without, because fewer rounds of fixes were needed. Across
  the benchmark above, the difference was +19%.
- **Checker precision on real code.** We ran the checker over 10 public
  repositories: dbt projects (jaffle-shop, jaffle-shop-classic,
  dbt-project-evaluator, dbt-artifacts, and a BigQuery warehouse from
  cal-itp), Mattermost's PostgreSQL migrations, MediaWiki, the PostgreSQL
  regression suite, SQLMesh's examples and the Spider text-to-SQL dev set. We
  labelled every finding by hand. Checks that misfired were fixed or switched
  off by default. 20 of the 41 checks are on by default and the other 21 wait
  until they prove precise, including the ones that read contracts, which
  haven't been measured on real projects yet.
- **SQL inside Python.** We ran the checker over 12 public Python projects
  that run SQL from code: Apache Superset, PostHog, Zulip, Redash, Datasette,
  Frappe, Feast, Mage, beets, Databricks Labs' UCX, Apache Airflow's
  provider DAGs and a Streamlit app. It found 5,642 queries and checked 76%
  of them; the rest are built at run time or don't parse, and the receipt
  lists them as not checked. We labelled all 279 findings by hand, and all
  were accurate: the 6 false alarms of the first run, from three rules,
  are fixed. The findings were fragile patterns in working code, mostly
  `INSERT`s without a column list and deliberate whole-table deletes, not
  bugs in shipped code.
- **pandas.** We ran the 7 pandas checks over 13 public projects with real
  pandas pipelines: PUDL, Google's COVID-19 Open Data, Our World in Data's
  COVID-19 scripts and ETL steps, PyPSA-Eur, freqtrade, Qlib, yfinance,
  Dagster's Hooli demo, Data Commons import scripts, nfl_data_py, Apache
  Superset and Mage. They read 1,088 Python files that import pandas. We
  labelled all 572 findings by hand: 2 real bugs (a fill that lands on a
  copy, and a merge that repeats every row once per date), 518 hazards and
  52 false alarms. 45 of the false alarms are `merge` without
  `validate=` where the other side is unique by construction, and that
  check is off by default; so is `groupby` without `dropna=`, which fired
  327 times, almost always on keys that can't be seen to be missing. The 5
  checks on by default found 25, with 1 false alarm. A write to the row of
  an `iterrows()` loop never appeared in this corpus, so that check is not
  yet measured on real code. Re-running the SQL-in-Python projects moved
  none of their SQL findings and added 10 pandas findings, all hazards.
- **Tests.** Over 2,100 automated tests run on Linux and Windows with
  Python 3.11 to 3.14, and on macOS with 3.11 and 3.14, including the plugin's own scripts end to end. 29
  practices in the standard carry an executable proof that runs on every
  change (22 on DuckDB, 7 in pandas). Snowflake and Redshift syntax (QUALIFY, FLATTEN, IFF,
  DISTKEY and SORTKEY, DELETE USING) has its own tests, contributed from
  outside the team. SQLite syntax (INSERT OR REPLACE, strftime,
  AUTOINCREMENT) has its own tests too.
- **Never a false "clean".** A file the checker can't parse, can't decode or
  that is over the 10 MB limit is listed as not checked, never as clean.
  So is a statement the parser can read only as an opaque command when no
  check can look inside it (a `CREATE RULE`, a `CREATE TABLE` with syntax
  it doesn't support). When the opaque command wraps a query (`EXPLAIN …`,
  `PREPARE … AS …`, `DECLARE … CURSOR FOR …`, `CREATE TABLE`/`VIEW … AS
  …`), the query inside is checked instead, at its own line and column.
  So are the statements in a SQL function or procedure body. A body in
  procedural code (PL/pgSQL, a `BEGIN … END` block) is listed as not
  checked.

## Not checked yet

- **Codex.** Its hook config is included but not yet verified in a live
  Codex session ([#9](https://github.com/Analytically-ai/truequery/issues/9)).
  Claude Code and Muse Code are verified live with the plugin.
- **MCP clients other than Claude Code.** Claude Code is verified live
  with the MCP server alone ([MCP](mcp.md)). Cursor, VS Code with GitHub
  Copilot, Codex and Antigravity are in early access: their setup follows
  each client's documentation, but no live session has run in them yet.
- **Windows in a live session.** CI runs the plugin's scripts on Windows, but
  nobody has run TrueQuery in Claude Code on a real Windows machine yet
  ([#12](https://github.com/Analytically-ai/truequery/issues/12)).
- **Outside testers.** Testers outside the team are the next step.
- **Dialects.** Tested on real code in BigQuery, PostgreSQL and DuckDB, and on
  synthetic Snowflake, Redshift and SQLite workloads. Databricks and Spark,
  T-SQL, MySQL, Trino and the other dialects sqlglot supports are parsed,
  with less test coverage.
- **Procedural code.** The control flow of a PL/pgSQL function, a `DO`
  block, or a Snowflake Scripting or T-SQL `BEGIN … END` block isn't
  checked: the file is listed as not checked, with the reason. The
  statements inside it that parse on their own as SQL are still checked.
- **pandas beyond one file.** The pandas checks follow DataFrames a file
  builds or annotates itself. A DataFrame passed in without a
  `pd.DataFrame` annotation, or built in another module, isn't followed,
  and what a column means (money, units, time zones) needs contracts.
- **SQL built at run time in Python.** SQL strings written in a `.py` file
  are checked; SQL the program assembles while it runs (in a loop, returned
  by a function, imported from another module) isn't in the file to read.
  The receipt names those files, and they're never counted as clean.
- **Your warehouse.** The checker (`detect`, `review`) reads files only.
  `truequery verify` reads local data files and SQLite or DuckDB database
  files that a contract points to ([Checking your data](data.md)), and
  Postgres read-only ([Databases](databases.md)). BigQuery and Snowflake
  aren't supported yet, so on those the receipt says the data wasn't read.
- **The result checks on real projects.** `verify --query`, `--reconcile`
  and `--metric` (the `result/*` checks) are covered by automated tests and
  fixture databases with known traps, and their false alarms were measured
  on agent answers to BIRD questions on SQLite (above). They haven't been
  measured on real projects' databases or on Postgres yet. The checks a
  project declares (a contract's key, a metric, `reconciles_with`) were
  measured only on generated fixtures with planted mistakes (above): no
  recorded agent session wrote a file a contract declares.

## Help us fill the gaps

Found a false alarm or a miss? [Report it here](https://github.com/Analytically-ai/truequery/issues/new?template=false_alarm.yml).
It's the most useful feedback we can get. Testers: tell us what it
got wrong in [#8](https://github.com/Analytically-ai/truequery/issues/8).
