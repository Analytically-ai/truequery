# Changelog

## Unreleased

- **Public deterministic catch benchmark in `benchmarks/catch/`:** a blind
  set of 40 frozen cases (`20 planted`, `20 clean` across SQLite and DuckDB,
  frozen before any run with its published transcript and hashes in
  `benchmarks/catch/blind/README.md`) reported first and apart, plus a main
  set of 100 frozen SQL cases written by the TrueQuery team (`50 planted`,
  `50 clean` including tricky-but-correct controls) across SQLite, DuckDB,
  PostgreSQL, MySQL, and a static dbt sample project (and 16 non-blind Set B
  cases kept in the repo but excluded from public numbers). Includes
  per-domain rules (`RULES.md`), SHA-256 verification (`SHA256SUMS` plus every
  hash in `blind/README.md`), and a CLI runner (`benchmarks/catch/run.py`)
  that scores expected-rule catches, other findings, misses, quiet controls,
  false alarms, advisory notes (`AdvNotes`), TrueQuery `Not checked` notices,
  and CLI errors with no model calls. Nothing in the `truequery` package
  changed.
- **`truequery facts map`: every table once, look-alikes grouped.** An
  agent can see the near-copies, cut-down copies and tables that may hold
  the same thing side by side before it picks one, instead of one table at
  a time with `facts table`. Each table in no group is one line (rows,
  columns, key, links); each table in a group says how it differs from the
  one beside it (columns in both and only in one, columns that match on
  their values, the share of key values in both). Groups come from the same
  lists `facts table` shows, at most 8 tables each. Names and counts only,
  never a value; pages of at most 4,000 characters; it reads the stored
  facts and never connects, and keeps the map it worked out beside them
  (`map.json`) until the facts change. The MCP tool `truequery_facts` takes `question:
  "map"` (no `text`). The skill starts with it, and the `FACTS:` line of
  `truequery context` names it beside `facts search`. `facts table` and
  `facts search` give the same answers as before.
- File and connection names are quoted in every command TrueQuery
  suggests.
- The GitHub Action runs its Python steps isolated from the checked-out
  repository.
- TrueQuery's own `git` commands leave `core.fsmonitor` off.
- `truequery install` run from uv's cache (`uvx`, `uv run --with`) writes
  the hook as `uvx --quiet --from truequery==<version> truequery hook …`,
  not a path in the cache, so `uv cache prune` no longer stops the hooks.
  Run through the plugin's launcher, it writes nothing and says to install
  TrueQuery with `uv tool install` or pip first, or to use `uvx`: the
  launcher's environment is temporary, so the hooks it wrote never ran.
- Run again over a hook entry of its own with another command (a path
  that's gone, an older install), `truequery install` replaces it and
  says so; with the same command it says it's already installed and
  changes nothing. `truequery status` says when the program a TrueQuery
  hook entry runs doesn't exist.

## 0.5.1 (2026-12-31)

Launcher hardening, database errors shown with less of their text, a
stricter Postgres read-only check, and the checks planned for the next
release. dbt tests become declared facts, measured keys count in the
double-counting check, and a key a contract or dbt declares is checked
on the data before it clears a finding. Also: an offline demo (`uvx truequery
demo`), a smoke test kit, RIGHT and FULL joins read the right way round
in `sql/count-star-after-left-join`, and one packaging source for every
agent. Update the plugin to get the launcher changes: in Claude Code,
`claude plugin update truequery@analytically`; in Muse,
`muse plugins marketplace update analytically`, then
`muse plugins update truequery`.

- **Launcher hardening.** **What changed for you:**
  - The hooks first try to start offline from uv's cache, and go to the
    package index only when the cache doesn't have what they need (the
    first run, or an update with a new dependency).
  - When the plugin's checker can't start, the hook says so once a
    session, with the reason and how to fix it, and for the next 5
    minutes tries only the quick offline start.
  - The plugin doesn't use the Python of an activated virtual or conda
    environment. When there is no other Python 3.11 or newer, uv gets
    its own (once, from the network).
  - The project files TrueQuery reads whole (`DATA.md`, contracts,
    metrics, dbt YAML, SQL and Python files, the agent settings `install`
    changes, and the files in `.truequery/`) are read only when they are
    regular files of at most 10 MB; any other is treated as unreadable.
    dbt's `target/manifest.json` is read only when it is a regular file.
    Files in `.truequery/` are written only when they are regular files,
    and `init --from` reads only data files that are regular files.
  - A `.sql` file that is not a regular file (a pipe or a device) is
    listed under Not checked, so `review` exits 3 for it.
  - File, dataset and connection names are quoted in the commands
    TrueQuery suggests, and shown with control characters escaped in
    `verify --query` and `verify --reconcile` receipts and in `context`.
- **Database errors are shown with less of their text.** **What changed
  for you:**
  - Database error messages are scrubbed the same way on every database
    (DuckDB, SQLite, Postgres and MySQL). An error keeps the database's
    own wording, its code and the names your query wrote; anything else
    in it shows as `(…)`.
  - A Postgres server whose messages aren't in English gives the error
    code only.
- **The Postgres read-only check refuses more roles and functions.**
- **PIVOT is no longer run, in any part of a query.** Write one
  `SUM(CASE WHEN … END)` per value instead.
- **`truequery demo` (offline SQLite demo, no account):** run `uvx truequery demo`
  from any folder to build a small SQLite shop in a temporary folder, see
  `truequery verify --query` catch a planted join fan-out (`planted.sql`) and
  check its fixed twin (`fixed.sql`) with a receipt, then clean up automatically
  (or pass `--keep [DIR]` to keep the files). Nothing is written outside the
  demo folder and no network or optional extras are used.
- **A smoke test in `smoke/`:** a planted double count, its clean twin
  and one prompt to give any coding agent. `python smoke/run.py` builds a
  small SQLite shop and checks both drafts without a model; `python
  smoke/grade.py <folder>` grades an agent's session from what TrueQuery
  recorded in the folder, never from what the agent said. CI runs it on
  every job. Nothing in the `truequery` package changed.
- **`sql/count-star-after-left-join` reads RIGHT and FULL joins the right
  way round.** In `a RIGHT JOIN b`, `b` is the table kept whole and `a` the
  one that can be NULL. The check used to treat `b` as the NULL side, so a
  declared key on `b` hid a real miscount and the fix named the wrong
  table. Now a `COUNT(*)` after a `RIGHT JOIN` is quiet only when `a` is one
  table or subquery that matches each row of `b` once: joined on its own
  declared key, or built to have one row per joined value (`GROUP BY`,
  `DISTINCT`, `LIMIT 1`), as a `LEFT JOIN`'s other side already could be.
  After a `FULL JOIN`, both sides must match once. The fix names the table
  that can be NULL. **What changed for you:** a `RIGHT JOIN` or `FULL JOIN`
  query that passed can now have this finding (exit 1), and one whose NULL
  side matches once no longer does (a `FULL JOIN` of two grouped subqueries
  on their key, for one). A `RIGHT JOIN` whose left side is several tables
  is a finding even when they are all lookups. `LEFT JOIN` queries get the
  same findings as before; when one of several outer joins is a lookup on
  its declared key, the fix now names the other one.
- **One packaging source for every agent.** `python tools/build_packages.py`
  builds TrueQuery's package for each agent from `packaging/` (the
  manifest, the MCP server, the hooks) and the skill: the Claude Code and
  Muse Code plugin in `plugin/` (unchanged, byte for byte), and new
  packages in `packages/codex/`, `packages/cortex/` and
  `packages/antigravity/`, which run the
  engine from PyPI pinned to their version. They aren't installable from
  this repo yet; the install pages come with those agents' items. `--check`
  fails, listing the files, when a committed package differs from a fresh
  build; the new `packages` CI job runs it. Nothing changes for users.
- **dbt tests become declared facts.** TrueQuery reads a dbt project's
  `target/manifest.json` (manifest v10 or later; never runs dbt). Its
  `unique`, `not_null`, `relationships`, `accepted_values` and
  `dbt_utils.unique_combination_of_columns` tests on models, seeds,
  snapshots and sources become keys, not-null columns, links and allowed
  values, marked as declared by the project. New command
  `truequery dbt facts` lists every test with its fact or the reason it
  gives none (disabled, warn only, a `where:` filter, a singular test, and
  more). `truequery facts table NAME` shows them beside the measured facts.
  See `docs/dbt.md`.

  **What changed for you:** in a dbt project with a manifest,
  `verify --query` and the hook's result checks take a table's key from
  the manifest when no confirmed contract names that table and the
  database declares none, and only when the name the query writes resolves
  on the connection to the table the test is on. So `result/join-fanout`
  can now find a double count (exit 1) where it said "no confirmed key"
  before. `verify --query` and a hook finding name the keys taken from the
  manifest, and say when the manifest is out of date (a project file newer
  than it, or one it lists gone); `key_source` in `--json` and the evidence
  says where each key came from. `--dbt-manifest PATH` gives the file. The checker also
  adds the manifest's keys to those it reads from schema YAML.

  Also: the double-counting fix text now quotes a key column whose name
  isn't plain lower case (`o."OrderID"`, `b."Order ID"`), with or
  without dbt; the database's own primary key is used before a dbt test's.
  When a contract, the database or the manifest gives a table several keys,
  the double-counting check takes the one the query's `COUNT` counts (else
  one its `GROUP BY` holds), not the first by name, and names it.
