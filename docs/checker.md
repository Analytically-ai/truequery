# The checker

The checker (`truequery`, short alias `tq`) is the part of TrueQuery that
reads your code and looks for SQL that silently returns the wrong answer.
The `/truequery` skill runs it for the agent; you can also run it on its own
in a terminal or CI. Back to the [README](../README.md).

## What it finds

```
$ truequery detect samples/bad_orders.sql
samples/bad_orders.sql:7:19 [error] sql/accidental-cross-join — no predicate links o: every row pairs with every row on the other side
    fix: add ON <keys>, or CROSS JOIN if cartesian is intended
samples/bad_orders.sql:13:7 [error] sql/not-in-nullable-subquery — a NULL in the subquery makes NOT IN return zero rows
    fix: rewrite as NOT EXISTS, or add WHERE col IS NOT NULL
samples/bad_orders.sql:17:14 [error] sql/count-star-after-left-join — COUNT(*) over an outer join counts 1 for unmatched rows
    fix: count the nullable-side key instead, e.g. COUNT(o.<key>)
...
5 errors, 2 warnings in 1 file checked offline
```

`truequery review` adds the receipt. Its `Not checked` lines are the
point: they name what this pass could not verify. Here that's the data
itself; a limit such as integer division is listed only when a file
could hit it.

```
TrueQuery receipt
Checked      1 SQL file · contracts for 0 of 3 tables
Found        5 errors · 2 warnings
Not checked  your data: no contract points at a local data file or a database table, so none was read (BigQuery and Snowflake: not yet)
No contract  customers, orders, staging_orders
```

When a contract points at local data files or a SQLite or DuckDB database,
`truequery review --data` also reads that data, read-only, and adds a
`Verified     against the data` line: see [Checking your data](data.md).

## What it promises

- **Offline and deterministic.** No LLM in the check path and no network
  calls. Your code never leaves your machine.
- **Never a false "clean".** A file it couldn't parse, a statement it
  could read only as an opaque command, or a function body in procedural
  code (PL/pgSQL, `BEGIN … END`) is listed as not checked, and the exit
  code says so. The query inside `EXPLAIN`, `PREPARE`, `DECLARE … CURSOR`
  and `CREATE … AS`, and the statements in a SQL function body, are
  checked.
- **Checks the SQL inside Python too.** SQL strings passed to `execute`,
  `read_sql`, `text()`, `.sql()` or `sql=` (including f-strings,
  `.format()`, `%` and a query held in a same-file variable) get the same
  checks as `.sql` files, and findings point at the Python line and column.
  SQL your program builds at run time (in a loop, in another function or
  module) can't be read from the file: it's listed as not checked, never
  as clean.
- **Checks pandas pipelines too.** A Python file that imports pandas gets
  the pandas checks (see "pandas" below), alongside any SQL inside it.
- **Runs as the agent works.** Hooks check each edit to a SQL file (or a
  Python file with SQL inside, or that imports pandas) for bugs that are never intended (`= NULL`,
  an unguarded `DELETE`, a `WHERE` that empties a left join). At the end
  of each turn they run every enabled check over the files touched. New
  findings go back to the agent once, a clean pass is silent, and no edit
  is ever refused.
- **Works anywhere SQL lives.** In a terminal and in CI, for any agent or
  person: text, JSON or SARIF output. Exit codes: 0 means no findings at or above
  `--fail-on` (default `error`); 1 means there are some; 2 is a usage or config
  error; 3 means some files couldn't be checked (`--allow-unverified` turns
  3 into 0).

## pandas

A `.py` file that imports pandas is read with Python's own parser; pandas
is never imported and your code never runs. The checks look for pandas
code that runs without an error and gives the wrong data:

- a write through a chain (`df[mask]["col"] = v`,
  `df["col"].fillna(0, inplace=True)`), which never reaches the DataFrame
  under pandas 3 (checked on every edit);
- a write to the row of an `iterrows()` loop, which changes a copy;
- `groupby(...).first()` / `.last()`, which can build a row from values of
  different input rows;
- `sort_values` on one column (an unstable sort) deciding which row
  `drop_duplicates` keeps;
- `to_sql(if_exists="replace")`, which drops the table's keys, constraints
  and column types;
