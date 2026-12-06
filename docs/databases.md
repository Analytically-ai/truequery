# Databases: Postgres, read-only

TrueQuery can read a Postgres database to draft contracts from it and to
check its tables against them. It can't change anything there: it checks
the role, runs every query in a read-only transaction, and lets only one
SELECT through.

## 1. Install the driver

```
pip install "truequery[postgres]"
```

This adds `psycopg` 3. Only the database commands (and the MCP tools that
run them) load it; the checker and the hooks never do. Without it, a command that needs
Postgres prints the line above and exits 2.

## 2. Make a read-only role

TrueQuery refuses a role that can write. Ask an administrator to run, once
per schema TrueQuery should read:

```sql
CREATE ROLE truequery_ro LOGIN PASSWORD '…';
GRANT CONNECT ON DATABASE "shop" TO truequery_ro;
GRANT USAGE ON SCHEMA "shop" TO truequery_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA "shop" TO truequery_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA "shop" GRANT SELECT ON TABLES TO truequery_ro;
```

`ALTER DEFAULT PRIVILEGES` covers tables made later by the role that runs
it.

On every connect, TrueQuery asks Postgres what the role can do:

- superuser, or BYPASSRLS;
- `has_table_privilege(…, 'INSERT,UPDATE,DELETE,TRUNCATE')` on every
  table, view and foreign table outside the system schemas. This sees
  writes granted through membership in another role and through
  `pg_write_all_data`, which `information_schema` grants miss;
- CREATE on any schema, or on the database.

If any of these is true, it stops (exit 2), says what the role can do (such
as "it can change 1 table through its membership in another role", with no
table names) and prints the SQL above.

**A local development database.** If you connect as `postgres` to a
database on your own machine, add `allow_write_role: true` to that
connection. TrueQuery then goes ahead, still in a read-only transaction
and still through the gate, and every run and receipt says "connected as a
role that can write; reads only, in a read-only transaction".

## 3. Declare the connection

In `DATA.md`'s `tq-config` block:

```yaml
connections:
  shop_pg: {kind: postgres, dsn_env: SHOP_PG_DSN}
```

and in your shell or CI secrets:

```
export SHOP_PG_DSN="postgresql://truequery_ro@db.internal:5432/shop"
```

`DATA.md` is committed, so the connection string stays in the environment.
TrueQuery refuses a password, token or `user:pass@` URL written in
`DATA.md`. The password itself can also live in `PGPASSWORD` or
`~/.pgpass`, as for `psql`.

**From dbt.** If you already have a dbt profile:

```yaml
connections:
  shop_pg: {kind: postgres, dbt_profile: {profile: shop, target: dev}}
```

TrueQuery reads `$DBT_PROFILES_DIR/profiles.yml` (else
`~/.dbt/profiles.yml`). It resolves only `{{ env_var('NAME') }}` and
`{{ env_var('NAME', 'default') }}`. Any other template (`{{ var(…) }}`, a
filter, `{% if %}`) is refused with the key's name: no Jinja runs.

## 4. What TrueQuery runs, and what it never does

It runs:

- catalog queries (`pg_catalog`), to check the role and read the schema;
- the contract checks that `truequery verify` compiles: counts, NULL
  checks, duplicate keys, accepted values, time zones, freshness. Each is
  a single SELECT;