- **Measured keys count in the double-counting check.** After `truequery
  init --from-db --measure`, `result/join-fanout` can use a table's measured
  key when no contract, the database or a dbt test gives it one. Before each
  use, one counting query checks that the key still holds; when it doesn't,
  or that query can't run within the checks' query budget, the check is a
  warning saying the key wasn't re-confirmed (exit code unchanged). The
  finding and the receipt's new `Keys used` line say when the key was
  measured and over how many rows. Only the facts file is read, and no value
  from it; the hook reads it only for a table nothing else gives a key.
  The catalog reads that tell which table a name is, for a dbt or measured
  key, now count in the checks' budget of extra queries and are listed in
  the evidence's `queries`.

  **What changed for you:** on SQLite and MySQL databases with measured
  facts, `verify --query` and the hook can now find a double count (exit 1)
  where they said "no confirmed key". At the end of a turn, a measured key
  that doesn't hold now gets its own message.

  **What changed for you, contract and dbt keys:** a key a contract or a
  dbt test declares still finds a double count as declared, but it clears
  one only after one counting query checks it on the data, inside the
  checks' query budget. That covers an `AVG` grouped by the key (a
  contract's or dbt test's key now settles it, where before only the
  database's own key did), a `COUNT` of joined rows grouped by the key or
  with one row picked. A key that doesn't
  hold clears nothing and the line says so; a check that can't run is a
  warning that the key wasn't re-confirmed (exit code unchanged). An `AVG`
  grouped by a contract key that repeats in the data was a finding before;
  it still is, now saying the key doesn't hold. The same holds for
  `sql/group-by-bare-column` when a declared key in the `GROUP BY` keeps it
  quiet: `verify --query` and the hook's result checks check the key first,
  so a contract or dbt key that repeats now gives the finding (exit 1)
  there. `sql/count-star-after-left-join` isn't checked on the data
  (below). Offline, `detect` and `review` still trust the key and add one
  line: "cleared by a declared key, not checked against the data."
  `review` leaves that line out for a file whose current text a check on
  the data settled with the same declared keys.

  **What changed for you, a `COUNT` of joined rows with a contract or dbt
  key:** when the checks' query budget runs out before that key's check,
  the double-counting finding becomes a warning that the key wasn't
  re-confirmed (exit 0), where before it stayed a finding (exit 1).

  **What changed for you, `COUNT(*)` over an outer join:** in `verify
  --query` and the hook, `sql/count-star-after-left-join` stays the static
  rule, as in `detect`: a key in the database or a measured key doesn't
  change it, and a contract's or dbt test's key keeps it quiet as before.
  When only such a key keeps it quiet, `verify --query` now prints the
  offline line too ("cleared by a declared key, not checked against the
  data") and the same words as a warning that names the table and its key
  columns and says to check them in the data or ask the user (exit code
  unchanged); `--json` lists it under `declared_clears` and `warnings`, and
  MCP's first line says there is a warning. The hook says that warning at
  the end of the turn, once per file text, without blocking.

  Also: a `COUNT` of joined rows grouped by another key of the table than
  the one it counts passes, as grouping by the counted key does. A
  measured key whose values repeat now tells the agent to tell the user,
  never to declare it in a contract; one whose check a cap stopped names
  the cap, not "measure again". When the budget runs out before a key can
  be looked up, the line says so instead of "no confirmed key".

## 0.5.0 (2026-12-21)

Facts about a database, measured, for an agent to ask before it writes
SQL, and a double-counting check that looks inside the query.
`truequery init --from-db NAME --measure` (SQLite and MySQL) reads the
tables and works out what the database doesn't declare: keys, links
between tables with how many rows each side has per value, near-copies
and look-alike tables. `truequery facts` and one new MCP tool,
`truequery_facts`, answer from those facts without connecting to the
database. `result/join-fanout` now checks window totals and the totals in
CTEs, derived tables and set-operation branches. Also fixed: a crash on
Windows when the output held a letter its encoding lacks.

**What changed for you:**
1. **`result/join-fanout` checks more queries,** so a query that passed
   before can now have a finding (exit 1): one with a window function, a
   CTE, a derived table or a `UNION`, `INTERSECT` or `EXCEPT` was skipped,
   or only its main `SELECT` was checked. What it still can't check is
   named under "Not checked".
2. **`sql/accidental-cross-join` is quiet on one-row totals put side by
   side** (`FROM m, i` where both are a CTE with `COUNT(*)` and no
   `GROUP BY`). It still fires when a total adds up the repeated value.
3. **`verify --schema` on SQLite sees generated columns.** A contract that
   matched its table before can now fail with "column … is in the table but
   not in the contract". Add the column to the contract.
4. **Ctrl-C on a running SQLite or MySQL query** prints "stopped" and exits
   130. On SQLite it was reported as a failed query.
5. **On Windows, a letter the output's encoding lacks** is printed as its
   number (`\u8868`), and the exit code is the real one. It ended the
   command with a traceback and exit 1, the code for findings.
6. **Measured facts are kept only when you run `--measure`,** in
   `~/.cache/truequery/facts/`, readable only by you. Short value lists and
   the first and last date of date columns are values from your data and are
   stored by default (never for columns that look personal or are marked
   `pii`). `--no-values`, or `facts_values: false` in your own config, keeps
   none. `truequery facts forget` removes them.
7. **The MCP server has nine tools.** A config printed by an earlier
   `--print-config` keeps working; print it again to pin `truequery==0.5.0`.

- **No more crash on letters the terminal's encoding doesn't have.** On
  Windows, where piped output often uses an older encoding, a table name or
  a value such as `表` ended `verify --query`, `review`, `detect` or
  `init --from-db` with a Python traceback and exit 1, the code for findings. The letter is
  printed as `\u8868` now, and the exit code is the real one. Set
  `PYTHONUTF8=1` to see the letter itself.
- **`result/join-fanout` checks window functions.** A query with
  `ROW_NUMBER`, `RANK`, `LAG` or another ranking or navigation function
  used to be skipped whole ("it uses window functions"). Those add nothing
  up, so they no longer stop the check. `SUM`, `AVG` or `COUNT` used as a
  window over a whole partition (`AVG(i.mem) OVER (PARTITION BY m.status)`,
  or `OVER ()`) is now checked like a grouped aggregate, with the partition
  as the group: a join that repeats a table's rows inside a partition is a
  finding that says it is a window. Not checked, and named under "Not
  checked": a running or framed window aggregate (`ORDER BY` or a frame in
  `OVER`), and a window aggregate in a query that also groups, which adds
  up group rows, not table rows. The grouped aggregates beside it are
  checked as before. A `COUNT` of a table's key in a window partitioned by
  that key counts the joined rows, as it does with `GROUP BY` that key.
  `STDDEV`, `VARIANCE` and their `_SAMP`/`_POP` forms (MySQL's `STD`,
  T-SQL's `STDEV`, `STDEVP`, `VAR`, `VARP`) are now measured like `AVG`,
  grouped or as a window: repeated rows weight them the same way.
  An `AVG` over a table whose database key (primary or unique, not only
  a contract's) is in the `GROUP BY` or `PARTITION BY` now passes, grouped
  or as a window: each group holds one of its rows, so the repeats all
  carry the same value (`SUM` there is still a finding, and so is
  `STDDEV_SAMP`: one row gives NULL, its repeats 0).
  A window beside a function TrueQuery doesn't know isn't measured (the
  function may be an aggregate).
- **`result/join-fanout` checks aggregates in CTEs, derived tables and
  set-operation branches.** Before, it looked only at the main `SELECT`:
  an aggregate in a CTE whose outer query only joins or lists its results
  said "no aggregate in the SELECT list", and any `UNION`, `INTERSECT` or
  `EXCEPT` skipped the whole query. Now each `SELECT` with both a join
  and an aggregate is checked on its own: the main query first, then each
  CTE, derived table and branch in the order they are written, at most 4
  per query (the rest are named under "Not checked", the first 3 by name).
  Its line names it ("orders rows repeat after the join in the CTE `st`:
  …"), and `--json` has it as `scope` on every fan-out line ("the main
  query" for the main one). A CTE, derived table or branch is measured
  only when one of its totals reaches the answer over all of its rows;
  otherwise it is named as not checked: "the outer query keeps only some
  of its rows" (a `WHERE`, `HAVING`, `QUALIFY`, `LIMIT`, `OFFSET` or
  `DISTINCT ON` in a `SELECT` on the way out, unless it reads only the
  totals and the totals are in the output (`SELECT id, s … WHERE s > 100`
  and `SELECT id, s … ORDER BY s DESC LIMIT 1` stay measured; such a
  condition keeps the check on even when it happens to keep only groups
  without repeats); a
  join of it on anything but equalities of its group columns; an inner
  join to a filtered side, such as `JOIN vip ON vip.id = pu.id` with `vip`
  a CTE with a `WHERE`, unless it is the preserved side of an outer join;
  `INTERSECT` or `EXCEPT`), or "its total isn't used in the answer" (an
  unused CTE, or a total nobody reads). So `WITH pu AS (… GROUP BY u.id) SELECT s FROM pu
  WHERE id = 3` is not a finding, though `pu` repeats rows for other
  users. Also named as not checked: one that reads a column of an outer
  query, a `LATERAL` subquery (or `APPLY`), one that reads a CTE defined
  after it (SQLite reads that CTE; other databases read a table of that
  name) or a name that is a CTE elsewhere in the query. A query whose
  `WITH` is `RECURSIVE` isn't checked at all (one line says so). The
  CTEs it reads are carried into its counting query. `GROUP BY ALL` is
  read as the `SELECT` list's other columns (before, the whole query was
  one group, a false alarm); `ROLLUP`, `CUBE` and `GROUPING SETS` are
  named as not checked. A window that partitions by a name from its own
  `SELECT` list is named as not checked, not a database error. The 40-query budget
  and the time cap are shared by the whole query; the CTEs, derived tables
  and branches run last, after the checks on the final result, so they
  can't use up the budget first. The empty-result, all-NULL, value and
  NULL-input checks are about the final result and stay on the main query.
- **`sql/accidental-cross-join` is quiet when a side is at most one row
  and nothing adds it up.** `WITH m AS (SELECT COUNT(*) c FROM a WHERE …),
  i AS (SELECT COUNT(*) c, AVG(x) v FROM b WHERE …) SELECT m.c, i.c, i.v
  FROM m, i` puts two totals side by side, and pairing with one row
  repeats nothing. The rule is now quiet when both sides are at most one
  row, or when one side is and no additive aggregate of that `SELECT`
  adds up the one-row side's value on its own. It still fires on `SUM`,
  `COUNT` of a column, SQLite's `TOTAL`, `GROUP_CONCAT`, `STRING_AGG`,
  `LISTAGG` or `ARRAY_AGG` whose argument reads the one-row side and no
  column of the other side, as in `SELECT SUM(m.c) FROM m, orders`, and
  says so: "m is at most one row, but it has no join predicate: its value
  is repeated once per row of orders, and SUM(m.c) adds up every copy",
  with the fix to aggregate orders first. Quiet: `SELECT o.*, m.c FROM
  orders o, m`, `COUNT(*)`, `AVG`, `MIN`, `MAX`, `STDDEV` or `VARIANCE` of
  the one-row side (one repeated value gives that value), a `DISTINCT`
  aggregate, and an aggregate that also reads the other side
  (`SUM(o.amount * m.fx)` counts each order once). A known limit of that:
  `SUM(CASE WHEN o.status = 'paid' THEN m.c END) FROM orders o, m` is
  quiet, though it adds `m.c` once per paid order. When the one-row side
  is a `*` and an unqualified column can't be placed, the rule fires with
  its general message, not "its value is repeated". A side is at most one row, from the SQL
  alone, when it is a CTE or derived table whose `SELECT` has aggregates and no
  `GROUP BY` (and no window or set-returning function in its `SELECT`
  list), one with `LIMIT 1` or `LIMIT 0` (`TOP 1`, `FETCH FIRST 1 ROW
  ONLY`), a `SELECT` with no `FROM`, or a CTE that only joins such sides.
  Still flagged: a CTE with a `GROUP BY`, plain tables on both sides, any
  CTE of a `WITH RECURSIVE`, a side with a function TrueQuery doesn't know
  in its `SELECT` list (it may return many rows), and, outside SQLite, a
  name inside a CTE that only a later CTE defines (a table there). An
  unqualified column in an aggregate counts as the one-row side's unless
  its column list shows otherwise, and as the other side's when it does. An explicit `CROSS JOIN` stays quiet,
  as before. Not seen: an outer query that adds up the repeated value
  through a derived table or CTE (`SELECT SUM(x.c) FROM (SELECT m.c FROM
  orders, m) x`). Past 50 levels of CTEs or derived tables (or on a
  `RecursionError`) the rule doesn't decide one row and fires as before;
  a long chain of CTEs is read once each, not once per reference.
- **A place for measured facts about a database, outside your project:**
  `~/.cache/truequery/facts/` (or under `$XDG_CACHE_HOME`), readable only
  by you, one folder per database. `truequery facts status` says what is
  stored (how much, from when, with values from the data or without, where)
  and `truequery facts forget --connection NAME` or `--all` removes it.
  Neither connects to a database. Connection strings and passwords are
  never stored, not even hashed. A cache folder inside the project is
  refused. The hooks and the checker never read it. `facts_values: false`
  in your own `~/.config/truequery/config.yaml` keeps values from your data
  out of it for every database, and hides the ones stored before. `DATA.md`
  can't set it, and the receipt names a change to it during an agent
  session.
- **`truequery init --from-db NAME --measure` finds what the database
  doesn't declare (SQLite and MySQL).** It reads the tables, read-only and
  one query at a time, and keeps facts in the folder above: rows, NULLs and
  different values per column, short value lists, unique columns and pairs,
  links between tables with how many rows each side has per value, groups
  of columns that hold the same values, near-copies of tables, and tables
  with most of their columns in a larger one. A number
  column that may be a link but can't be settled is listed as such. Each
  fact says whether it's declared or measured.
  Draft contracts get the measured key as a question; no value goes into a
  contract. It can take hours on a large database, goes on where it was
  stopped, by you or by a limit, and lists what it didn't reach.
  The short lists, and the first and last date of date columns, are values
  from your data, stored by default; no other value is. The command says how many
  columns that is, how many it left out, where the file is and how to keep
  none: `--no-values` for one database (remembered), or the config above.
  Columns that look personal, hold long text, or that a contract marks
  `pii` never get one. Without `--measure`, `init --from-db` reads no
  rows, as before.
  [Databases →](docs/databases.md#measured-facts-sqlite-and-mysql)
- **Ask those facts before writing SQL:** `truequery facts search`, `table`,
  `path` and `name`, and one new MCP tool, `truequery_facts` (nine in all).
  They find the tables for a question with look-alikes side by side, show one
  table's keys, links and columns, write out the join between two tables and
  say whose rows it repeats, and find the real name behind a wrong one. They
  read only the facts file: no database, no network, no model. Every answer
  says when the facts were measured and that nobody confirmed them. When
  `verify --query` fails because the database doesn't know a table or a
  column, the message adds the closest real names, if there are facts.
  `truequery context` says when there are facts. The skill looks tables up
  first then, and never makes facts by itself.
- **The facts also name what is only likely, as candidates to judge:**
  - `facts table` and `facts search` list up to 8 tables that may hold the
    same thing as one: they share rare words of its name or many of its
    columns, or they match on three columns or more (at least half of one
    side's values are in the other), without being near-copies. A table that
    only resembles one of those comes last and says so. Beside each is what
    differs: rows, what one row is, columns only one of them has, dates, short
    lists. Expect wrong ones too, above all in large schemas.
  - pairs of columns below the bar for a link (the names fit and some values
    are found, or most are and the names say nothing) are measured and kept in
    a list of their own. `facts path` and `facts table` show them with the
    share found each way and the rows per value in both. They are never used
    as a link. The build asks at most one more query per table for them (30 in
    a small database). Facts measured before work out their links once again,
    and keep their tables.
  - `facts path` also names the columns that have the same name in both tables
    and aren't in the joins it shows, with the share of values in common where
    the database has counted it.
- **Ctrl-C stops a running SQLite or MySQL query** (on MySQL, on the server
  too) with "stopped" and exit 130. On SQLite it was reported as a failed
  query.
- **`init --from-db` drafts no second contract** for a table that another
  contract file already describes. It looked only at the file's name and at
  valid contracts with the same connection, so it could write
  `contracts/people.yaml` beside a `contracts/crm_people.yaml` for `people`,
  which `contract validate` then reports as a duplicate.
- **`init --from-db` says when `contracts/` can't be read** (exit 2) instead
  of ending in a traceback.
- **SQLite's generated columns** are listed by `context` and
  `init --from-db`. They were left out. `verify --schema` sees them too, so
  a contract that matched its table before can now fail: "column total is in
  the table but not in the contract", exit 1 instead of 0. Add the column to
  the contract.

## 0.4.0 (2026-12-16)

Read-only MySQL 8.0 and later, and a privacy fix: some `pii` marks passed
`contract validate` but hid nothing. `verify --query` printed the values
(0.3.0 to 0.3.2). When the mark was in another contract for the same data,
`truequery verify` could print up to five of a key's values and keep them
in `.truequery/evidence.jsonl` (0.2.0 to 0.3.2). If your contracts mark
personal data, update, then look in that file for values that shouldn't be
there.

**What changed for you:**
1. **`allow_write_role` lives in your own config, not `DATA.md`.**
   `DATA.md` is shared with the project, so a cloned repository could use
   it to switch off the read-only check on the Postgres user for whatever
   connection string your environment holds. Only you can make that
   choice now. If you used `allow_write_role: true` on a Postgres
   connection in `DATA.md`, move it to your own config
   (`~/.config/truequery/config.yaml`, or
   `$XDG_CONFIG_HOME/truequery/config.yaml`), keyed by the project's
   folder and the connection's name, then remove the line from `DATA.md`:

   ```yaml
   allow_write_role:
     /Users/me/work/shop: [shop_pg]
   ```

   On a Postgres connection (and on the new MySQL connections below),
   `allow_write_role: true` in `DATA.md` now stops the connection (exit 2)
   with the line to add, using your project's real folder; `false` changes
   nothing. On SQLite and DuckDB, which have no database user and are
   always opened read-only, the line never changed anything: commands that
   open the connection now show a one-line warning that it can be removed
   (on stderr and as the receipt's `Warning` line), and nothing else
   changes; the hook says nothing. The setting in your own config applies to that folder and
   connection name only (links resolved; another project, another
   connection or a linked folder that leads elsewhere doesn't match). It
   follows the name: if `DATA.md` later points that connection somewhere
   else, the setting still applies. A malformed entry is an error, not a
   quiet no. Runs and receipts still say when a user that can write was
   used.
2. **`pii` on a version 1 contract must name columns.** `pii: true`,
   `pii: all` or a number is now an error, and that contract's checks don't
   run until it's fixed. Where contracts mark personal data, more columns
   show as `<pii>`, including every column of a query that can't be traced
   to its tables. While a contract that mentions `pii` has a mistake in the
   file itself, every value is hidden, for every table, and the output names
   the file. These are now mistakes too: a key written twice in one place,
   an empty or null `pii:` under a column, and version 1 `columns` that mention `pii`
   without marking (`email: "string, pii"`).
3. **`verify_query.timeout_ms` in `DATA.md` is at most five minutes.** A
   larger value is an error.
4. **The plugin also runs its hook when a Claude Code session starts**, in a
   folder with a `DATA.md`, and keeps a small marker in
   `~/.cache/truequery/sessions/`.

- **`pii` marks that hid nothing now hide the column.** Each of these
  passed `contract validate` while `verify --query` printed the values:
  - the contract's name isn't the bare table name: `table: main.person`,
    or `dataset: customer_data` with `relation: "main.customer data"`, as
    `init --from-db` writes it;
  - a version 1 mark that isn't a plain list: `pii: email`, a map,
    `[{name: email}]`, `[person.email]`, or a quoted or dotted name under
    `columns` (`person.email: {pii: true}`), a list entry with both `name` and `column`, or a column YAML reads as a
    word of its own (`pii: [No]`);
  - the query renames the column in a CTE's or subquery's column list,
    takes it from a later branch of a `UNION`, reads it in a CTE named like
    its table (`with person as (select * from raw.person)`), or returns the
    whole row as one value;
  - the query's file builds a dataset whose own contract marks the column.

  Besides the check by name, each output column is now traced back to the
  tables it comes from, also for the values printed beside a finding and for
  `--reconcile`'s example keys. A query whose columns can't be traced has
  them all hidden.

  Marks in a second contract for the same table count too. That includes
  `truequery verify`, which could print such a key's values and keep them
  in `.truequery/evidence.jsonl`. **A contract that mentions `pii` and has a
  mistake in the file itself hides every value until it's fixed**, as the
  mistake can be in the line that names the table (`relaton: main.person`). So does a
  `contracts/` folder that can't be read. The output names the file, and
  `truequery contract validate` says what is wrong. A view that renames a marked
  column still needs its own contract.

  **Behaviour change:** a version 1 contract whose `pii` key names no
  column (`pii: true`, `pii: all`, `pii: [all]`, `pii: 3`) is now an error: `contract validate` fails on
  it, its checks don't run, and values stay hidden until it's fixed. So is
  a contract with the same key twice in one place: YAML keeps the last one,
  which could drop a column or a mark without a word. And so is `pii:` with
  nothing or `null` after it under a column, or version 1 `columns` whose text mentions
  `pii` (`email: "string, pii"`, `[string, pii]`), a `pii` there that is
  neither yes nor no (`pii: {level: high}`), or a list entry there that
  mentions `pii` and doesn't name its column under `name` or `column`
  (`{field: email, class: pii}`): write `pii: true` or
  `pii: false` under the column. Files ending in
  `.YAML` or `.YML` in `contracts/` and `metrics/` are read too.
- **The receipt names a change to your own config during an agent
  session:** `review`, `verify --query`, the end of the turn and the MCP
  tools' first line name the settings (never values) changed in
  `~/.config/truequery/config.yaml` since the agent session started (the
  plugin now runs its hook at session start in Claude Code, in a folder
  with a `DATA.md`), and say when the session's record was deleted or
  emptied (a marker in `~/.cache/truequery/sessions/` remembers it was
  taken);
  without a hook session nothing is said; exit codes don't change.
- **Read-only MySQL.** A
  `kind: mysql` connection in `DATA.md` (connection string from
  `dsn_env` only) works everywhere Postgres does: `init --from-db`,
  `verify`, `verify --schema`, `verify --query` with every result check,
  `--reconcile`, `--metric`, `reconciles_with`, `context` and the MCP
  tools. Install with `pip install "truequery[mysql]"` (PyMySQL). On every
  connect a user check reads the user's grants with no role and with every
  role it holds (default, inactive, mandatory, roles granted to roles) and
  refuses any privilege beyond reading: data or schema changes, FILE,
  CREATE TEMPORARY TABLES, EXECUTE, LOCK TABLES, PROCESS, TRIGGER, EVENT,
  SUPER and other admin privileges, GRANT OPTION, and SELECT on `*.*` or
  on the server's own databases (`mysql`, `performance_schema`, `sys`:
  password hashes and other sessions' statements); the refusal prints the
  SQL for a read-only user. Each session is read-only, without
  autocommit, one statement per call and no local files; `verify --query`
  runs in one `WITH CONSISTENT SNAPSHOT, READ ONLY` transaction; each query
  has `max_execution_time`, and one still running past its time is stopped
  with `KILL QUERY` from a second connection; rows are read as they
  arrive and the rest is stopped at the row cap. The gate reads MySQL's
  comments as the server does and refuses executable comments and
  optimizer hints, `INTO OUTFILE`/`DUMPFILE`/`@var`, locking reads,
  `@x :=`, `SLEEP`, `BENCHMARK`, `GET_LOCK`, `LOAD_FILE` and similar
  functions, `HANDLER`, `CALL`, `DO`, `SET` and several statements. Errors
  keep MySQL's error number and drop quoted text and bare numbers, where
  MySQL puts values. Static checks read a
  MySQL connection's SQL as MySQL. See
  [Databases](docs/databases.md#mysql-read-only).
- **MySQL: only MySQL's built-in functions run (behaviour change for
  MySQL).** A MySQL query that calls any other function (a loadable
  function, a stored function, another database's function name, or a
  built-in's name in backticks or with a space before the parenthesis,
  which MySQL resolves to a stored function) is refused before it reaches
  the server, with the function's name. Built-ins follow the server's
  release series: a name that is a built-in only in another series (the
  vector functions on 8.x) is refused. The built-in function list is
  checked against MySQL 8.0, 8.4, 9.1 and 9.7 servers, and 9.1 is its own
  series: `INET6_ATON`, the GTID and the vector functions pass on 9.1,
  and `INET6_ATON`, `IS_IPV6` and the GTID functions pass on 9.7.
  `MD5`, `SHA` and `SHA1` pass on every version. From 9.6 they are in
  MySQL's Legacy Hashing Component (`classic_hashing`), and TrueQuery
  can't tell them from a loadable function an administrator installed
  under the same name. To allow a function you trust, list it under
  `mysql_functions:` in your own `~/.config/truequery/config.yaml`;
  DATA.md can't set it.
- **MySQL: a warning when the server's certificate isn't checked.** Every
  connection to a remote host without `ssl_ca` (or with
  `ssl_verify_cert=false`, `ssl_verify_identity=false` or `ssl_disabled`)
  prints one line saying so and how to fix it, on the command line, in
  the MCP tools and in the evidence record. With `ssl_ca`, the driver now
  checks the certificate and, for a remote host, the host name it was
  issued for (PyMySQL checks neither with `ssl_ca` alone); a certificate
  that names no host or another host fails to connect, and the error says
  how to connect anyway.
- **MySQL: MariaDB is refused** on connect, before the user check, with
  "the server is MariaDB <version>, which TrueQuery doesn't support yet.
  Supported: MySQL 8.0 and later." (exit 2).
- **`verify_query.timeout_ms` in `DATA.md` is at most 300000 (five
  minutes)**, on every database: `DATA.md` is committed, so a cloned
  repository can't hold a query open on your server for hours. A larger
  value is an error.
- **`sql/accidental-cross-join` sees a link written inside a subquery.**
  `a JOIN f ON a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr)`
  is no longer flagged: the subquery reads `f`, and its result is compared
  with a column of `a`. The same goes for `EXISTS`, a scalar subquery
  (`a.v = (SELECT MAX(...) ...)`) and a comma join linked that way in
  `WHERE`. Mentioning both tables isn't enough: the comparisons have to
  tie them together. `EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND f.yr =
  2024)`, a name that is the subquery's own table, a link in only one
  branch of an `OR`, and a link on a column the subquery's `WHERE` sets equal
  to a constant (`s.yr = f.yr AND s.yr = 2024`) are still flagged. The one
  exception is a wildcard on the linking column itself: `s.yr = f.yr OR s.yr
  IS NULL` is a link.
- **`sql/count-star-after-left-join` is quiet when the SQL itself makes
  each row match once** and the query reads the joined side. `COUNT(*)` with
  `AVG(o.spent)` over a `LEFT JOIN` to a derived table or CTE built with
  `SELECT DISTINCT`, `GROUP BY` or `LIMIT 1`, joined on every column that
  makes its rows unique, counts the left table's rows once each. Before,
  only a key declared in a contract or a dbt test said so, and for a plain
  table it still does. When the query reads nothing from the joined side,
  `COUNT(*)` was probably meant to count its matches, so that is still
  flagged. The trade-off: a query that reads the joined side and also meant
  its `COUNT(*)` as a count of matches is no longer flagged. With several
  outer joins, the fix now names one that isn't known to match once.
- **`result/join-fanout` knows when `COUNT` means "count the joined rows".**
  `SELECT COUNT(u.id) FROM users u JOIN posts p ON p.owner = u.id WHERE u.name
  = 'Ann'` asks how many posts Ann has, and the fix the check suggested,
  `COUNT(DISTINCT u.id)`, could only answer 1. It is no longer a finding when
  the `WHERE` picks one row of the table, or the query groups by the table's
  key, and each joined row is one row of the table joined on that key. The
  check looks at the data before it says so: at most 3 more counting queries,
  after every other check. Its line then says that the rows repeat and what
  the `COUNT` counted; `--json` has it as `counts_joined_rows`. Still
  findings: `SUM` and `AVG` over repeated rows, a `COUNT` beside them or with
  no such sign, a second join that repeats the rows again, a CTE or subquery
  joined on the key, a declared key that repeats in the data, a category that
  happens to hold one row, and a `LEFT JOIN` that counts an unmatched row as
  1. A percentage or other ratio over `COUNT(u.id)` is still a finding too:
  when it divides a conditional count and each joined row is one row of the
  table joined on the key, its fix now names both readings, a share of users
  and a share of the joined rows.
  [What this can hide](docs/checker.md#checks-on-a-querys-result).
- `truequery review --data` stops with exit 2 and the reason when a
  connection is refused, instead of a Python traceback.
- A user config (`~/.config/truequery/config.yaml`) that isn't UTF-8 or is
  nested too deeply is now a clear error on the command line (exit 2),
  instead of a Python traceback; the hook says so and runs with the
  shipped defaults, where before it silently checked nothing.

## 0.3.2 (2026-12-06)

TrueQuery now runs the checks your project declares, with no flags. A
`.sql` file that builds a confirmed contract's dataset (named after it,
or listed in the contract's `built_by:`) is held to the contract's key and to the
tables the contract says it must agree with (`reconciles_with`), and an
output column named after a metric in `metrics/` is compared with the
metric. A finding from a declaration is the owner's: an agent can only
request a waiver, and the owner approves an exception in the contract or
metric file. The hook now runs the result checks itself, by default, on
SQLite.

**What changed for you:**
1. **The hook checks query results by default.** On SQLite databases
   `DATA.md` declares, it runs the result checks of `verify --query`
   itself, after the agent runs a query and at the end of the turn. To
   keep the old end-of-turn nudge, set `hook_result_checks: false`.
2. **Declared checks fail without flags, and only the owner can waive
   them.** `verify --query` can exit 1 with no flag on a file held to a
   contract's key or `reconciles_with`, or on a column named after a
   metric. `truequery ignore add` and `--allow-result` no longer hide
   such a finding: `ignore add --declaration <id>` files a request that
   leaves it open, and the owner approves an exception in the contract
   or metric file.
3. **Static findings can change in CI and pre-commit.** When `DATA.md`
   sets no `dialect` but declares a database, the static checks use that
   database's dialect. With SQLite, files that "could not parse" before
   are checked, and `sql/group-by-bare-column` fires on a bare column
   SQLite accepts; with DuckDB, `sql/integer-division-truncation` no
   longer fires.

- **Behaviour change: waivers are split by who owns the truth.** A result
  finding from TrueQuery's own guesses (`result/join-fanout`,
  `result/empty-result`, `result/all-null-column`,
  `result/value-not-in-column`, `result/null-input-column`, a grain given
  with `--grain`) still takes `truequery ignore add`, now printed as
  `(ignored: <reason>, added with truequery ignore add)` instead of
  `(ignored at the user's request)`; `--allow-result` prints
  `(ignored: --allow-result was passed)`. A finding from a declaration,
  `result/metric-reconciles` (`metric:<name>`) and
  `result/duplicate-output-grain` when the grain is a contract's key
  (`contract:<dataset>:key`), is never hidden by an ignore or
  `--allow-result`: `truequery ignore add … --declaration <id>` (required
  for `result/metric-reconciles`) files a request that changes neither the
  exit code nor the verdict, and the receipt says "waiver requested
  with truequery ignore add, not approved by the owner". An ignore entry
  names one declaration; an entry without one no longer hides a declared
  finding, so a project that ignored such a finding sees it again. The
  owner approves an exception in the contract or metric file:
  `exceptions:` with `reason` and `expires` (and, in a contract,
  `check: key`; optional `files:`). An exception that
  applies makes the finding `excepted` (exit 0 for it); an expired one
  leaves it open and says so. Contracts take `built_by:` (the `.sql`
  files that build the dataset): it replaces the link by file name, and a
  file only named like a dataset is fixed there, not ignored; the grain
  finding's fix says so. The receipt (`truequery review`, `verify --query`)
  names files under `contracts/`, `metrics/` and `.truequery/ignores.json`
  added, changed or removed since the agent session's first hook event.
  The hook applies the same rules. The JSON schemas for contracts and
  metrics have the new fields. Flags add checks: `--grain`, `--dataset`
  and `--metric` never replace or quiet a grain or metric the project
  declares. The receipt, the MCP tools' first line and the hook's
  end-of-turn message name contracts, metrics and ignores that differ
  from git's `HEAD` (local `git status`, read-only) or changed in the
  session, and a contract or metric file that isn't valid; an exception
  in an uncommitted change says so. `contract validate` warns about an
  exception that ends more than a year ahead, and refuses wildcards in
  its `files:`.
- Contracts can declare what a dataset must agree with:
  `reconciles_with: [{against: raw.orders, relation: subset_of, keys:
  [order_id], measures: [total_amount], tolerance: {abs: 0.01}}]`.
  The owner declares it; no `init` command writes it. `relation` is
  required (`equal`, `subset_of`: every key of this dataset is in
  `against`, or `superset_of`: every key of `against` is in it); a missing
  or unknown one is a contract error. `verify --query`, the MCP tool and
  the hook run each entry as `result/row-reconciliation` (a warning) on
  the `.sql` files that build the dataset (`built_by`, or a file named
  after it), with no flag. Keys are compared exactly, and totals too
  unless the contract gives a `tolerance`; for the subset relations,
  totals are compared over the keys both sides have. A finding names both
  sides, the direction and the contract it was declared in (with "in an
  uncommitted change: confirm with the owner that they wrote it" when
  that contract isn't committed); a key type
  mismatch is named as such. Each entry is its own declaration,
  `contract:<dataset>:reconciles_with:<against>`: `truequery ignore add
  result/row-reconciliation … --declaration <that id>` files a waiver
  request for that one entry (the finding stays open), and the owner
  excepts one entry with `exceptions: [{check: reconciles_with:<against>,
  reason, expires}]`. It runs after the other result checks, on what they
  leave of the probe budget and the time cap; a cap or an unreadable side
  makes it "not verified", never a pass (the review receipt lists the
  file as not checked). The hook doesn't re-run a file's same text after
  a cap stopped its checks; Stop still names it. `verify --reconcile`
  compares as before (its findings are TrueQuery's own guesses, so
  `ignore add` still hides them); a side whose SQL ends in a `--` comment
  no longer breaks it.
- The grain and metric checks no longer need a flag when the project
  declares the facts. `verify --query`, the MCP tool and the hook hold a
  `.sql` file named after a confirmed contract's dataset
  (`orders_daily.sql`, `dataset: orders_daily`) to that contract's first
  key, and compare each output column named after a metric in `metrics/`
  (`... AS net_revenue`, on a table the metric is declared on) with the
  metric for the same slice. The column
  must be a plain aggregate (`ROUND` and `COALESCE(…, 0)` around it are
  fine; a cast or arithmetic isn't compared without `--metric`); a slice
  the metric never counts isn't compared; every metric matched is
  compared, and a flag adds a check beside them. No grain is taken from the
  file name for a file under `tests/`, a file that reads the table it's
  named after (it queries the dataset, it doesn't build it), or a result
  without the contract's whole key. The receipt says where each came
  from. **Behaviour change:** `verify --query` can now exit 1 on such a
  query with no flag; fix the query, have the owner declare which files
  build a dataset with `built_by:`, or have the owner add an exception (see the entry
  above: these findings come from a declaration, so an ignore no longer
  hides them).
- `result/metric-reconciles` (also with `--metric`): a column that isn't
  an aggregate isn't compared (a row-level column isn't a total); a zero
  where the metric gives NULL (a total over no rows) is a match; a
  `ROUND(…, n)` value is compared at n places.
- `result/value-not-in-column` no longer flags a value in an `IN` list
  when another value in the same list occurs (`gender IN ('F', 'Female')`,
  `SUM(name IN ('', '-'))`): a defensive list, not a wrong filter. It
  still flags the value when the column holds it in a different case the
  list doesn't name, when it's also compared on its own, when no value in
  the list occurs, and when the query returned no rows. The trade-off: a
  typo or wrong code next to a value that does occur (`country IN ('US',
  'UK')` over `GB`) is no longer a finding; `verify --query` names it on
  screen as a note.
- In the hook's own checks, `result/all-null-column` on an inline
  shell query no longer counts a table's columns as computed just because
  the query also joins a subquery: `SELECT c.*, t.v FROM (SELECT …) t
  JOIN customers c …` stays quiet on a never-filled column of `customers`
  it only passes through. A subquery's own columns still count, as before,
  and so does any subquery it can't read for sure (an unnamed expression
  or a `*` inside it, `LATERAL`, DuckDB `* REPLACE`).
- In the hook's own checks, an unaliased computed column of an inline
  query (`SELECT AVG(elevation) FROM …`, `MAX(x)` beside a `GROUP BY`
  key) is now reported when it is all NULL. Before, only an aliased one
  was: the check matched the result column by its alias.
- `result/null-input-column`, on a column that is NULL in every row:
  when a top-level `AND` condition of the outer `WHERE` can't be true for
  NULL (`IS NOT NULL`, `=`, `<>`, `<`, `IN`, `BETWEEN`, `LIKE`) and the
  query returned no rows, it says that condition drops every row and
  nothing more. Before, it also said "ORDER BY … picks an arbitrary row",
  which can't happen when no row is left. Elsewhere it no longer claims
  rows were dropped: inside an `OR` it says `… IS NOT NULL` is never
  true, and other filters on the column "see only NULLs". `IS NOT TRUE`,
  `IS NOT FALSE` and `IS <value>` are no longer read as `IS NOT NULL`.
- A result check whose own query failed (a locked database, say) now
  counts as stopped, like one a time or query limit stopped. Before,
  `verify --query` recorded such a run as a clean pass, and when the hook
  ran the check, the end-of-turn nudge for that file went away.
  Now the nudge stays and the receipt lists the file under "Not
  checked". The evidence record's `probes` gains a `failed` count. The
  receipt also names the real reason the hook couldn't check a file: no
  query in it, more than one statement, or the query doesn't parse.
  Before, all three read "not a read-only query".
- When `DATA.md` sets no `dialect` but declares a database
  (`connections:`), the static checks now use that database's kind
  (the default connection's, or the one kind all connections share;
  with mixed kinds and no default, auto as before). Before, a project
  that declared only a SQLite database parsed its SQL with no dialect,
  so a backtick-quoted name made the file "could not parse (not
  checked)". Findings that depend on the engine follow it too: with a
  SQLite database, `sql/group-by-bare-column` now fires on a bare
  column SQLite accepts; with DuckDB, `sql/integer-division-truncation`
  doesn't, because DuckDB's `/` doesn't truncate. Order: `--dialect`,
  then `dialect:` in `DATA.md`, then (in a Python file) the database
  driver it imports, then the declared database. `dialect: auto`
  doesn't override a declared database; set a dialect name instead.
- In the hook's own checks, an inline shell query that returns no rows
  is a finding only when one `WHERE` condition that looks up a value
  (`=`, `IN` or `LIKE` against a literal) matches no row of its table. A
  zero from a `NULL` test, a range, a combination of conditions or a
  join is often what the agent was checking for, so it isn't reported
  on an inline query; a wrong join key there now gets no signal. A `.sql`
  file and `verify --query` still report every empty result. The
  diagnosis's evidence metrics gain `zero_lookup`.
- **Behaviour change:** the hook now runs the result checks of
  `truequery verify --query` itself, by default, on SQLite databases
  `DATA.md` declares. To keep the old behaviour (the end of the turn asks
  the agent to run `verify --query`), set `hook_result_checks: false` in
  the `DATA.md` tq-config or in `~/.config/truequery/config.yaml`.
  Postgres never. DuckDB too where DuckDB is installed with the
  checker (`truequery[data]`). The plugin's own hook doesn't install it,
  so there a DuckDB query is usually still left to `truequery verify
  --query`. It checks a query the agent runs with
  `sqlite3` or `duckdb` (a `.sql` file or inline SQL), and, at the end of
  the turn, a `.sql` file that was never checked or changed since. It
  speaks only on a finding; a clean query gets no message and no nudge.
  One 5-second time cap per hook event, the row cap and the 40-query
  budget apply; when a cap stops it, the end of the turn asks for
  `verify --query` as before. At most 5 queries are checked per shell
  command, and a command over 64 KB isn't read. Not checked yet: a shell
  string or `.sql` file with more than one statement, and dot-commands
  other than `.read`. Silence means no finding was reported, not that
  the query was checked. With the setting off,
  the end of the turn asks for `verify --query` as before, and the
  receipt's settings line says `hook_result_checks: off`. In the plugin, a
  shell command running `sqlite3` now starts the checker in a project
  whose `DATA.md` declares a SQLite database (about 0.8 s each);
  elsewhere it still stops early. Measured in `docs/evidence.md`. See `docs/checker.md`.
- The receipt (`truequery review`) says which `.sql` files were checked
  against the data this session, by the hook or by `truequery verify
  --query`, with their open result findings and overrides, and which
  weren't, with why: no check recorded, changed since the last check,
  stopped by a limit, a Jinja template, not a read-only query, or the
  reason the hook couldn't check it. Also how many inline queries the
  hook checked. Open result findings are counted on the `Found` line,
  and the MCP `truequery_review` first line no longer says "no findings"
  when there are any. File
  and rule names only, never a value from the data; in `--json` under
  `receipt.result_checks`. Shown when `DATA.md` declares a database.

## 0.3.1 (2026-12-03)

`truequery verify --query` now catches a query that answers from
nothing: an empty result, a filter value no row holds, a column that is
never filled. Measured on agent-written answers: 0 false alarms in 30
live runs and 46 replayed answers (Sonnet, dev questions from
[BIRD](https://bird-bench.github.io/) (CC BY-SA 4.0), SQLite).

**Behaviour change:** a query that returns no rows is now a finding, so
`verify --query` exits 1 on it, unless the file is under a `tests` or
`test` folder or you pass `--allow-empty`.

- **Empty results are checked by default.** `verify --query` now treats
  zero rows as a finding for every query, plain `SELECT … WHERE` included:
  an agent running a query is answering a question. `--allow-empty` (MCP
  `allow_empty`) accepts zero rows for an assertion query; files under a
  `tests` or `test` folder are skipped; `--expect-rows` still forces the
  check. A total without GROUP BY that covers no rows (`COUNT` is 0, or
  every aggregate NULL) is flagged as "the total covers no rows".
- **Which filter removed everything.** When a result is empty, each
  top-level `AND` condition of the `WHERE` runs on its own table and the
  first that matches no row is named ("WHERE `elevation IS NOT NULL` matches
  0 of 12 rows in tracks").
- **Two new result checks** (eight in all): `result/value-not-in-column`
  (a column compared with a string literal no row holds, such as
  `gender = 'Female'` when the column holds `'F'`; the column's common
  values are printed on screen only, never for `pii: true` columns) and
  `result/null-input-column` (a column the query filters, joins, groups,
  sorts or aggregates on that is NULL in every row). At most 8 literals
  and 10 columns per query, inside the time cap.
- **`result/join-fanout` no longer flags a lookup table that only
  decides.** In `COUNT(CASE WHEN p.category = 'toys' THEN 1 END)` over
  `order_items JOIN products p`, each product row repeats once per item
  by design, and the count adds up item rows, not products. Only columns an
  aggregate adds up or counts tie it to a table now; a condition doesn't.
  `SUM(CASE WHEN o.status = 'paid' THEN o.amount END)` over a join that
  repeats orders is still flagged.
- The skill's description now names answering a question from the
  project's database.
- **A budget for the result checks' own queries.** At most 40 extra
  counting queries per `verify --query`, inside the same time cap; a
  `--metric` check runs first, so the others can't use up its share. A
  check that a cap stops says why: under "Not checked", or in the
  finding's own text (which WHERE condition removed everything, a
  case-only match). `null-input-column` is no longer a finding when the
  table's row count couldn't run. The evidence record (and `--json`) of
  `verify --query` and `verify --reconcile` gains `probes`: how many
  ran, their total milliseconds, the budget, and how many a cap refused.

## 0.3.0 (2026-12-01)

TrueQuery now checks what a query returns, not only the code, and works
in any agent that speaks MCP. What 0.3 adds over 0.2.1:

- **Check what a query returns.** `truequery verify --query` runs the
  agent's query read-only on a connection from `DATA.md` (SQLite, DuckDB
  or Postgres), under a row and time cap, and checks the result: a joined
  table's rows counted more than once (`result/join-fanout`), duplicate
  rows at the declared grain, an empty result, and an all-NULL column.
  It prints up to 20 result rows for the agent (personal-data columns
  masked; never written to the evidence log or the receipt).
- **The self-correction loop.** Each run is recorded for the session; the
  agent fixes what a check found and runs it again, up to three tries per
  file or target. At the end of a turn, the hook says once when a touched
  SQL file still has open result findings, changed since its last check,
  or was never checked while a connection is declared.
- **Reconcile and metrics.** `truequery verify --reconcile <left> <right>`
  compares two queries or tables on their keys
  (`result/row-reconciliation`); `verify --query … --metric <name>`
  compares the result with the number your `metrics/` defines
  (`result/metric-reconciles`).
- **Read-only Postgres.** `pip install "truequery[postgres]"`. A role
  check on every connect refuses a role that can write; every session is
  a read-only transaction with timeouts; errors drop the values.
  `truequery init --from-db` drafts contracts from the catalog;
  `truequery verify` and `verify --schema` check tables against their
  contracts. BigQuery and Snowflake: not yet.
- **Any MCP agent.** `truequery mcp` is a read-only stdio MCP server with
  eight tools (context, detect, review, rules, verify, verify_query,
  verify_schema, verify_reconcile). `truequery mcp --print-config
  <client>` prints the block to paste for Claude Code, Cursor, VS Code
  with GitHub Copilot, Codex or Antigravity. Ready in Claude Code; early
  access in the others.
- **Claude Code: SQL written through the shell is checked** (`cat > q.sql`,
  `printf … > q.sql`), as in Muse Code, and `truequery install --harness
  claude` sets this up too.
- **No false "rule settings changed" after an update.** Updating
  TrueQuery in the middle of a session used to make the next end-of-turn
  check ask the agent to confirm rule settings nobody had changed. The
  session now records the engine version: an update says once
  "[TrueQuery] TrueQuery was updated this session (old → new)" and takes
  the new settings as the baseline. A rule change under the same version
  is still noticed.
- Also: `truequery context` lists a connection's tables and columns; the
  skill names the engine version it needs and calls the plugin's own
  launcher; pandas contract checks follow paths built from `__file__`;
  `sql/distinct-dedup-bandaid` (off by default) sees a DISTINCT CTE.

The counts are unchanged from 0.2: 234 practices, 41 checks, 20 on by
default; the six `result/*` checks are separate. Details are in the two
beta sections below.

## 0.3.0b2 (2026-11-29)

- **Postgres, read-only.** `pip install "truequery[postgres]"` adds the
  driver (psycopg 3). A `kind: postgres` connection in `DATA.md` names its
  connection string through `dsn_env`, or reads it from dbt's
  `profiles.yml` with `dbt_profile: {profile, target}` (only
  `{{ env_var('NAME') }}` and `{{ env_var('NAME', 'default') }}` are
  resolved; any other template is refused, and no Jinja runs).
  - **The role check, on every connect.** TrueQuery asks Postgres what the
    role can do (`has_table_privilege`, so writes through role membership
    and `pg_write_all_data` count; schema and database CREATE; superuser;
    BYPASSRLS). A role that can write is refused (exit 2), with the SQL
    for a read-only role. `allow_write_role: true` on the connection lets
    a local development database through, and every run and receipt says so.
  - **Every session** is a read-only transaction with a statement and lock
    timeout, rolled back after each query; every query passes the
    read-only gate first; errors keep the SQLSTATE and drop the values.
  - **`truequery init --from-db <connection> [--schema s] [--tables a,b]`**
    drafts contracts from the catalog (keys from the primary and unique
    keys, NOT NULL, `timestamptz` as UTC, a question for a plain
    `timestamp`, `pii: true` by column name). No table is scanned, and no
    contract is overwritten.
  - **`truequery verify`** checks tables on a connection against their
    contracts, with the same lines and evidence as local data.
  - **`truequery verify --schema [--connection c]`** compares the catalog
    with the contracts: missing and extra columns, types, NOT NULL, and
    keys the database does or doesn't enforce. Exit 1 on a difference.
  - **`truequery verify --query` on Postgres**, as on SQLite and DuckDB.
    The role check runs first (a refused role is exit 2; an allowed
    write role gets a `Warning` line in the receipt). The query and the
    result checks' counting queries run in one read-only, repeatable-read
    transaction, under the same time and row caps. Keys come from a
    confirmed contract (`shop.orders`, then `orders`), else the catalog;
    a bare table name resolves through the role's `search_path`, and a
    schema-qualified one as written. `truequery context` lists a Postgres
    connection's tables from the catalog, or says in one line why it
    couldn't.
  - **MCP: two more tools.** `truequery_verify_query` (`path` or `sql`,
    plus `connection`, `grain`, `dataset`, `expect_rows`, `target`) and
    `truequery_verify_schema` (`connection`); `truequery_verify` now
    reads tables on a connection. Connections come only from the root's
    `DATA.md`, and a Postgres connection string only from the MCP
    server's environment (`dsn_env`, never a dbt profile). `allow_result`
    isn't exposed. See `docs/mcp.md`.
  - Not yet: BigQuery and Snowflake.
  See `docs/databases.md`.
- **`truequery verify --query`: check what a query returns, not only the
  code.** On a local SQLite or DuckDB connection from `DATA.md`, it runs the
  static checks, the read-only gate, then the query (capped at 10,000 rows
  and 15 s; `verify_query: {max_rows, timeout_ms}` in the tq-config), and
  four result checks, all warnings: `result/join-fanout` (a joined table's
  rows counted more than once under SUM, AVG or COUNT; quiet on outer
  joins), `result/duplicate-output-grain` (`--grain` or `--dataset`),
  `result/empty-result` (aggregates, `--grain`/`--dataset` or
  `--expect-rows`; a total without GROUP BY always returns one row, so
  `COUNT = 0` isn't covered) and `result/all-null-column`. The receipt
  lists every check under `Result`, `Found` or `Not checked`, with the
  reason. Then it prints the result itself for the agent: the first 20
  rows as a small table, with columns that a contract marks `pii` shown as
  `<pii>` and long text cut at 80 characters. The values go to the screen
  only: evidence, `session.json` and the receipt keep counts and column
  names, and `--json` adds the rows only with `--rows`.
- **`truequery verify --reconcile <left> <right>`: compare two queries or
  tables** (each a `.sql` file in the project or `schema.table`) on one
  connection, inside the database: the row counts; with `--keys`, the keys
  on one side only (counted with `EXCEPT`, never by pulling rows); with
  `--measures`, each column's total. `--expect equal` or `--expect subset`
  makes `result/row-reconciliation` an error, exit 1, when it doesn't hold;
  without one it's a summary. It shows at most 5 one-sided keys, none for
  a key column a contract marks `pii`; the evidence record keeps counts and
  whether each total matched, never the totals or keys. Same read-only
  gate, caps and (Postgres) one read-only transaction as `--query`. The
  receipt gains a `Reconciled` line. MCP: `truequery_verify_reconcile`.
- **`verify --query … --metric <name>`: `result/metric-reconciles`.** The
  query's number is compared with the governed metric from `metrics/`,
  compiled for the same slice and run read-only
  (`math.isclose(rel_tol=1e-6)`), a warning when they differ. It runs only
  when the query's GROUP BY is the metric's grain (or both are totals) and
  its WHERE is an AND of `=`, `IN`, `<`, `<=`, `>`, `>=` and `BETWEEN` on
  the metric contract's columns against literals; otherwise the receipt
  says why not. A grouped result says how many groups differ, never which.
- **pandas contract checks follow paths built from `__file__`**
  (`os.path.dirname(__file__)` + a literal, `os.path.join` of the two,
  `Path(__file__).parent / "x"`, `.resolve()`, `abspath`/`realpath`),
  resolved from the file's own folder and only inside the project. The
  checks stay off by default.
- **`sql/distinct-dedup-bandaid` (off by default) sees a DISTINCT CTE over a
  join:** `WITH d AS (SELECT DISTINCT … FROM a JOIN b …) SELECT SUM(x) FROM
  d` fires, like the same DISTINCT in a derived table. A DISTINCT CTE that
  nothing aggregates, or one over a single table, stays quiet.
- **The loop.** Each run is recorded in `.truequery/session.json`; after
  3 attempts on the same file (or `--target`) it says "retry cap reached
  (3/3)". The count never shows past 3/3; it starts again in a new
  agent session or when the target's last check is more than 30 minutes
  old, so runs without hooks (a terminal, MCP) never stay capped. At the end of a
  turn, the hook says once when a touched SQL file has open result
  findings, changed since its last check, or was never checked while a
  connection is declared. Overrides (`--allow-result` for `--sql`,
  `truequery ignore add result/<slug> <path:line>` for files) are printed
  as overrides. `truequery context` names the connection and lists its
  tables and columns, keys marked, from the catalog only (SQLite and
  DuckDB; at most 50 tables), and the skill's
  step 5 runs the check before giving any number.

- **Claude Code: SQL written through the shell is checked.** A `cat > q.sql
  <<EOF`, `printf … > q.sql` or `… | tee q.sql` in the Bash tool now gets the
  same per-edit check as in Muse Code. A shell command with no `>` or `tee`
  stops in the plugin's hook script before the checker starts (about 14 ms).
- **`truequery install --harness claude` checks shell writes too:** its
  PostToolUse matcher now includes `Bash`. The hook starts Python on every
  shell command: a median of 114 ms for an `ls` on the test machine.
- **The skill calls the plugin's launcher by its full path,** never through
  a shell variable, which a permission rule can't match.
- **The skill knows which engine it needs.** `SKILL.md` names the plugin's
  version (stamped by `tools/generate_skill.py`). If `truequery --version`
  prints another, an older install is first on `PATH`; the skill then runs
  the plugin's own launcher, or says which version ran.
- **`sql/unguarded-update-delete`: no TRUNCATE advice for an UPDATE.** For a
  DELETE the fix still offers TRUNCATE; for an UPDATE it says to add a WHERE
  predicate, or to say in a comment that every row should change.
- **Plain wording.** `truequery rules` says "not checked yet" instead of
  `implemented=False`, and stops printing `implemented=True`. Hook messages,
  the receipt, `verify`, `setup data`, contract validation and the MCP
  server's argument errors say `1 file` / `2 files`, never `file(s)`.
- **Connections in `DATA.md`.** The tq-config block takes `connections:`
  (`kind: sqlite` or `duckdb` with a `path` inside the project, or
  `kind: postgres` named only through an environment variable, `dsn_env`)
  and `default_connection:`. Inline secrets are refused: keys such as
  `password`, `token`, `secret`, `private_key` and `passphrase`, and values
  like `scheme://user:pass@host`. The error names the key and the
  connection, never the value. Nothing reads a connection yet.
- **`location.connection`** is accepted on a `kind: table` contract, and
  `truequery contract validate` reports a name that isn't declared under
  `connections:`.
- **Groundwork for reading databases (no new command, no network):** a
  read-only gate that lets through only one `SELECT` (or a set operation,
  with or without `WITH`) and refuses anything that changes data, the
  session or the engine, or reads files; error messages with every quoted
  value removed; and read-only SQLite and DuckDB adapters with row caps and
  time limits. The checker, the hooks and the MCP server don't load them.

## 0.3.0b1 (2026-11-29)

- **`truequery mcp` adds a read-only stdio MCP server** (stdlib only, zero new
  core dependencies), exposing five tools (`truequery_context`,
  `truequery_detect`, `truequery_review`, `truequery_rules`,
  `truequery_verify`) for agents that speak MCP. Supports the stateless
  `2026-07-28` specification (`server/discover`, per-request `_meta`
  versioning, `resultType` and caching hints) alongside handshake versions
  `2025-11-25`, `2025-06-18`, `2025-03-26`, and `2024-11-05`. Nothing outside
  the project root is read: path arguments, walked files, `DATA.md`,
  `contracts/` and `metrics/` that link out, and folders above the root.
- **`truequery mcp --print-config <client>`** prints copy-paste MCP
  configuration snippets pinned to the running version for `claude`, `cursor`,
  `vscode` (GitHub Copilot), `codex` and `antigravity` (alias `gemini`),
  without modifying any file. See `docs/mcp.md`.
- **Offline guard tests** (`tests/test_offline_guards.py`) verify at import
  time and call time that the checker, hooks, and MCP server never load remote
  database drivers or open network sockets.
- **Honest "no findings" wording:** `truequery detect`, `truequery review`,
  `truequery contract validate`, and the TrueQuery receipt no longer print
  `clean:` or `no problems` when checks find nothing. The CLI prints
  `no findings in N files checked offline` (and `no errors in … validated`),
  and the receipt prints `Found        no findings by the checks that ran`.

## 0.2.1 (2026-11-28)

- Fixed: TrueQuery no longer writes through symbolic links inside a
  project (`.truequery/`, `DATA.md`, contracts, scaffold output); it skips
  the write and says so. `init` now refuses to write through a linked
  folder such as `contracts/`, and skips a dbt model whose name can't be a
  file name, with one line saying so.
- Fixed: the GitHub Action doesn't write its SARIF file through a symbolic
  link in the workspace; it says so in the log, and the findings still
  decide the job's result.
- Fixed: `verify` says "not written" instead of stopping when the evidence
  log can't be written, and `review --data`'s receipt names the evidence
  line, as `verify`'s does.

## 0.2.0 (2026-11-26)

Contracts for your data, checked against the data itself.

**Describe your data**

- **`truequery init --from <files or folders>` drafts contracts from data
  files that already exist.** It reads CSV and JSONL with Python's standard
  library and Parquet with the data reader (without it, Parquet is listed as
  not inferred), and writes version 2 contracts marked `status: draft` with
  what they were inferred from: datasets from the folder layout (globs,
  partition folders), column types (an ID with leading zeros stays text),
  time zones (naive or mixed timestamps become questions), candidate keys,
  status values (`means: TODO` next to a path column), units from column
  names, and path bases declared in `DATA.md`. Every fact read from the
  sample that needs a person (a status's meaning, a zone, a unit, a values
  list, a column some files lack) is a draft column with a question.
  Columns that look like personal data (by name, a person's role such as
  `assignee`, or values that look like emails, phone numbers or names) get
  `pii: true`, and their values are never written. It never writes over a
  contract, refuses paths outside the project or a declared base, can't be
  combined with `--force`, and every draft passes `truequery contract
  validate`. The same files give the same bytes. It doesn't read READMEs or
  data dictionaries yet. See `docs/pipelines.md`.
- `/truequery init` runs `init --from` when the project has data files and
  no contracts, then asks only what it couldn't settle. It offers the data
  reader when the project has data files.
- `truequery init --from` suggests `absent_unexpected` for status values that
  name a failure (`failed`, `error`, `timeout`, `lost`, …), in its question
  and the draft's TODO comment; `means` stays `TODO` until you answer. The
  interview and the docs now say what decides it: `absent_expected` means
  nobody wants the file, `absent_unexpected` means we wanted it and didn't
  get it, so a failed download is `absent_unexpected` even when nothing was
  stored.
- **Contracts, version 2,** and metric definitions in `metrics/*.yaml`
  (version 1), each with a JSON Schema. A contract can declare path bases
  (`bases:` in `DATA.md`), units, time zones and what each status value
  means. A column can be `status: draft` (only in a draft contract), and a
  CSV location can name its `delimiter` (`,` `;` tab or `|`). The
  `tq-config` block in `DATA.md` has a JSON Schema too.
- **`truequery contract validate`** checks `contracts/*.yaml`,
  `metrics/*.yaml` and the bases in `DATA.md` (text, `--json` or
  `--sarif`).
- A second contract for the same table is now reported as a duplicate, and
  its keys are no longer used. **Heads-up:** a project with two contracts
  for one table may see new findings (exit 1), where the second contract's
  keys used to quiet them.

**Check the data**

- **`truequery verify` checks your data against your contracts.** It reads
  the local files (CSV, JSONL, JSON, Parquet) and SQLite or DuckDB database
  files a contract points to, read-only, and says in plain words whether the
  data matches: keys unique and filled, statuses declared, timestamps in the
  declared zone, paths under the declared folder, files present where the
  status says so, sizes in the declared unit, freshness.
  - A status's `means` says what a missing file means, not whether `verify`
    fails: rows absent on purpose (`absent_expected`) and rows whose status
    means a failure (`absent_unexpected`, such as a failed fetch) are
    counted, not flagged. Only a missing file where the status says
    `present` fails.
  - Paths that start with the base folder's own name (`data/…` under a base
    `data/`) are named as that, apart from files that are really missing. A
    path that leaves the base folder (absolute, `~`, `..` or a link out) is
    reported once, as such.
  - A dataset's CSV and Parquet files are matched by column name, so files
    that lack a column or order them differently are read. A CSV's declared
    `delimiter` is used.
  - Failures say what's wrong and what to do.
  - Each run is logged to `.truequery/evidence.jsonl` (moved to `.1` past
    5 MB; git-ignored).
  - Exit codes: 0 verified, 1 the data breaks a contract, 2 a usage error,
    3 some data couldn't be verified. See `docs/data.md`.
- **The data reader is optional.** SQLite needs nothing extra. Data files
  and DuckDB databases need DuckDB 1.2.0 or later: `pip install
  "truequery[data]"`, or `truequery setup data`, which picks the right
  command for how TrueQuery was installed (pip, uv tool, pipx, uvx or the
  Claude Code plugin) and runs it only with `--yes`. `--no` records that the
  project doesn't want it. The answer is kept in `DATA.md` (`setup: data:
  true|false`). Without the reader, `verify` checks what it can and names
  the rest; `--require data` makes that fail in CI.
- `truequery status` says whether the data reader is installed, whether this
  project needs it, and the command.

**Write code against it**

- **`truequery scaffold <contract>` writes a pipeline's boundaries in plain
  pandas:** a typed reader (a dtype for every column, only empty fields
  missing, timestamps parsed in the declared zone), an output check (keys,
  types, accepted values, time zones) and pytest tests on synthetic rows. A
  CSV row with more fields than the header raises instead of shifting the
  columns. The code never imports TrueQuery, and files aren't written over
  without `--force`. `/truequery build` scaffolds the boundaries before
  writing the transform.
- **Nine checks read your contracts and metric files, in SQL and pandas
  code.** All are off by default until they're measured on real projects.
  - In SQL and pandas: a status compared to an undeclared value, expected
    absences counted as missing, units or currencies combined without a
    conversion, time zones compared without one (in pandas: timestamps still
    as text), and path bases compared without one (in pandas: also a wrong
    folder put in front of a path).
  - In SQL: a metric computed differently from `metrics/`.
  - In pandas: a contracted CSV read without a `dtype` for its string key
    (`007` becomes 7), `fillna(0)` on a money column that may be empty, and
    a write that contradicts the output contract's `write_mode`.
  - A DataFrame is linked to a contract only by a literal path matching its
    location, or `read_sql` of one contracted table. See "Checks that read
    your contracts" in `docs/checker.md`.
- `truequery context` prints `EVIDENCE_AVAILABLE: file, data` and a `DATA`
  line naming the datasets when a contract in scope points at local data
  (or `DATA_READER_MISSING` when the data reader is needed and isn't
  installed): with `--target`, only the datasets the target uses; without
  it, the project's, at most 10 named. The skill runs `truequery verify` on
  them before writing code.
- The standard has 234 practices (was 225) and the checker 41 checks (was
  32). 20 are on by default, as before.

**Review**

- `truequery review --data` adds `Verified     against the data` lines to
  the receipt, and data failures under `Found`. The skill runs it at the
  receipt step. Without `--data`, the receipt's data line now says whether
  any contract points at local data and the command that would read it (it
  used to say TrueQuery never reads data). Remote databases aren't read yet.
- If a contract or metric file changes during an agent session (from the
  session's first check on), the hook says so once per change, and the
  receipt names the file. The agent is told to confirm the change with you.

**Fewer false alarms in existing checks**

- **`sql/group-by-bare-column` (on by default) is quiet when the column's
  table has its key in the GROUP BY**, directly (`event_name … GROUP BY
  event_id`) or through one join on that key (`JOIN drivers d ON
  d.driverId = r.driverId … GROUP BY r.driverId`): the value is fixed per
  group. The key comes from a contract or a dbt unique test; when none is
  declared for that table, from a column named `id`, `<table>_id` or
  `<table>id` (singular or plural). The join step never starts from a
  grouped column on the side an outer join can make NULL (`users u LEFT
  JOIN orders o … GROUP BY o.user_id` still fires: every user without an
  order shares one group). Uniqueness seen in the data never counts, so
  `GROUP BY name` still fires.
- `sql/distinct-dedup-bandaid` (off by default) looks only at the query's
  own level: an aggregate in the DISTINCT's own select list, or a derived
  table `FROM (SELECT DISTINCT …)` under an aggregate in the select
  directly above. A DISTINCT inside `IN (…)`, `EXISTS (…)`, a scalar
  subquery or a CTE is no longer flagged.
- `sql/keyset-pagination` (off by default) is quiet on `LIMIT 1` with an
  offset (`LIMIT 5, 1`, `LIMIT 1 OFFSET n`): that picks one ranked row, it
  doesn't page.
- `sem/relative-path-base-mismatch` in SQL is quiet on a URL or an absolute
  path in front of a path relative to a declared base, as the pandas check
  already was: the absolute path may be where the base is.

## 0.1.7 (2026-11-07)

- An invalid contract no longer hides a finding. Its keys used to suppress
  `sql/count-star-after-left-join`, while the receipt listed the contract as
  invalid. **Heads-up:** a project with an invalid contract may see new
  findings.
- Four project rules (`model/unique-key-merge-key`,
  `dq/uniqueness-key-no-duplicates`, `ingest/declare-source-freshness`,
  `orch/explicit-catchup-policy`) no longer print their rule name twice.
- The "rule settings changed" notice now starts with `[TrueQuery]`.
- The PyPI page's check counts are corrected.
- Windows logs in the GitHub Action show `—` and `·` correctly.

## 0.1.6 (2026-11-04)

pandas pipelines are checked too.

- **pandas checks.** A `.py` file that imports pandas is read with
  Python's own parser (pandas is never imported, the code never runs) for
  pandas code that runs without an error and gives the wrong data. On by
  default:
  - `py/pandas-no-chained-assignment` (error, on every edit): a write
    through a chain (`df[mask]["col"] = v`, `df["col"][mask] = v`,
    `df.query(...)["col"] = v`) or an in-place method on a column
    (`df["col"].fillna(0, inplace=True)`). Under pandas 3 it never
    reaches the DataFrame;
  - `py/pandas-no-row-loop-mutations` (error): a write to the row of an
    `iterrows()` loop that is then thrown away;
  - `py/pandas-groupby-first-mixes-rows` (warning): `groupby(...).first()`
    / `.last()`, which can build one row from values of different rows;
  - `py/pandas-dedupe-unstable-sort` (warning): `sort_values` on one
    column, the default unstable sort, deciding which row
    `drop_duplicates` keeps (the pandas twin of
    `sql/row-number-dedupe-tiebreaker`);
  - `py/pandas-to-sql-replace` (warning): `to_sql(if_exists="replace")`,
    which drops the table's keys, constraints and column types.

  Off by default, because they fire on most code and depend on data the
  checker can't see: `py/pandas-merge-validate` (`merge`/`join` with no
  `validate=`) and `py/pandas-groupby-dropna` (`groupby` with no
  `dropna=`). Turn them on with `truequery rules set`.
- **What counts as a DataFrame.** A name the file builds from pandas
  (`pd.read_*`, `pd.DataFrame(...)`, `pd.concat`, `pd.merge`, a method of
  another known DataFrame) or annotates as `pd.DataFrame`. Anything else
  isn't reported on.
- **Receipt and JSON.** A file the pandas checks read is counted as
  checked, with its own receipt entry (`Checked … · pandas in 4 Python
  files`) and a `Not checked` line for what they can't follow. JSON adds
  `pandas_files` (and `pandas_files` / `evidence.pandas` in the receipt);
  nothing is renamed and `schema_version` stays 1. A `.py` file that
  imports pandas is now listed among `files` even with no SQL in it.
- **Hooks, ignores and settings.** An edit to a `.py` file that imports
  pandas is checked like a SQL edit; the end-of-turn pass includes it.
  `truequery ignore add` and `truequery rules set` work for the new rules
  as for the SQL rules; an ignore follows its statement when lines above
  it move.
- **Proofs in pandas.** Each pandas rule has a proof (bad code, wrong
  result; fixed code, right result) that the tests run with pandas 3.1.0
  and numpy 2.4.6. pandas is a test dependency only, never a runtime one.
- **Measured first.** Over 13 public pandas pipeline projects (1,088 files,
  572 findings labelled by hand), the 5 checks on by default found 25,
  with 1 false alarm. Re-running the SQL-in-Python corpus moved none of
  its SQL findings. Numbers in [Evidence and limits](docs/evidence.md).
- **The standard** has 225 practices (5 new pandas records;
  `py/pandas-no-row-loop-mutations` is now about lost writes, not speed).

## 0.1.5 (2026-11-04)

Run the checker in pre-commit and GitHub Actions.

- **pre-commit hooks.** Add `Analytically-ai/truequery` (`rev: v0.1.5`) to
  `.pre-commit-config.yaml`: `truequery` checks staged `.sql` files, and
  `truequery-python` checks `.sql` and `.py` files (for SQL inside Python
  and Airflow DAGs). Both respect the checker's exit codes (`0` clean, `1`
  findings at or above `--fail-on`, `3` some files could not be checked;
  `args: [--allow-unverified]` turns `3` into `0`).
- **GitHub Action.** `uses: Analytically-ai/truequery@v0.1.5` runs
  `truequery review` (or `detect`) in an isolated virtual environment,
  writes the findings and the TrueQuery receipt to `$GITHUB_STEP_SUMMARY`
  with no extra token permissions, and can write a SARIF 2.1.0 report for
  GitHub Code Scanning. See [`docs/ci-and-pre-commit.md`](docs/ci-and-pre-commit.md).

## 0.1.4 (2026-11-03)

The queries inside wrappers and SQL function bodies are checked now.

- **Queries inside wrappers are checked.** 0.1.3 listed `EXPLAIN …`,
  `PREPARE … AS …`, `DECLARE … CURSOR FOR …` and `CREATE TABLE`/
  `[MATERIALIZED] VIEW … AS …` as not checked when the SQL parser could
  read them only as an opaque command. Now the query inside is found,
  parsed and checked, with findings at their own line and column
  (`EXPLAIN (ANALYZE, COSTS OFF)` and other option lists included). A
  file that held only those now says checked, and may report findings
  (exit 1). A wrapper whose query isn't found, or doesn't parse, stays
  not checked, as before.
- **SQL function and procedure bodies are checked.** The statements in a
  `LANGUAGE sql` body (`$$…$$`, `$tag$…$tag$`, or a single-quoted body
  with `''` escapes; Snowflake SQL functions too) get every check, and a
  finding points at its line and column in the file. Before 0.1.4, a SQL
  function whose body was one statement was counted as checked and clean
  without anything looking inside it; a body of several statements didn't
  parse at all. BigQuery function bodies were already part of the parse
  and are still checked.
- **Some files say "not checked (procedural code)".** TrueQuery doesn't
  look inside procedural code yet: PL/pgSQL functions and `DO` blocks,
  Snowflake Scripting and T-SQL `BEGIN … END` blocks. A file with one is
  listed as not checked, with that reason (exit 3 with `detect`, unless
  `--allow-unverified`), never as clean. Most such files already said
  "not checked (could not parse)", because the parser cut the body at its
  first `;`; now the reason is the true one. The statements inside a
  procedural body that parse on their own as SQL are still checked, and
  their findings still report. In Python files the SQL is listed as SQL
  that doesn't parse; that never causes exit 3.
- Bodies in another language (`LANGUAGE python`, `javascript`, `c`, …)
  hold no SQL; they are treated as before.
- Statements are split correctly around dollar-quoted strings: a `;`
  inside `$$…$$` no longer ends the statement.
- The receipt names the reason: `1 file with procedural code (PL/pgSQL,
  BEGIN … END), not looked inside yet: f.sql`. JSON adds
  `receipt.not_checked.procedural_files` and `unparsed_files` (the files
  of `unverified_files`, by reason); nothing was removed or renamed.
- Running `truequery` with no command now suggests `truequery detect`,
  not `tq detect`. Help and messages that said `tq install`, `tq rules`
  and `tq init` say `truequery` too.
- **Muse Code is supported,** with the same plugin as Claude Code:
  `muse plugins marketplace add analytically https://github.com/Analytically-ai/truequery`,
  `muse plugins install truequery@analytically`, `muse plugins approve
  truequery`. Verified in live Muse sessions: findings reach the agent
  after each edit, and the end-of-turn check continues the turn when it
  finds something new.
  - SQL the agent writes from Muse's shell (`> q.sql`, `>> q.sql`,
    `| tee q.sql`) is checked like an edit.
  - Muse's helper agents (its reminder agent) no longer reset what the
    session has touched, and each finding is said once per session.
  - Events that touch no SQL file are skipped before any session state is
    read or written, in every agent.

## 0.1.3 (2026-11-01)

No false "clean" on statements the parser can only read as a command, and
three false alarms fixed.

- **Some files that said "clean" now say "not checked"** (exit 3 with
  `detect`, unless `--allow-unverified`). For syntax it doesn't support,
  the SQL parser doesn't fail: it keeps the statement as an opaque command,
  and no check can look inside one. Before 0.1.3 such a file was reported
  clean. Now a command that holds a query or a data change (`EXPLAIN`,
  `PREPARE … AS`, `DECLARE … CURSOR FOR`, `DO`, `CREATE TABLE`/`VIEW`/
  `FUNCTION`/`RULE`/`TRIGGER`, or a statement TrueQuery doesn't recognise)
  is a parse failure like any other: the file is listed as not checked,
  with the line. The rest of the file is still checked, and its findings
  still report. In Python files the fragment is listed as SQL that doesn't
  parse; that never causes exit 3.
- Session and admin statements that no check is about (`SET`, `RESET`,
  `SHOW`, `GRANT`, `REVOKE`, `VACUUM`, `ANALYZE`, `COMMENT ON`, `ALTER …`,
  `DROP …`, `CREATE INDEX`/`STATISTICS`/`EXTENSION`/`ROLE`/`TYPE`, …) are
  unchanged: nothing was skipped, so they stay checked.
- The parser's own warning ("… contains unsupported syntax. Falling back to
  parsing as a 'Command'.") no longer appears in your terminal or in hook
  output. The checker's output is TrueQuery's only.
- **Fewer false alarms:**
  - `sql/insert-explicit-column-list` no longer fires on
    `INSERT INTO t DEFAULT VALUES`, which takes no column list.
  - `sql/accidental-cross-join` no longer fires on a linked Postgres
    `UPDATE t … FROM a JOIN b ON …` or `DELETE FROM t USING a JOIN b ON …`
    (or MySQL `UPDATE a JOIN b ON … SET …`). The join's other side and the
    `WHERE` against the target count as links now. A source that links to
    nothing still reports.
  - `sql/row-number-dedupe-tiebreaker` no longer fires on a single
    `ORDER BY` key that is the `WITH ORDINALITY` number of the one source
    the query reads, named or the default `ordinality`. Those numbers are
    unique, so there are no ties. It still reports when a join or a
    `LATERAL` over another table can repeat the number.

## 0.1.2 (2026-11-01)

The SQL inside Python files is checked now, not just listed.

- SQL strings passed to `execute`, `executemany`, `executescript`,
  `exec_driver_sql`, `read_sql`, `read_sql_query`, SQLAlchemy `text()`,
  `.sql()` (Spark, DuckDB) or a `sql=` keyword get every SQL check a `.sql`
  file gets. That covers plain and triple-quoted strings, implicit and `+`
  concatenation, a query held in a same-file variable (each value when
  `if`/`else` assigns several), f-strings, `.format()`, `%` and psycopg's
  `sql.SQL("...")`. Placeholders become neutral names, and driver
  parameters (`?`, `:name`, `$1`, `%s`, `%(name)s`) parse.
- **New findings:** Python files that were listed as not checked in 0.1.1
  can now report findings (and exit 1). In the 0.1.1 repro, the 5 Python
  files with `= NULL` now report 5 errors.
- Findings point at the Python file, line and column where the SQL is
  written (for a variable, where the string is assigned), with the SQL line
  as the snippet. `truequery ignore add` works on a Python line, and the
  ignore stays attached when lines above it move.
- The dialect for Python SQL comes from `--dialect`, then DATA.md, then the
  file's imports (`sqlite3`, `duckdb`, `psycopg`/`psycopg2`/`asyncpg`,
  `pymysql`/`mysql.connector`/`MySQLdb`, `pyspark`, `snowflake.connector`/
  `snowflake.snowpark`, `google.cloud.bigquery`), then auto.
- The receipt counts the Python SQL it checked
  (`SQL in 5 Python files (31 queries)`) and names what it couldn't:
  `SQL built at run time in …` and `SQL that doesn't parse in …`. A file
  can be both counted and listed. Neither ever causes exit 3: finding SQL
  in Python is a heuristic, so text like `text("Select an option")` is
  listed, not treated as a broken SQL file.
- JSON adds `python_sql` (per file: `checked`, `static`, `templated`,
  `dynamic`, `unparsed`, and where the unchecked SQL is) and
  `receipt.not_checked.embedded_sql_reasons`; `embedded_sql_files` still
  lists every file with SQL that wasn't checked. Nothing was removed or
  renamed.
- Hooks: editing a Python file with SQL inside is checked like a SQL edit;
  editing one without SQL stays silent. The end-of-turn pass includes the
  Python files touched.
- An Airflow DAG's SQL is checked too; the DAG still counts as a project
  file.

## 0.1.1 (2026-10-31)

Honest counts: the checker only counts files a check actually applies to.

- A `.py` file counts as a project file only when it's an Airflow DAG, and
  a YAML file only when it's a dbt schema/sources file or `dbt_project.yml`.
  Plain app code and other YAML files no longer inflate the "checked" count.
- SQL inside Python files (at `execute`, `read_sql`, `text()`, `.sql()` and
  `sql=` call sites, including a query held in a same-file variable) is
  listed as not checked yet, in the receipt and in the summary line, and
  never as clean. The SQL inside isn't parsed or checked yet; that's a
  later feature. An Airflow DAG that holds SQL stays counted as a checked
  project file and is also listed as not checked.
- SQLite joins the tested synthetic dialects (`INSERT OR REPLACE`,
  `strftime`, `datetime('now')`, `||`, `LIMIT … OFFSET`, `typeof()`,
  `AUTOINCREMENT`), alongside Snowflake and Redshift.
- The SARIF driver name is `truequery` (was `tq`), and so is the JSON
  report's top-level `"tool"` field.

## 0.1.0 (2026-10-26)

First preview: the `/truequery` skill (build, ask, analyze,
metric, review, harden, init, hooks), the offline checker with 25
checks (15 on by default), the receipt, and Claude Code hooks.

- Files over the 10 MB per-file limit are reported as not checked,
  never as clean.
- Pinned dependencies (`pyyaml==6.0.3`; the demo uses
  `duckdb>=1.1,<2`).
- The receipt is in plain words, and names a limit (integer division;
  dbt, incremental-model and Airflow rules) only when it applies.
- The plugin puts `truequery` on the agent's PATH, so the skill always
  runs the plugin's own checker, never an older install or another `tq`.
- Claude Code: a finding shown right after an edit isn't repeated at the
  end of the turn. Hook messages start with `[TrueQuery]`.
- The plugin runs its own engine as an editable install, so the hooks
  and the agent always run the code in the plugin folder, never a stale
  cached build, even after a reinstall at the same version.
- `truequery check` works as another name for `truequery detect`.
- `/truequery review` follows a full review method after the checker:
  read the whole dependency path, audit every house definition against
  the code, check each model for grain, units, time zones, filters and
  silent defaults, and confirm suspected bugs in the data.
- A file of dbt macro definitions is listed as not checked (macro
  definitions are templates, not queries) instead of failing to parse,
  so `truequery detect` on a dbt project no longer exits 3 because of
  `macros/`.
- Windows: a `truequery.cmd` launcher for PowerShell and cmd, and shell
  scripts keep LF line endings in any checkout.
- `truequery context --target` accepts a folder.
- Messages say `truequery`, not `tq`; `rules set --scope user` says when
  a project setting overrides yours.
- Tested on Python 3.11 to 3.14.
- The checker installs from PyPI: `pip install truequery`
  (or `uv tool install truequery`; no install at all with
  `uvx truequery`).