- off by default (they fire on most code and depend on data the checker
  can't see): `merge`/`join` with no `validate=`, and `groupby` with no
  `dropna=`.

A DataFrame is a name the file builds from pandas (`pd.read_*`,
`pd.DataFrame(...)`, `pd.concat`, `pd.merge`, a method of another known
DataFrame) or annotates as `pd.DataFrame`. A name the checker can't follow
(a parameter with no annotation, a value from another module) isn't
reported on. The receipt counts these files as `pandas in N Python files`.
Checks that need to know what a column means (keys, money, units, time
zones, statuses) read your contracts: see the next section.

## Checks that read your contracts

These checks compare SQL and pandas code with what your contracts in `contracts/` and your
metric files in `metrics/` declare. Each one speaks only where a contract
states the fact it needs, so a project without contracts sees nothing new:

- **A status compared to a value the contract doesn't declare,** such as
  `status = 'downloaded'` when the values are `fetched`, `released` and
  `failed`. The filter quietly matches nothing, and in the `WHERE` of an
  `UPDATE` or `DELETE` the statement quietly changes nothing.
- **Expected absences counted as missing:** `status <> 'fetched'` also counts
  rows the contract marks as absent on purpose (`means: absent_expected`).
- **Different units or currencies combined** without a conversion, such as
  cents minus dollars.
- **Different time zones compared** without a conversion.
- **Paths with different declared bases compared** directly, or with a
  literal put in front that isn't the declared base.
- **A metric computed differently from its definition** in `metrics/`, when
  the query names its column after the metric. Filtering the whole query (to
  a run, a date window or a region) isn't a difference.

### In pandas code

The same five facts are checked in pandas code: a status compared with
`==`, `!=`, `.eq`, `.ne`, `.isin` or inside a `query()` string; a filter
like `status != "fetched"` that is then counted (`len`, `.shape[0]`,
`.count()`, or `.sum()` of the test); units added, subtracted or compared;
two timestamp columns still as read text, in different zones, compared
(once both are parsed with `pd.to_datetime`, pandas compares the instants
or raises, so that isn't flagged); a literal folder put in front of a path
column (`"other/" + df["path"]`, or inside an `apply`), and path columns
with different bases compared or merged on (a URL in front, such as
`s3://…`, is another place, not a wrong folder). And pandas has contract
checks of its own:

- **A contracted CSV read without a `dtype` for a string key,** so `007`
  becomes 7 and joins on the key quietly match nothing.
- **`fillna(0)` on a money column** (minor or major units) that may be
  empty, which changes `mean()`, `count()` and `min()` (`.fillna(0).sum()`
  is left alone: the sum doesn't change).
- **A write that contradicts the output contract's write mode:** an
  append-only table written with `if_exists="replace"`, a merge-on-key
  table appended to, or a table overwritten one partition at a time
  replaced whole.

**Which DataFrame is linked to which contract.** Only an exact link counts,
so a finding never rests on a guess:

| Linked | Not linked (no finding) |
|---|---|
| `pd.read_csv("data/orders.csv")`, `read_table`, `read_fwf`, `read_json`, `read_parquet`, when the path matches one contract's `location.path` glob (from the project folder, or from the declared base's `default`) | A path built from a variable, a parameter or an f-string; a path that matches no contract, or more than one |
| The same with a constant from the same file (`ORDERS = "data/orders.csv"`, assigned once), `Path("data") / "orders.csv"` or `os.path.join("data", "orders.csv")` | `**kwargs` in the call; `names=` (the code names the columns) |
| `pd.read_sql("SELECT ... FROM orders")` with one contracted table, or `pd.read_sql_table("orders", con)` | A query with a join or a CTE; a column renamed in the `SELECT` (that column only) |
| A frame made from a linked one by a row filter, `query`, `head`, `sort_values`, `drop_duplicates`, `dropna`, `copy`, `reset_index` or a column list | `rename`, `assign`, `fillna`, `astype`, `merge`, `concat`; a column assigned (`df["status"] = ...`), `df.columns = ...` |
| A write: `to_sql("orders", ...)` by table name, `to_csv` / `to_json` / `to_parquet` by path | |

Names are followed inside one function (or the module) at a time, as for
the other pandas checks. A finding from a v1 contract needs only what v1
declares (allowed values); units, time zones, paths and write modes need
`version: 2`.

They're all off by default until they're measured on real projects. Switch
them on with `truequery rules set <rule> --enabled on`. A finding that relies
on a draft contract says so.

## Checks on a query's result

`truequery verify --query` runs a query read-only on a connection in
`DATA.md` (see [Databases](databases.md)) and checks what it returns, with eight
checks of its own (all warnings, apart from the 41 static checks):
`result/join-fanout`, `result/duplicate-output-grain`,
`result/empty-result`, `result/all-null-column`,
`result/value-not-in-column`, `result/null-input-column`,
`result/metric-reconciles` (with `--metric`, or with no flag when an aggregate
output column is named after a metric in `metrics/` on a table the query reads) and
`result/row-reconciliation` (`verify --reconcile`, or with no flag when the
contract a `.sql` file builds, by `built_by:` or by its name, declares
`reconciles_with`; see
[Databases](databases.md#5-the-commands)).

With the data at hand, one static finding is looked at again: when
`sql/count-star-after-left-join` flags a `COUNT(*)`, `verify --query`
counts rows on the data for each outer join it names (see below), and
replaces the finding with a pass line when each one is a lookup that keeps
one row per kept row. The end-of-turn hook drops it too when its own
result check of the same text found the same. `detect` and `review`,
which don't read the data, still flag it.

An agent that runs a query is almost always answering a question, so zero
rows is a finding by default. A total without GROUP BY (`SELECT COUNT(*)
…`) always returns one row: there, the check fires when the total covers
no rows. Pass `--allow-empty` for a query whose right answer is zero rows
(an assertion query); files under a folder named `tests` or `test` are
skipped, and say so under "Not checked". `--expect-rows` checks them
anyway. When the check fires, each top-level `AND` condition of the
`WHERE` runs on its own table, and the first one that matches no row is
named:

```
top [result/empty-result] the query returned 0 rows, though tracks has rows: a filter or join removes everything; WHERE `elevation IS NOT NULL` matches 0 of 12 rows in tracks (fix: check each WHERE value and join condition against the data (a misspelled status, a wrong join key, a column that is never filled, a time zone); if no rows is the right answer, say so to the user)
top [result/null-input-column] tracks.elevation is NULL in all 12 rows: WHERE elevation IS NOT NULL drops every row (fix: elevation is never filled: use another column that holds this fact (list them with `truequery context`), or tell the user the data has no values for it)
```

`result/join-fanout` fails when a join repeats a table's rows and the query
adds up, averages or counts that table's columns. It needs the table's key,
taken in this order: a confirmed contract, the database's own primary or
unique key, a `unique` test in the project's dbt manifest
([dbt.md](dbt.md)), then a key measured by `truequery init --from-db
--measure`, which is checked on the data again before each use
([databases.md](databases.md#measured-facts-sqlite-and-mysql));
`key_source` in `--json` and the evidence says which. When that source
gives the table several keys, the check takes the one the query's `COUNT`
counts, else one its `GROUP BY` holds, else the first, and names it.

**Declared keys raise, checked keys clear.** A key from a contract or a
dbt test is used as declared to find a double count. It clears a finding
only after one counting query checks it on the data (every row has a
value, no two share one), inside the checks' budget of extra queries:
the `AVG` within the key below and the `COUNT` of joined rows below
(`COUNT(*)` over an outer join is decided from counts on the data, with no
key: below). The pass line then says "re-confirmed
on the data now over N rows". When the key doesn't hold, nothing is
cleared: the finding stays and says so. When that query can't run (a
limit), the check is a warning that the key wasn't re-confirmed, never a
pass and not a finding. The database's own key needs no check; a measured
key is checked before any use.

The same goes for the static rules a declared key can quiet,
`sql/count-star-after-left-join` (a `LEFT JOIN` on the key) and
`sql/group-by-bare-column` (the key in the `GROUP BY`). Offline (`detect`,
`review`, pre-commit) they trust the key, and say so in one line (the
per-edit hook trusts it too, and says nothing):

```
Not checked  sql/count-star-after-left-join on share.sql:1 (key colours (id) from a contract): cleared by a declared key, not checked against the data.
```

`verify --query` and the hook's own result checks decide it on the data
first: for `sql/group-by-bare-column` they check the key (it holds, a pass
line that says "re-confirmed on the data"; it repeats, the static finding,
exit 1), and for `sql/count-star-after-left-join` they count rows (below);
when a check can't run, the warning that the key wasn't re-confirmed.
`review` leaves the offline line out for a file whose current text and
declared keys such a check settled. In `verify --json`, a
static finding raised this way is listed in `result_checks` under its own
rule name (`sql/count-star-after-left-join`, `sql/group-by-bare-column`),
with `metrics.declared_clear: true` and `metrics.static_line`;
`static_findings` doesn't list it again.

For `COUNT(*)` over an outer join, `verify --query` and the hook decide
`sql/count-star-after-left-join` on the data, not from a key. For each
outer join, one counting query inside the budget, with the query's own `ON`
as written and the query's filters on the kept side, measures two things:

- the join keeps one row per kept row: as many rows after the join as
  before it. An `ON` that meets several rows of the joined table
  (`UPPER(r.code) = c.region_code` over codes that differ only in case, a
  name with no table that is the joined table's own column, a text code
  compared with a number) fails this;
- the kept side's `ON` values repeat: many kept rows share one joined row,
  so the join is a lookup. When each kept row holds a different value, the
  join goes from each row to its rows on the other side
  (`customers LEFT JOIN orders ON o.cust_code = c.cust_code`), and
  `COUNT(*)` counts 1 for a customer with no orders, so it stays a finding.

Both hold: a pass line that says it was checked on the data, and the
static finding goes. Either fails: the finding stands, whatever any key
says (the database's, a contract's, a dbt test's or a measured one). A
side that is a view, a CTE or a subquery is counted as the query writes
it. A `FULL JOIN`, a `RIGHT JOIN` whose left side is several tables, and a
kept-side value written without its table (`ON r.code = region_code`)
stay findings. When the budget or the time cap runs out first, the line
says the key wasn't re-confirmed, and nothing passes. `detect` and
`review` don't read the data, so they still flag it, or trust a declared
key and say so. A `RIGHT JOIN` is read the other way round: its left side
is the one that can be NULL.

A `COUNT` of the table's
key can also be how people write "count the joined rows". That passes when
the query gives a sign and the data confirms it:

- **One row picked:** the `WHERE` sets columns of the table equal to one value
  each (`WHERE u.name = 'Ann'`), and they match one row of it. The columns
  must also mostly tell the table's rows apart (fewer than two rows per
  value), so a plan or a country that happens to hold one row isn't enough.
- **Grouped by the key:** the query groups by the table's key
  (`GROUP BY u.id`, or a window's `PARTITION BY u.id`), and that key really
  is unique in the table.
- **In both:** each joined row is one row of the table joined on that key. A
  second join that repeats the rows again (the items of each order) still
  fails, and so do a join on that key to a CTE or subquery, whose own rows
  may already repeat, and a `LEFT JOIN` that counts a row with no match as 1.

A percentage or other ratio over such a `COUNT` still fails. `SUM(CASE WHEN
p.score > 5 THEN 1 ELSE 0 END) / COUNT(u.id)` can be meant as a share of
posts or of users, and the SQL is the same, so the fix names both.

**What this can hide:** "how many users called Ann have posts?" written as
`COUNT(u.id)` passes when there is one Ann, and returns her number of posts.
In a very small table, a category can still look like a name. `verify` and
`--json` say what was counted; the hook, which speaks only about findings,
doesn't. A view counts as a table here: if the view itself repeats orders,
`one per … row` counts the repeats.

```
Result       ann.sql on shop (sqlite): users rows repeat after the join (2 joined rows for 1 distinct users (id)) and COUNT(u.id) counts joined rows, one per orders row (the WHERE picks one users row), the total covers rows, …
```

**Window functions.** Ranking and navigation functions (`ROW_NUMBER`,
`RANK`, `LAG`, `FIRST_VALUE`, …) add nothing up, so the check ignores
them. `SUM`, `AVG`, `COUNT`, `STDDEV` or `VARIANCE` (and their
`_SAMP`/`_POP` forms, MySQL's `STD`, T-SQL's `STDEV`, `STDEVP`, `VAR`,
`VARP`) used as a window over a whole partition
(`OVER (PARTITION BY …)` or `OVER ()`, no `ORDER BY`, no frame; a named
`WINDOW` too) is checked like a grouped aggregate, with the partition as
the group:

```
w.sql [result/join-fanout] inst rows repeat after the join: 7 joined rows for 3 distinct inst (uuid) per partition, so they are counted 2.33 times each on average; AVG over inst (a window, PARTITION BY m.status) is weighted toward the repeated rows (fix: pre-aggregate the joined table to one row per inst key (i.uuid) in a CTE or subquery before the join)
```

Not checked, with the reason: a running or framed window aggregate (each
row adds up a different set of rows), and a window aggregate in a query
that also groups (`SUM(SUM(x)) OVER ()`), which adds up the groups, not
the table's rows; the grouped aggregates beside it are checked. `STDDEV`
and `VARIANCE` are weighted by repeated rows as `AVG` is, and say so. `MIN`,
`MAX` and `COUNT(*)` aren't measured, as a window or grouped. An `AVG`
over a table whose key is in the `GROUP BY` or `PARTITION BY` passes: each
group holds one of its rows, so the average is that row's value (not
`STDDEV` or `VARIANCE`: the sample forms give NULL for one row and 0 for
its repeats). A window
beside a function TrueQuery doesn't know isn't measured: the function may
be an aggregate.

**CTEs, derived tables and set operations.** Each `SELECT` with both a
join and an aggregate is checked on its own: the main query first, then
each CTE, derived table (in `FROM` or `JOIN`) and `UNION`, `INTERSECT` or
`EXCEPT` branch, in the order they are written. The line and `--json`
(`scope`) name it:

```
inline query [result/join-fanout] orders rows repeat after the join in the CTE `st`: 9 joined rows for 6 distinct orders (id) per group, so they are counted 1.50 times each on average; SUM over orders counts some orders more than once (fix: the join only filters orders: use WHERE EXISTS (SELECT 1 FROM order_items …) instead of the join)
```

When other `SELECT`s are measured too, the main query's lines say "in
the main query"; `--json` has `scope` on every line ("the main query"
for the main one). At most 4 per query; the rest are named under "Not
checked", the first 3 by name (`6 more scopes not checked: limit of 4
(the CTE `c5`, the CTE `c6`, the CTE `c7` and 3 more)`). The CTEs a
`SELECT` reads are carried into its counting query.

A CTE, derived table or branch is measured only when one of its totals
reaches the answer over all of its rows. Otherwise it is named as not
checked, with the reason:

- "the outer query keeps only some of its rows": a `SELECT` between it
  and the answer has a `WHERE`, `HAVING` or `QUALIFY` that reads more
  than its totals, a `LIMIT`, `TOP`, `FETCH` or `OFFSET` not ordered by
  its totals alone, or `DISTINCT ON`; or it is joined to it on anything
  but equalities of its group (or partition) columns, or joined to it by
  a comma, `CROSS`, `NATURAL`, `SEMI` or `ANTI` join; or an inner join (or
  a `LEFT JOIN` with the scope on the right) pairs it with a filtered
  side: a CTE or derived table with a `WHERE`, `HAVING`, `QUALIFY`,
  `LIMIT` or `DISTINCT ON`, a total over no groups, `VALUES`, a `SELECT`
  with no `FROM`, or a join `ON` that compares with a literal or uses `IN`
  or `EXISTS`; or it is an `INTERSECT` or `EXCEPT` branch.
  `WITH pu AS (… GROUP BY u.id) SELECT s FROM pu WHERE id = 3` is this
  case, and so is `… FROM pu JOIN vip ON vip.id = pu.id` with `vip` a
  filtered CTE: `pu` may repeat rows for other users, and the answer is
  still right. A scope that is the preserved side of a `LEFT`, `RIGHT` or
  `FULL` join, or joined on its group to a base table or an unfiltered
  CTE, stays measured. The trade-off: an inner join to a table that lacks
  some of the scope's keys also keeps only some of its rows, and isn't
  detected.
- A condition or an ordering on the totals themselves keeps the scope
  measured when the totals are also in the output:
  `SELECT id, s … WHERE s > 100`, `SELECT id, s … ORDER BY s DESC LIMIT 1`
  (every group's total decides the answer). An output alias of a total
  counts in a `WHERE`, `HAVING` or `QUALIFY` only when no column of the
  `FROM` item has the same name (`SELECT pu.s AS id FROM pu WHERE id = 3`
  filters on `pu.id`). Such a condition keeps the check on even when it
  happens to keep only groups without repeats (`WHERE s < 100` can leave
  out exactly the user whose orders repeat): the check measures every
  group, as it does on the main query, whose `HAVING` the counting query
  doesn't apply. Likewise a `HAVING` in a measured CTE or derived table
  itself isn't applied to its counting query (`… GROUP BY u.id HAVING
  COUNT(*) = 1` is still measured over every group).
- "its total isn't used in the answer": an unused CTE, or one whose total
  the outer query doesn't read (or reads only in `WHERE`). A total that
  only chooses the rows without being selected is this case today:
  `SELECT id FROM pu ORDER BY s DESC LIMIT 1` and
  `SELECT id FROM pu WHERE s = (SELECT MAX(s) FROM pu)`.

Also not checked, with the reason: a `SELECT` that reads a column of an
outer query (DuckDB's implicit `LATERAL`), a `LATERAL` subquery or
`APPLY`, one that reads a CTE defined after it, one that reads a name
that is a CTE elsewhere in the query, and one with a subquery in its
`SELECT` list. A query whose `WITH` is `RECURSIVE` isn't checked at all.
Subqueries in `WHERE` aren't looked at.

`GROUP BY ALL` is read as the `SELECT` list's other columns. `ROLLUP`,
`CUBE` and `GROUPING SETS`, and a window that partitions by a name from
its own `SELECT` list, are named as not checked. The budget of 40 extra queries
and the time cap are shared by the whole query; the CTEs, derived tables
and branches run after the checks on the final result.

`result/value-not-in-column` looks at every comparison of a table's column
with a string literal (`=`, `IN`, `LIKE`, in WHERE, ON, CASE WHEN or a
FILTER clause), even when the query returned rows. If no row holds the
value, it says so, and prints (on screen only) up to 10 of the column's
most common values, so the agent can fix the literal. A value in an `IN`
list with more than one value isn't flagged when another value in the
same list occurs (`gender IN ('F', 'Female')` is a defensive list), unless
the column holds that value in a different case the list doesn't name
(`status IN ('Refunded', 'cancelled')` over `refunded` is still flagged),
or the query returned no rows. The trade-off: a typo or wrong code next
to a value that does occur (`country IN ('US', 'UK')` over `GB`) is no
longer a finding; `verify --query` names it on screen as a note. Only
`IN` lists count: `status = 'a' OR status = 'b'` is two comparisons. A `pii: true`
column's values are never shown, and none goes into the evidence log, the
session, the receipt or `--json` (unless `--rows`):

```
women [result/value-not-in-column] no row in members has gender = 'Female' (fix: use a value gender actually holds (look at its values), or, if none is right, say the answer is zero or empty to the user)
  values in members.gender: 'F' 20 · 'M' 20
```

`result/null-input-column` flags a column the query filters, joins,
groups, sorts or aggregates on when the table has rows but none has a
value in that column. Both checks look at most at 8 literals and 10
columns per query, within the time cap and a budget of 40 extra queries
per verify for all the result checks together; whatever a cap cut is
listed under "Not checked", with the reason. The evidence record says
how many extra queries ran and how long they took (`probes`).

### Who can waive a finding

It depends on who owns the truth behind it.

- **TrueQuery's own guesses**: `result/join-fanout`,
  `result/empty-result`, `result/all-null-column`,
  `result/value-not-in-column`, `result/null-input-column`, a grain the
  agent gave with `--grain`, and `verify --reconcile`'s flag mode. The
  user can accept
  one with the narrowest ignore,
  `truequery ignore add result/<rule> <path:line> --reason "..."` (or
  `--allow-result` for `--sql`). It is printed as
  `(ignored: <reason>, added with truequery ignore add)`, and the receipt
  lists it under `Ignored` as an override, not a pass.
- **Findings from a declaration**: `result/metric-reconciles` (a metric in
  `metrics/`), `result/duplicate-output-grain` when the grain is a
  contract's key (the file's name, `built_by` or `--dataset`), and
  `result/row-reconciliation` from a contract's `reconciles_with`. Each
  carries the id of what it checks against: `metric:<name>`,
  `contract:<dataset>:key` or, one per entry,
  `contract:<dataset>:reconciles_with:<against>`. No ignore hides one, and `--allow-result`
  doesn't cover one. `truequery ignore add ... --declaration <id>` (required
  for `result/metric-reconciles`) only files a request: the finding stays
  open, counts under `Found` and keeps the exit code, and the receipt says
  so. An ignore entry names one declaration; one without a declaration
  never matches a declared finding.

```
Waiver       result/metric-reconciles on models/q.sql (metric:revenue): waiver requested with truequery ignore add, not approved by the owner: user: gross for the board pack
```

The owner approves an exception in the file that declares the fact, with
a reason and an end date. `check: key` covers the contract's key as the
grain, and `check: reconciles_with:<against>` one `reconciles_with`
entry (it must name one); `files:` (optional) lists the files it covers, one path each (no
wildcards); `expires` is a date, read in UTC, after which the exception
no longer applies (`contract validate` warns when it is more than a year
ahead):

```yaml
# contracts/orders_wide.yaml
exceptions:
  - check: key
    files: [models/orders_wide.sql]
    reason: "Dana (data lead): one row per item until the rebuild"
    expires: 2027-03-31
# metrics/revenue.yaml (a metric's exception takes no check)
exceptions:
  - reason: "Finance: gross revenue for the board pack"
    expires: 2027-01-31
```

A finding an exception covers is `excepted`, not a failure (exit 0 for
it); an expired one stays open and says so. The receipt never says who
wrote an exception: when the file that declares it differs from git's
`HEAD` or isn't tracked yet, the line adds "in an uncommitted change:
confirm with the owner that they wrote it" (the exception still applies):

```
Excepted     result/metric-reconciles on models/q.sql (metric:revenue): exception in metrics/revenue.yaml: Finance: gross revenue for the board pack, expires 2027-01-31
models/q.sql [result/metric-reconciles] the query gives 25,599, but revenue as metrics/ defines it gives 23,800 for the same slice (metric:revenue, linked: an output column has its name); the exception in metrics/revenue.yaml expired on 2027-01-31 (fix: …)
```

A flag adds a check and never replaces a declared one: with `--grain`,
the contract's grain is still checked, and `--metric` runs beside every
metric an output column is named after. When a file is only named like a
dataset it doesn't build, the fix is declaring which files do, not an
ignore: the owner adds `built_by:` to the contract (see
[Databases](databases.md)). A link by name is easy to lose: a copy of the
file under `tests/`, or an output column renamed, isn't compared any
more; `built_by:` names the files for good. A contract or metric file
that isn't valid is named under `Not checked` (and by the hook, once a
session) instead of its checks silently not running. Each entry of a
contract's `reconciles_with` is its own declaration,
`contract:<dataset>:reconciles_with:<against>`: a request names one
entry and leaves the others alone, and an exception with `check:
reconciles_with:<against>` covers that entry only (see
[Databases](databases.md#5-the-commands)). The static contract checks (`contract/…`, `sem/…`, off by default) keep
the plain line ignore.

The receipt (`truequery review` and `verify --query`), the MCP tools'
first line and the hook's end-of-turn message also name every file under
`contracts/`, `metrics/` and `.truequery/ignores.json` that differs from
git's `HEAD` (changed, deleted, renamed or not tracked; read with local
`git status`, nothing outside the project) or changed since the agent
session's first hook event:

```
Changed      not committed: metrics/revenue.yaml (deleted); during the last agent session: .truequery/ignores.json (new) (declarations and waivers: confirm with the owner)
```

Outside a git work tree only the session's changes are named; with no
hook session either, there is nothing to compare with, and no line.
Inside a git work tree, changes are also found by comparing these files
with the last commit (`git status`, read-only and local), so an edit
made before the session's first hook event, or with no hook at all, is
seen. Outside git, only the session's changes are seen: a change made
before the session's first hook event (in Claude Code with the plugin,
the session's start, in a folder with a `DATA.md`; otherwise an edit, a
`sqlite3` command, or the end
of a turn) isn't, and with no hook an exception the agent wrote
gets no "uncommitted" note. A file git ignores (`metrics/` listed in
`.gitignore`) is never seen as changed.

Your own config (`~/.config/truequery/config.yaml`, or
`$XDG_CONFIG_HOME/truequery/config.yaml`) holds `allow_write_role`,
`mysql_functions`, `facts_values` and your rule settings, so a change to it during an
agent session is named in the same places. At the session's first hook
event (in Claude Code with the plugin, when the session starts, before
the agent does anything, in a folder with a `DATA.md`) the hook keeps a fingerprint of it in
`.truequery/session.json`: a hash of the file, its top-level setting
names and a hash of each one's value, never its text or a value. The
receipt then names the settings that changed since (names only, never
values):

```
Changed      your config (~/.config/truequery/config.yaml) changed since the last agent session started: allow_write_role (added), mysql_functions. Check that you made these changes yourself.
```

A config that was created, deleted, can't be read or isn't valid YAML any
more gets its own wording (an invalid config also stops `review` and
`verify --query` with its own error, as before). Rewriting a setting
another way (the same `mysql_functions` in another order or case, a
folder with a trailing `/`) is "edited, but no setting in it changed";
restoring the exact bytes says nothing. The settings TrueQuery reads
(`allow_write_role`, `mysql_functions`, `facts_values`, `rules`,
`hook_result_checks`, `interrupt_edits`, `version`) are always named; other names are named up
to 10, and a name that isn't plain letters, digits, `_`, `.` or `-` is
only counted. With no hook session (a terminal, CI, MCP without hooks)
nothing is said: the file has no git history to compare with. Nothing is
said either when the receipt reads a different config file than the hook
did (another `HOME` or `XDG_CONFIG_HOME`). Where no session-start event
runs (Muse Code and Codex aren't tested with it yet, and `truequery
install` doesn't add one), a change made before the session's first hook
event isn't seen, unless that event itself writes the config (an edit
tool, or a shell `>`/`tee` into it), which is then named as "edited
before TrueQuery first looked at it". This is a tripwire, not a lock:
the record sits in the project folder, which the agent can write. So
when a session takes it, the hook also writes a small marker outside the
project, in your cache folder (`$XDG_CACHE_HOME/truequery/sessions/`, else
`~/.cache/truequery/sessions/`): the session id, a hash of the project's
path and the time, never config text or values (never through a link;
markers older than 7 days are removed; one marker per project folder,
for its latest session). If the record is then deleted or emptied (a
damaged one is named as above), the hook doesn't take it again in
silence, and the receipt, the end of the turn and the MCP first line say
so instead:

```
Changed      the session record (.truequery/session.json), written by TrueQuery earlier in the last agent session, is missing or emptied, so changes to your config since then can't be checked, and changes to contracts, metrics and ignores only against git's last commit, if any. Check that you made any such changes yourself.
```

An older TrueQuery that rewrites the record (an MCP server pinned to an
older version, or an older `truequery` on your `PATH`) drops what it
doesn't know, including TrueQuery's own stamp. A record without the stamp
is named once as "rewritten without TrueQuery's own stamp", with the
version to update to, whatever removed the stamp, and a new record
starts. The hook names each case once per session: if a record loses
its stamp again in that session, it isn't named again, and changes made
in between can't be checked. A missing record isn't taken again, so the
receipts go on naming it until the session ends.

Nothing is said with no marker (no hook session, a marker older than 7
days, or one removed from the cache too), when the record belongs to a
newer session than the marker (a session that hasn't taken its own yet),
or when the harness gives no session id (sessions can't be told apart).
Two agent sessions at once in the same folder share one record and one
marker: the later one replaces the earlier one's, so the earlier session
can be told its record is missing although nobody removed it.

With `--json`, `review` (in its receipt) and `verify --query` carry `user_config_changed` (setting
names only) and `session_record` (`missing` or `older`). Like the line
for declarations, it is a notice: exit codes don't change.

### Run by the hook (`hook_result_checks`)

On by default, for SQLite databases that `DATA.md` declares. The hook
runs the same result checks itself, so the agent doesn't have to run
`truequery verify --query`. `hook_result_checks: false` in the `DATA.md`
tq-config (or in `~/.config/truequery/config.yaml`) turns it off; then
the end of the turn asks the agent to run `verify --query` instead, as
before. It never runs against Postgres, and nothing changes for a
project whose `DATA.md` declares no SQLite or DuckDB database.

DuckDB is checked the same way where DuckDB is installed with the
checker (`truequery[data]`). The plugin's own hook doesn't install it:
unless the Python it runs on already has DuckDB, a DuckDB query is left
to `truequery verify --query`, and the end of the turn still asks for
it. The plugin's shell hook also lets a `duckdb` command through only
when `hook_result_checks: true` is set, so it costs nothing by default.
The shell hook reads the setting from the first tq-config block of
`DATA.md`, as the checker does, and only from a line that starts with
the key.

- **After a shell command** that runs a query with `sqlite3` or `duckdb`
  against a database `DATA.md` declares under `connections:`: a `.sql`
  file (`sqlite3 db.sqlite < q.sql`, `sqlite3 db.sqlite ".read q.sql"`,
  `cat q.sql | sqlite3 db.sqlite`, `duckdb shop.duckdb -f q.sql`,
  `duckdb shop.duckdb -c ".read q.sql"`), or inline SQL
  (`sqlite3 db.sqlite "SELECT …"`, `duckdb shop.duckdb -c "SELECT …"`, a
  heredoc). The database path must lead to the declared file; any other
  database, a `psql` command, a dot-command, a `PRAGMA` or anything the
  read-only gate refuses is left alone.
- **At the end of the turn**, for a `.sql` file the agent wrote that was
  never checked, or changed since its last check, when the default
  connection is SQLite or DuckDB: the hook checks it instead of asking
  the agent to run `verify --query`.

**Not checked yet:** a shell string or a `.sql` file that holds more
than one statement (`sqlite3 db.sqlite "SELECT …; SELECT …"`, which is
how agents often look at data), and dot-commands other than `.read`
(`.schema`, `.tables`, `.mode`, …). The end of the turn still asks for
`verify --query` on a `.sql` file the hook couldn't check.

It speaks only when a check finds something: the same finding lines
`verify --query` prints, the `values in …` hints (never for a `pii`
column), and one line saying what to do. It never shows the result
rows. A clean query gets no message. A file's check is recorded in the
session like a `verify --query` run (the same attempt count and retry
cap), and the evidence log gets the same record, with `"by": "hook"`;
an inline query is recorded in the evidence log by a hash of its text
only, and what the hook says about an inline text is said once per
session (per connection). One shell command gets at most 5 queries
checked; when there are more and something was said, one line says how
many weren't checked. A command longer than 64 KB isn't read at all. A
quoted value in a message is cut to 80 characters. After an inline
query, an all-NULL column is a finding only when the query computes it
(an aggregate or any expression) or sorts by it: a bare column the
query passes through is already in the agent's own output. An inline
query that returns no rows is a finding only when one `WHERE` condition
that looks up a value (`=`, `IN` or `LIKE` against a literal) matches no
row of its table: a misspelled value is the likely cause. A zero from a
`NULL` test, a range, `<>`, a combination of conditions or a join isn't
reported on an inline query, because an agent looking at the data often
expects it. The trade-off: a wrong join key on an inline query gets no
signal. A `.sql` file with no rows is still a finding in every case. At the retry
cap, a finding from the hook's own check is still said, once, with the
cap message, without blocking.

Silence from the hook means no finding was reported. It does not mean
the query was checked: a cap, the read-only gate, a missing DuckDB, a
command it can't read, an undeclared database or a text it already
checked all leave it silent too. The receipt says which: see below.

Each hook event has one time cap of 5 seconds for the query and all the
checks' own queries, plus the row cap and the budget of 40 extra
queries. When a cap stops a check, or the hook can't run the query, it
says nothing after a shell command, and at the end of the turn it asks
the agent to run `truequery verify --query`, as it does with the setting
off (for a file whose checks a limit stopped, it says so and asks the
agent to tell the user what wasn't checked; for a `reconciles_with`
comparison it couldn't decide, it points at the contract instead). After
a cap (or such a comparison), later shell runs of the same file text
aren't checked again: they would stop the same way. Postgres and MySQL are never read by a hook. The hook's Python has DuckDB only
when you installed the `data` extra into it, so with the plugin's own
hook a DuckDB connection usually gets no hook check: the end of the turn
then asks for `verify --query`, which can fetch the reader.

### In the receipt

When `DATA.md` declares a database, `truequery review`'s receipt covers
each `.sql` file it reviews that the agent touched this session or that
was checked against the data. It says whether the file's current text
was checked, and by what (the hook or `verify --query`), with its open
result findings and any override. Files that weren't checked are listed
with the reason:

```
Result       checked against the data: answer.sql (by the hook, no findings); totals.sql (by verify --query, open: result/join-fanout)
Result       the hook also checked 2 queries run inline with sqlite3 or duckdb
Found        no static findings · 1 open result finding (see Result)
Not checked  results against the data: draft.sql (changed since its last check); q3.sql (the hook couldn't check it: the query couldn't run); run `truequery verify --query <file>` on each read-only query before giving a number from it
```

- **An override isn't a pass.** A finding hidden by `truequery ignore` or
  `--allow-result` shows as `overridden, not fixed: <rule>`. A waiver
  requested with `truequery ignore add` shows as
  `waiver requested with truequery ignore add, not approved by the owner`
  with the finding still open; one the owner approved, as `excepted by the
  owner` with the file and the end date.
- **A capped check isn't a check.** A check that a time or query limit,
  or a failed query, stopped before every check ran is listed under
  `Not checked`.
- **No `verify --query` advice where it can't run.** A Jinja template
  (`dbt compile` first) and a statement that isn't a read-only query get
  their own reason instead.

These lines come from `.truequery/session.json` (the last agent
session). They hold file and rule names only, never a value from the
data. `--json` has them under `receipt.result_checks`.

## Install it on its own

```bash
pip install truequery          # or: uv tool install truequery
uvx truequery detect path/to/code/   # or run it without installing
```

That installs `truequery` and the short alias `tq`. If another tool in the
same environment already provides a `tq` command, use `truequery`. Contributors working from a
clone can install the local engine instead, from the repo root:

```bash
uv tool install ./plugin/engine
```

## You control the rules

Every rule can be switched on or off, moved between the per-edit and
end-of-turn checks, or given a different severity: per project in
`DATA.md`, or for yourself in `~/.config/truequery/config.yaml`.

```bash
truequery rules                             # what's on, and where each setting came from
truequery rules sql/accidental-cross-join   # one rule: what it means, with a proof
truequery rules set sql/between-date-on-timestamp --enabled off
```

Two more settings sit next to `rules:`: `interrupt_edits: false` keeps
per-edit findings for the end of the turn, and `hook_result_checks: false`
stops the hook from checking query results itself (see above). Agents never change rule settings: the skill forbids it, and if settings
change during a session, the agent is told to check with you. An agent may
only ignore a single line, and must give a reason
(`truequery ignore add <rule> <path:line> --reason "..."`); a result
finding from a contract or a metric takes no ignore at all (see
[Who can waive a finding](#who-can-waive-a-finding)). Every rule
earns its place on precision: one that misfires gets fixed or switched off
by default.

## All 41 checks

`immediate` checks run after every edit; `stop` checks run at the end of the
turn. Checks that are off by default aren't yet precise enough to run
unasked; switch them on with `truequery rules set`.

| Rule | Default | Build severity | What it catches |
|---|---|---|---|
| `dq/expected-absence-counted-as-missing` | off (stop) | error | Missing-data counts exclude statuses the contract says are absent on purpose |
| `dq/undeclared-status-value` | off (stop) | error | Compare a status column only to values its contract declares |
| `dq/uniqueness-key-no-duplicates` | off (stop) | error | Declared keys carry a zero-duplicate uniqueness check |
| `ingest/declare-source-freshness` | off (stop) | warning | Every ingested source declares a freshness threshold |
| `model/unique-key-merge-key` | on (stop) | error | Incremental merge models declare a non-null unique merge key |
| `orch/explicit-catchup-policy` | off (stop) | warning | Scheduled DAGs set catchup explicitly |
| `py/pandas-dedupe-unstable-sort` | on (stop) | warning | Dedupe after a sort with a unique tiebreaker or a stable sort |
| `py/pandas-fillna-zero-on-money` | off (stop) | warning | Don't fill missing money amounts with 0 |
| `py/pandas-groupby-dropna` | off (stop) | warning | Say what happens to missing group keys with dropna= |
| `py/pandas-groupby-first-mixes-rows` | on (stop) | warning | Pick whole rows per group, not groupby().first() / .last() |
| `py/pandas-merge-validate` | off (stop) | warning | State the expected cardinality of every merge with validate= |
| `py/pandas-no-chained-assignment` | on (immediate) | error | Change a DataFrame in one step on the DataFrame itself, never through a chain |
| `py/pandas-no-row-loop-mutations` | on (stop) | error | Never write to the row of an iterrows() loop |
| `py/pandas-read-csv-contract-dtype` | off (stop) | warning | Read a contracted file's string keys as strings |
| `py/pandas-to-sql-replace` | on (stop) | warning | Load into an existing table without to_sql(if_exists="replace") |
| `py/pandas-write-mode-violation` | off (stop) | error | Write an output the way its contract says it's written |
| `sem/metric-drift` | off (stop) | error | A column named after a metric in `metrics/` computes it as declared |
| `sem/relative-path-base-mismatch` | off (stop) | error | Normalize paths with different declared bases before comparing them |
| `sem/timezone-mismatch` | off (stop) | error | Convert timestamps with different declared time zones before comparing them |
| `sem/unit-mismatch` | off (stop) | error | Convert columns with different declared units or currencies before combining them |
| `sql/accidental-cross-join` | on (stop) | error | Every join of two tables carries an explicit join predicate |
| `sql/average-of-ratios` | off (stop) | warning | Aggregate a ratio as SUM(numerator) / SUM(denominator), not AVG of row ratios |
| `sql/between-date-on-timestamp` | on (stop) | warning | Filter timestamps with a half-open range, not BETWEEN date literals |
| `sql/case-without-else-in-aggregate` | on (stop) | advisory | A CASE that feeds arithmetic or an aggregate states its ELSE |
| `sql/count-star-after-left-join` | on (stop) | error | Count child rows with COUNT(child.key), not COUNT(*), after a LEFT JOIN |
| `sql/distinct-dedup-bandaid` | off (stop) | warning | SELECT DISTINCT never stands in for a grain fix |
| `sql/group-by-bare-column` | on (stop) | warning | In engines that allow it, GROUP BY queries never project bare ungrouped columns |
| `sql/insert-explicit-column-list` | on (stop) | warning | INSERT INTO names its target columns |
| `sql/integer-division-truncation` | on (stop) | warning | Divide integers only after casting to a non-integer type |
| `sql/keyset-pagination` | off (stop) | warning | Paginated reads use keyset seeks, not OFFSET |
| `sql/left-join-null-rejecting-where` | on (immediate) | warning | Filters on the nullable side of an outer join live in ON |
| `sql/limit-requires-order-by` | off (stop) | warning | Every LIMIT carries an ORDER BY |
| `sql/natural-join-explicit-keys` | on (stop) | warning | Joins name their keys explicitly, never NATURAL JOIN |
| `sql/negative-filter-drops-nulls` | off (stop) | warning | Negative filters on nullable columns state what happens to NULLs |
| `sql/nondeterministic-merge-keys` | on (stop) | error | Merge and dedupe keys never use nondeterministic functions |
| `sql/not-in-nullable-subquery` | on (stop) | error | NOT IN is never used against a nullable subquery |
| `sql/null-equality-comparison` | on (immediate) | error | Test for NULL with IS NULL, never with = NULL or <> NULL |
| `sql/row-number-dedupe-tiebreaker` | on (stop) | warning | ROW_NUMBER dedupe orders by a unique tiebreaker |
| `sql/set-operation-column-position` | off (stop) | error | Set-operation branches align columns explicitly by position |
| `sql/unguarded-update-delete` | on (immediate) | error | UPDATE and DELETE always carry a filter or an explicit full-table guard |
| `sql/union-all-default` | off (stop) | warning | Bare UNION states its dedup intent; UNION ALL is the default for appends |