- with `truequery verify --query`, your query, then the result checks'
  own counting queries, all in one read-only, repeatable-read transaction,
  so they see the same snapshot; together they share the time cap
  (`verify_query: {timeout_ms}`) and the row cap, and the checks run at
  most 40 counting queries of their own per verify (catalog lookups
  for columns and keys aren't counted).

Every session sets `default_transaction_read_only=on`, a statement timeout
(15 s per query), a 2 s lock timeout and an idle-in-transaction timeout,
and rolls back after each query. The read-only gate refuses anything but
one SELECT before it reaches the server: no INSERT, UPDATE, DELETE or DDL,
no data-modifying `WITH`, no `COPY`, `SET`, `pg_sleep`, `set_config` or
`dblink`.

It never writes to the database, never prints a password, and never
prints a data value in an error: errors keep their class and SQLSTATE
(`InvalidTextRepresentation [22P02]`) and drop the quoted values. Like
local data, a failed key check names at most five key values, and none
for a `pii: true` column.

## 5. The commands

**Draft contracts from the catalog:**

```
truequery init --from-db shop_pg --schema shop --tables orders,users
```

It writes one draft contract per table in `contracts/`, with
`location: {connection: shop_pg, relation: shop.orders}`, keys from the
primary and unique keys, `nullable` from NOT NULL, `time_zone: UTC` for a
`timestamptz`, and a question for a plain `timestamp` and for columns
whose names look personal (`pii: true`). It reads no rows and never
overwrites a contract. The questions go to the `/truequery init`
interview.

**Check the data:**

```
truequery verify            # every contract with data TrueQuery can read
truequery verify orders     # one dataset
```

Tables on a connection get the same checks, lines and
`.truequery/evidence.jsonl` records as local files. Exit codes: 0
verified, 1 the data breaks a contract, 2 an error (such as a refused
role), 3 some data not verified.

**Compare the catalog with the contracts:**

```
truequery verify --schema [--connection shop_pg]
```

Per table: columns missing from the table or from the contract, type and
NOT NULL differences, a key the contract declares that the database
doesn't enforce, and the other way round. Exit 1 on a difference. It reads
no rows.

**Check what a query returns:**

```
truequery verify --query models/revenue.sql [--connection shop_pg] [--grain user_id]
truequery verify --sql "SELECT …"
```

The role check runs first, then the read-only gate, then the query and the
result checks (a join that repeats rows, a duplicate grain, an empty
result, an all-NULL column, a string literal no row holds, an input column
NULL in every row), as on SQLite and DuckDB. Zero rows is a finding by
default; `--allow-empty` accepts it for an assertion query, and files
under a `tests` or `test` folder are skipped (see
[The checker](checker.md#checks-on-a-querys-result)). Table names resolve
as Postgres resolves them: `shop.orders` as written, a bare `orders`
through the role's `search_path`. Keys come from a confirmed contract,
else the table's primary or first unique key. A `.sql` file named after a
confirmed contract's dataset (`orders_daily.sql` and `dataset:
orders_daily`) is held to that contract's first key with no `--grain`. Not for a file
under `tests/`, nor one that reads a table of the same name (it queries
the dataset rather than building it); when the result doesn't return the
whole key, that check isn't applied. The file name is matched against
the contract's `dataset` as written, so `dataset: analytics.daily_sales`
doesn't link `daily_sales.sql`. A contract can declare the link instead:
`built_by: [models/build_daily.sql]` holds exactly the listed `.sql` files
(paths from the project root) to its key, even one that reads a table of
the same name, and no file by its name; `built_by: []` says no file here
builds it. When a file is only named like a dataset it doesn't build,
that's the fix (the owner's), not an ignore. A link by name breaks
quietly when the file is copied under `tests/` or the metric's column is
renamed: `built_by:` names the files that build a dataset for good. A grain from a contract or a metric
comparison is the owner's: an agent can't ignore it, only file a request,
and the owner waives it with `exceptions:` in the contract or metric (see
[Who can waive a finding](checker.md#who-can-waive-a-finding)). It prints
up to 20 result rows, `pii: true` columns as `<pii>`.

With `--metric revenue`, or with no flag when a plain aggregate output
column is named after a metric declared on a table the query reads
(`SUM(...) AS revenue`, maybe inside `ROUND` or `COALESCE(…, 0)`; each
such column is compared, and `--metric` adds its metric beside them),
it also compiles `revenue` from `metrics/` for the
same slice, runs it read-only, and compares the two
(`result/metric-reconciles`, a warning when they differ). It runs only
when the query's GROUP BY is the metric's grain (or both are totals) and
its WHERE is an AND of `=`, `IN`, `<`, `<=`, `>`, `>=` and `BETWEEN` on the
contract's columns against literals; otherwise the receipt says why not.

**Compare two queries or tables:**

```
truequery verify --reconcile old.sql shop.orders [--keys id] [--measures amount] [--expect equal|subset|none]
```

Each side is a `.sql` file in the project or a table name. It compares the
row counts; with `--keys`, how many keys are on one side only (counted in
the database with `EXCEPT`, never by pulling rows); with `--measures`, each
column's total. `result/row-reconciliation` fails (exit 1) only when
`--expect equal` or `--expect subset` doesn't hold; without one it's a
summary. It shows at most 5 one-sided keys, none for a key column a
contract marks `pii`, and the evidence keeps counts only. The same gate,
caps and one read-only transaction as `--query`.

**Declared in a contract:** the owner of a dataset can say which table or
query it must agree with, and then no flag is needed:

```yaml
# contracts/order_summary.yaml
version: 2
dataset: order_summary
grain: one row per paid order
keys: [order_id]
reconciles_with:
  - against: raw.orders        # a table, or a .sql file in the project
    relation: subset_of        # required: equal, subset_of or superset_of
    keys: [order_id]           # optional; default: the contract's first key
    measures: [total_amount]   # optional: totals compared
    tolerance: {abs: 0.01}     # optional, measures only: abs and/or rel
```

`relation` has no default: a missing or unknown one makes the contract
invalid (`truequery contract validate` says so, and the contract isn't
used). `subset_of` means every key of this dataset is in `against`;
`superset_of` means every key of `against` is in this dataset; `equal`
means the same row count, no key on one side only, and the same totals.
For the two subset relations, totals are compared over the keys both
sides have. Keys are compared exactly, and totals too unless the owner
wrote a `tolerance`: a total matches when the difference is at most `abs`,
or at most `rel` times the larger total. A difference that is only
floating-point rounding is still a finding, and says so, with the
digits that differ. (YAML reads
`1e-9` as text: write `1.0e-9`.) Key and measure names are plain
column names (letters, digits, `_`); `against` is a table name or a
relative `.sql` path inside the project, not the dataset's own file, and
each `against` appears once per contract. When keys that look the same
don't match because their types differ (an integer `id` against a text
`id`), the finding says so, and its fix asks the owner which type is right
(a cast is one option).

It runs where the grain check links a file to a contract: `verify
--query`, `truequery_verify_query` and the hook's own checks, on the
`.sql` files the contract lists under `built_by:`, or, when it has none,
on a file named after its dataset (`order_summary.sql`), not under
`tests/`, not one that reads a table of its own name; when the result
doesn't return the key, it isn't applied. `--grain` or `--dataset` doesn't
turn it off. A contract that isn't valid is named under "Not checked" in
the `verify --query` receipt and by the hook. Each entry is one
`result/row-reconciliation` warning, with its own declaration id
`contract:<dataset>:reconciles_with:<against>`, that names both sides,
the direction and where it was declared:

```
models/order_summary.sql [result/row-reconciliation] 2 keys (order_id) of order_summary are not in raw.orders, but the contract says order_summary is a subset of raw.orders: every key of order_summary is in raw.orders (declared in contracts/order_summary.yaml reconciles_with by the owner) (contract:order_summary:reconciles_with:raw.orders) (fix: check which is wrong: if the query drops or adds rows it should not, change its filters and joins; if the query is right, ask the owner whether reconciles_with in contracts/order_summary.yaml holds (its relation, against or keys may be wrong, or the data changed), and do not edit it yourself)
  keys of order_summary not in raw.orders (order_id; 2 keys): 9001; 9002
```

When the contract differs from git's `HEAD` or changed during the agent
session, the citation adds "in an uncommitted change: confirm with the
owner that they wrote it", as an exception does.

The example keys (at most 5, none for a `pii` key column) and any totals
that differ are printed on stdout and in the hook's message, and are in
`--json` only with `--rows` (as `value_hints`); the evidence and
`session.json` keep counts.

It uses the same read-only gate, and runs after the other result checks,
on what they left of the probe budget and the time cap, so it never keeps
them from running. When the budget or the time cap stops it, or a side
can't be read, it is "not verified" with the reason, never a pass: the
review receipt lists the file as not checked, and the hook doesn't record
it, doesn't run the same text again after a shell command (Stop names
the file and what stopped it). When a comparison can't be decided for
another reason (an `against` file that isn't there, a key column a side
lacks), the review receipt says to check `against` and `keys` in the
contract or ask the owner: running it again won't decide it.

A declared comparison is the owner's, so no ignore hides it (see
[Who can waive a finding](checker.md#who-can-waive-a-finding)). An agent
can only ask, for one entry: `truequery ignore add
result/row-reconciliation <file:line> --reason "..." --declaration
contract:order_summary:reconciles_with:raw.orders` files a request; the
finding stays open, the other entries are untouched, and the receipt says
"waiver requested with truequery ignore add, not approved by the owner".
The owner excepts one entry in the contract:

```yaml
exceptions:
  - check: reconciles_with:raw.orders   # one entry, its against as written
    files: [models/order_summary.sql]   # optional
    reason: "Dana: the summary drops test orders until the rebuild"
    expires: 2027-03-31
```

An exception whose `check` names no entry makes the contract invalid. A
plain `ignore add result/row-reconciliation` (no `--declaration`) still
covers `verify --reconcile`'s own comparisons, which no one declared. No
`init` command writes `reconciles_with` (it's a business fact): an agent
may suggest a pair and ask the owner for the relation.

**Over MCP,** `truequery_verify_query`, `truequery_verify_schema`,
`truequery_verify_reconcile` and `truequery_verify` do the same, with the connection string only from the
MCP server's environment (`dsn_env`): see [MCP](mcp.md).

## 6. Not supported yet

- BigQuery and Snowflake.
