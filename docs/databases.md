# Databases: Postgres and MySQL, read-only

TrueQuery can read a Postgres database to draft contracts from it and to
check its tables against them. It can't change anything there: it checks
the role, runs every query in a read-only transaction, and lets only one
SELECT through.

MySQL works the same way, with the same commands: see
[MySQL](#mysql-read-only) below.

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
- CREATE on any schema, or on the database;
- CREATEROLE, CREATEDB or REPLICATION;
- membership (direct, through a group, inherited or through `SET ROLE`)
  in `pg_read_server_files`, `pg_write_server_files`,
  `pg_execute_server_program` or `pg_signal_backend`, which reach the
  server's files, its programs and other sessions.

If any of these is true, it stops (exit 2), says what the role can do (such
as "it can change 1 table through its membership in another role", with no
table names) and prints the SQL above.

**A local development database.** If you connect as `postgres` to a
database on your own machine, you can let TrueQuery use that user anyway.
Only you can: the setting lives in your own config
(`~/.config/truequery/config.yaml`, or `$XDG_CONFIG_HOME/truequery/config.yaml`),
keyed by the project's folder and the connection's name, so it never
applies to another project:

```yaml
allow_write_role:
  /Users/me/work/shop: [shop_pg]
```

Write the folder that holds `DATA.md` as a full path (no `~`). The
setting follows the connection's name: if `DATA.md` later points
`shop_pg` at another database, it still applies, so keep it for local
development databases only. TrueQuery then goes ahead, still in a
read-only transaction and still through the gate, and every run and
receipt says "connected as a role that can write; reads only, in a
read-only transaction".

`DATA.md` can't set this, because it is shared with the project: a
cloned repository could otherwise turn the role check off for whatever
connection string your environment holds. `allow_write_role: false` in
`DATA.md` changes nothing; `allow_write_role: true` on a Postgres or
MySQL connection is refused (exit 2) with the line to add to your own
config. SQLite and DuckDB files have no database user and are always
opened read-only, so there the line changes nothing: commands show a
one-line warning that it can be removed, and nothing else changes.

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
  (`verify_query: {timeout_ms}`, 15 s by default, at most 300000, five
  minutes) and the row cap, and the checks run at
  most 40 counting queries of their own per verify (the database's own
  lookups of columns and keys aren't counted; the catalog reads that tell
  which table a name is, for a key from a dbt test or measured facts, are).

Every session sets `default_transaction_read_only=on`, a statement timeout
(15 s per query), a 2 s lock timeout and an idle-in-transaction timeout,
and rolls back after each query. The read-only gate refuses anything but
one SELECT before it reaches the server: no INSERT, UPDATE, DELETE or DDL,
no data-modifying `WITH`, no `COPY`, `SET`, `pg_sleep`, `set_config` or
`dblink`, and none of the server's file access, signaling, backup,
recovery, replication, snapshot or statistics-reset functions
(`pg_ls_dir`, `pg_stat_file`, `pg_terminate_backend`, `lo_import`, …),
functions that run SQL given as a string (`ts_stat`, `crosstab`,
`xpath_table`, …) or
act outside the transaction (`http_get`, `pg_background_launch`). A name
written with Unicode escapes (`U&"…"`) is refused: write it plainly.

It never writes to the database, never prints a password, and never
prints a data value in an error: errors keep their class and SQLSTATE
(`InvalidTextRepresentation [22P02]`) and drop the quoted values. On a
server whose messages aren't in English (its `lc_messages` setting), an
error shows only its class and SQLSTATE. Like local data, a failed key check names at most five key values, and none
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
overwrites a contract. A table that a contract already describes, under
whatever file name and even if that contract isn't valid, gets no draft. The questions go to the `/truequery init`
interview. On SQLite and MySQL, `--measure` also counts the rows: see
[Measured facts](#measured-facts-sqlite-and-mysql).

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
up to 20 result rows, `pii: true` columns as `<pii>`. A version 1
contract marks columns in `pii:` at the top (`pii: [email]`) or under
`columns`. PIVOT is refused at any depth. Write one `SUM(CASE WHEN … END)`
or `COUNT(*) FILTER (WHERE …)` per value instead.

While a contract that mentions `pii` has a mistake in the file, every value
is hidden, for every table: the mistake can be in the line that says which
table or column is meant. The output names the file, and
`truequery contract validate` says what is wrong (`pii: false`, or the
word in a note, doesn't count). The same goes for a
`contracts/` folder that can't be read. What isn't a mistake can't be
seen: a table or column name that could be one but isn't yours
(`relation: main.poeple`, a column `emial:`) marks nothing, nor does the
word `pii` itself misspelt (`pi: true`), and only
`.yaml` and `.yml` files directly in `contracts/` are read. A view that
renames a marked column needs a contract of its own. A `UNION` of `SELECT *` from two
tables that list the same columns in a different order can show a marked
one: name the columns there.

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
MCP server's environment (`dsn_env`): see [MCP](mcp.md). `truequery_facts`
answers questions from [measured facts](#measured-facts-sqlite-and-mysql).

## MySQL, read-only

Every command above works on a `kind: mysql` connection: `init --from-db`,
`verify`, `verify --schema`, `verify --query` with every result check,
`--reconcile`, `--metric`, `reconciles_with`, `context`, and the MCP
tools. In MySQL a schema is a database: `--schema shop` reads the
database `shop`, and a relation is `shop.orders`.

**Install the driver:**

```
pip install "truequery[mysql]"
```

This adds PyMySQL (pure Python). Only the database commands and the MCP
tools that run them load it; the checker and the hooks never do. Without
it, a command that needs MySQL prints
`MySQL needs the driver. Run: pip install "truequery[mysql]"` and exits 2.
MySQL 8.0 or later; tested on 8.4 (CI also runs the MySQL tests on 8.0
and 9.1). MariaDB isn't supported yet: on connect TrueQuery reads the
server's version, and a MariaDB server is refused before anything else
runs ("the server is MariaDB 10.11.6, which TrueQuery doesn't support
yet. Supported: MySQL 8.0 and later.", exit 2).

**Make a read-only user.** As an administrator, once per database
TrueQuery should read:

```sql
CREATE USER 'truequery_ro'@'%' IDENTIFIED BY '…';
GRANT SELECT, SHOW VIEW ON `shop`.* TO 'truequery_ro'@'%';
```

Grant it no roles, and keep writing roles out of the server's
`mandatory_roles`.

**What the user check reads.** On every connect TrueQuery asks MySQL for
the user's grants (`SHOW GRANTS`) twice: with no role active
(`SET ROLE NONE`), and with every role it holds active (`SET ROLE ALL`).
MySQL expands the second through default roles, roles that aren't active,
mandatory roles and roles granted to roles. Then the session goes back to
the user's default roles. Grants count at every level: global (`*.*`),
database, table, column and routine. Read privileges are accepted:
`SELECT`, `USAGE`, `SHOW VIEW`, `SHOW DATABASES`, `SHOW_ROUTINE`, and
`REFERENCES` (it has an effect only with CREATE or ALTER, which are
refused). Everything else is refused, including privileges TrueQuery
doesn't know and any grant line it can't read:

| Privilege | Why it's refused |
|---|---|
| INSERT, UPDATE, DELETE, ALL | change data |
| CREATE, DROP, ALTER, INDEX, CREATE VIEW, CREATE ROUTINE, ALTER ROUTINE, CREATE TABLESPACE | change tables, views or routines |
| FILE | read and write files on the server (`INTO OUTFILE`, `LOAD_FILE`) |
| CREATE TEMPORARY TABLES | a read-only transaction still lets it fill temporary tables |
| EXECUTE | stored routines can change data with their definer's rights |
| LOCK TABLES | locks tables for other sessions |
| PROCESS | sees every session's running statements |
| TRIGGER, EVENT | statements that run later |
| SUPER, RELOAD, SHUTDOWN, REPLICATION SLAVE, REPLICATION CLIENT, CREATE USER, CREATE ROLE, dynamic `*_ADMIN` privileges | change or watch the server |
| WITH GRANT OPTION, roles WITH ADMIN OPTION, PROXY | give privileges away, or act as another user |
| SELECT on `*.*`, or on `mysql`, `performance_schema` or `sys` (a database pattern such as `m%` counts) | read password hashes and other sessions' statements with their values |

A refusal starts "the user can do more than read its data, so TrueQuery
won't use it", says what the user can do (such as "it can change data
(INSERT, UPDATE) on 1 table, through its roles", with no table or role
names) and prints the SQL above. `allow_write_role` works as on Postgres:
only in your own config, keyed by the project's folder and the
connection's name (`DATA.md`'s `true` is refused), for a local
development database only. With it, the read-only transaction still
refuses data and schema changes, but MySQL treats `SELECT … INTO OUTFILE`
and `SET GLOBAL` as outside a transaction: for a user with FILE or SUPER,
only the gate stops those.

**Declare the connection:**

```yaml
connections:
  sales_my: {kind: mysql, dsn_env: SALES_MYSQL_DSN}
```

```
export SALES_MYSQL_DSN="mysql://truequery_ro:…@db.internal:3306/sales"
```

The connection string comes from the environment only (no dbt profile for
MySQL). Options after `?`: `ssl_ca`, `ssl_cert`, `ssl_key`,
`ssl_verify_cert`, `ssl_verify_identity`, `ssl_disabled`, `unix_socket`,
`charset`. With no `ssl_*` option the driver (PyMySQL 1.2.4, the version
tested) uses TLS when the server offers it, but checks the server's
certificate only against a CA you name: pass `ssl_ca`, and TrueQuery asks
the driver to check the certificate and, for a remote host, the host name
it was issued for (`ssl_verify_cert=false` or `ssl_verify_identity=false`
turn those off). A certificate that names no host, or another one, then
fails to connect, and the error says so: MySQL's auto-generated
certificates name no host, and connecting by IP address to a server whose
certificate names only a host name fails the same way. Connect by the name
the certificate names, give the server a certificate for its name, or add
`ssl_verify_identity=false` (then every connection warns). Every connection to a remote host (anything but
`localhost`, `127.0.0.1`, `::1` or a `unix_socket`) whose certificate isn't
checked, or whose host name isn't, prints a one-line warning, on the command line, in the MCP tools'
text and in the evidence record:
`connection sales_my: the server's certificate isn't checked (no ssl_ca in
the connection string), so another machine could pose as the server. To
check it, add the option ssl_ca=<path to the server's CA certificate> to
the connection string in SALES_MYSQL_DSN`. An unknown option is refused, and no
error or warning repeats the string.

**The session.** After connecting: `transaction_read_only` on, no
autocommit, every query in a `READ ONLY` transaction that is rolled back,
`time_zone` UTC, 2 s lock waits, and `max_execution_time` per query. A
query still running 2 s past its time is stopped with `KILL QUERY` from a
second connection as the same user, so nothing is left running on the
server. The driver runs one statement per call (no multi-statements) and
never sends a local file (`LOAD DATA LOCAL` is off). The session's
`sql_mode` drops `ANSI_QUOTES` and `NO_BACKSLASH_ESCAPES`, so the server
reads quotes and backslashes the way the gate does. Rows are read as they
arrive: past the row cap the rest of the query is stopped with
`KILL QUERY`, so a query with no `LIMIT` is never held in memory whole. `verify --query` runs
the query and the checks' own queries in one
`START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY`.

**The gate on MySQL.** Before anything reaches the server, TrueQuery reads
the text as MySQL's lexer does. It refuses executable comments
(`/*! … */`, `/*!50000 … */`: MySQL runs what's inside) and optimizer
hints (`/*+ … */`: one can lift the time cap). It drops every other
comment, reads a `--` without a space as two minus signs, as MySQL does,
and sends the server that comment-free text. Then only one SELECT passes:
no `INTO OUTFILE`, `INTO DUMPFILE` or `INTO @var`; no `FOR UPDATE`,
`FOR SHARE` or `LOCK IN SHARE MODE`; no `@x := …`; no `SLEEP`,
`BENCHMARK`, `GET_LOCK`, `RELEASE_LOCK`, `LOAD_FILE`, `LAST_INSERT_ID` or
the replication-wait and locking-service functions; no
`schema.function()` call; no `HANDLER`, `CALL`, `DO`, `SET`, `LOAD`,
`LOCK TABLES` or several statements.

**Only MySQL's built-in functions.** MySQL lets any user call a loadable
function an administrator installed, with no privilege needed, and some
run shell commands; a stored function can write with its definer's
rights. A read-only transaction can't stop native code. So every function
a MySQL query calls must be one of MySQL's built-ins for the server's
release series: 8.0, 8.4, 9.1 and 9.7. Each series' list comes from its
manual's "Built-In Function and Operator Reference" (8.0, 8.4 and 9.7;
the 9.0 to 9.6 manuals now redirect to 9.7's) and from a real server of
that series (8.0.46, 8.4.13, 9.1.0, 9.7.4) asked about every name: a name
the server runs as a native function counts even when the manual's table
leaves it out (`INET6_ATON` on 8.4 and 9.7), and a name the server says
doesn't exist, or runs as a loadable function, doesn't count even when
the manual lists it (`DISTANCE`, which only MySQL HeatWave on OCI and
MySQL AI have). `CAST`, `CONVERT`, `EXTRACT`, `IF`, `CASE`,
`INTERVAL`, `COUNT(DISTINCT …)`, `GROUP_CONCAT … SEPARATOR`, window
functions and `JSON_TABLE` are included. A name that is a built-in only
in another series is refused, because on this server it could be a
loadable function: the vector functions (`VECTOR_DIM`, …) on 8.x, for
one. A server between two of those series (8.1 to 8.3, 9.0, 9.2 to 9.6)
gets only the names both have: list a function it has in your own config
(below) to allow it. `MD5`, `SHA` and `SHA1` pass on every version: MySQL
9.4 deprecated `MD5` and `SHA1`, and 9.6 moved all three out of the
server into its Legacy Hashing Component (`classic_hashing`). MySQL's
own versions read only their argument. From 9.6, though, the names are
no longer reserved for MySQL: TrueQuery can't tell the component's
functions from a loadable function an administrator installed under the
same name (calling one needs no privilege), and lets that through too.
A stored function of that name would need `EXECUTE`, which the role
check refuses (above), unless your own config sets `allow_write_role`
for the connection. With neither, MySQL answers that the function
doesn't exist. A function the 9.x manual marks as introduced in a patch
release (`VERSION_WITH_UPDATE`, 9.7.4) is refused on older servers;
other patch-level additions aren't tracked (the 8.0 and 8.4 manuals
don't say which patch release added a function). Any other name is
refused before
the server sees the query, stored SQL functions too:

```
truequery: not run: the query calls my_fn(), which isn't one of MySQL's built-in functions, so TrueQuery won't run it. If you trust it, add it to mysql_functions in ~/.config/truequery/config.yaml (your own config, not the project's).
```

MySQL itself looks up a stored or loadable function instead of the
built-in when a call has its name in backticks (`` `avg`(x) ``), or a
space before the parenthesis for the 32 built-ins MySQL parses specially
(`sum (x)`, `count (*)`): those are refused too, with the fix. A function
you trust goes in your own config, never in DATA.md (DATA.md is committed,
so a cloned repo could allow anything; a DATA.md that sets
`mysql_functions` is refused):

```yaml
# ~/.config/truequery/config.yaml (or $XDG_CONFIG_HOME/truequery/config.yaml)
mysql_functions: [my_fn, other_fn]
```

Names only, any case; `schema.function()` stays refused, and so do the
functions with side effects listed above.

**Text comparison follows the server.** MySQL compares text without case
by default (and without accents, with `utf8mb4_0900_ai_ci`), so
`status = 'Paid'` finds the `paid` rows on MySQL, while the same query
on SQLite or DuckDB finds none. TrueQuery follows the server: the value,
empty-result, null-input, metric and reconcile checks all compare inside
MySQL, so `status = 'Paid'` isn't a finding there, and on a
case-sensitive column (`utf8mb4_bin`) it is. The grain check counts
`Paid` and `paid` as one key, as MySQL does.

**Names and types.** A bare table name reads the connection's database
(the one in the connection string), as MySQL resolves it. `TIMESTAMP` is
stored as UTC, so `init --from-db` writes `time_zone: UTC` for it;
`DATETIME` has no zone and gets a question. `tinyint(1)` reads as boolean.
Errors keep MySQL's error number (`OperationalError [1054]`) and drop
everything between the first and the last quote, where MySQL puts values,
every bare number, and the `near '…'` echo of the query. The result rows
themselves are printed (up to 20, `pii: true` columns as `<pii>`): the
scrubbing keeps values out of errors, the evidence and logs, not out of
a query written to show them.

## Measured facts (SQLite and MySQL)

Many databases declare few keys and no links between tables. This command
reads the tables and works them out:

```
truequery init --from-db shop --measure [--schema S] [--tables a,b]
                              [--no-values | --values] [--fresh]
```

It drafts contracts as `init --from-db` does. A table with no declared key
gets its measured one in the question ("one row per order_id? measured:
unique over 1,000 rows"). Everything else goes into one file outside your
project, `~/.cache/truequery/facts/<id>/facts.json` (or under
`$XDG_CACHE_HOME`), that only you can read. A cache folder inside the
project is refused. The file holds:

- per table: how many rows, declared keys, and the columns (or pairs of
  columns) that are unique, from 20 rows up;
- per column: how many NULLs, how many different values, the list of values
  when there are at most 50 (a longer cell is cut at 200 characters), and
  the first and last date of date and timestamp columns. A column where no value
  comes twice but some cells are empty is marked "unique where filled". It
  isn't a key of the table, and no draft contract suggests it as one;
- links: declared foreign keys, and columns whose values are found in
  another table's key, with the share found each way, why it counts as a
  link (the names, part of a name when the values also cover the key, or
  the values alone when accident is ruled out), and how many rows each
  side has per value (mean, most, share with more than one), counted over
  the values both sides have: what a join repeats the other side's rows by.
  The two columns are compared by the database, as a join would. Where they don't
  agree on which values are equal (`a` and `A`, or 1 and `001`), the rows
  per value are counted on the join itself, and the link says so. A link to
  a table with fewer than 20 rows says the table is small. A link can also
  point at a column that is unique where filled, when at most one cell in
  ten is empty, and says so. Columns of one name that only number the rows
  of their tables (a `sort_order` of 1, 2, 3 or 10, 20, 30) aren't linked:
  see "can't tell" below;
- groups: columns that hold exactly the same values, unique in two tables
  or more. Any two of them join, so they are stored once, not as a link
  for every two. Only columns of one type and one collation, with the same
  first and last value letter for letter, share a group: `'01001'` and
  `'1001'` both equal the number 1001, but not each other, so each is linked
  to the number instead. The file says whether all the values in between are
  spelled alike too. A link to one column of the group holds for the others
  when they are, or when both ends of the link have one collation, which the
  link names (on SQLite it's read from the values: binary, or ignoring case
  or spaces at the end);
- number columns where it can't tell. Values 1 to 300 fit every key that
  counts 1, 2, 3, so when the names say nothing the column is listed with
  how many such keys it fits, at most 5 columns per table. A column whose
  name fits a key that isn't an id and only counts (a `sort_order`, but
  also an account number from 1000 in tens) is listed too, at most 5 per
  name. The rest are counted;
- near-copies: pairs of tables with most of their columns in common (65% of
  the columns in either), and how they differ. Also tables cut down from a
  larger one: at least 8 columns in common, and 90% of the smaller table's.
  At most 5 pairs per table;
- link candidates: pairs of columns that are no link but may have something to
  them. Either the names fit and at least 10% of the values are found, or the
  names say nothing and at least half are, more than by accident. They are in
  a list of their own (`link_candidates`), with the same numbers as a link.
  TrueQuery never joins on them, works nothing out from them and leaves them
  out of the draft contracts. At most 2 per column (4 for a key) and 6 per
  table, and for all of them together at most one query per table of the
  database (30 in a small one). The rest are counted;
- same names: for two columns of one name that are no link, how many of each
  one's values the other has (`same_names`). The database counted it, the way
  a join compares the two. Part of it comes from the search for links; the
  queries that the candidates didn't need are spent on the rest, names in the
  fewest tables first. Dates, and numbers that are no id and no table's key,
  aren't asked about, and a name in more than 12 tables only against a key. At
  most 10 pairs per table are kept. Where SQLite would find other values with
  the two columns written the other way round (a `COLLATE` on one of them),
  nothing is kept;
- what wasn't measured, and why, with one count of it (`missing`). The
  summary and `truequery facts status` show it too, apart from the pairs
  left out by choice (only the likeliest few per column or table are looked
  at), which running again won't change.

Each fact says whether the database declares it or it was measured, when,
and over how many rows. Nobody has confirmed any of them: a measured link
is a strong hint, not a rule of your business.

`verify --query` and the hook's result checks use a measured key for
`result/join-fanout` only when no contract, the database or a dbt test gives
the table one, and only after one counting query (inside the checks' query
budget) shows that it still holds; when it doesn't, or that query can't run,
the check is a warning saying the key wasn't re-confirmed, never a finding
or a pass. The finding and the receipt's `Keys used` line say when the key
was measured and over how many rows. They read only the facts file, and no
value from it.

**Time and load.** It reads every table several times, with one query at a
time, through the same read-only checks as every other command. That can
take hours on a large database, so run it when the database is quiet. It
prints one line per table, and you can stop it with Ctrl-C: the same
command (without `--fresh`) goes on with the next table. One run stops by
itself at 50,000 queries or 10 billion rows read (counting each table's rows
comes on top), tables with few rows first. The last fifth of both is kept
for links: declared ones first, then the key each column's name fits best.
When a limit was reached, the summary and `truequery facts status` say which
one and what is missing. The same command (without `--fresh`) then goes on
with that, with new limits, and keeps the rest. When a run adds nothing to
what was known, they say that instead: running again won't help then.
`--tables` names what to go on with first. What doesn't fit in a whole run ("too much for one run")
stays out: a huge table, or what is left when comparing the columns alone
takes the run. A query that takes over 5 minutes is stopped and listed as
timed out.

Running it again counts each table's rows, and measures again only the
tables whose count, columns or keys changed. When there is one, it works out
the links again; if their counts show that another table's rows were edited
in place, that table is measured again too. When no count changed, the links
stay as they were. Other edits in place go unnoticed, and a timed-out query
isn't tried again: `--fresh` measures every table again (or those in
`--tables`). `truequery facts status` says when the facts are from.

In the file, `read` is what the build that wrote it read, with the parts a
stopped run of it did. The summary's `read` line is this run alone. For a
build done in one run they are the same.

On MySQL only the connection's own database is measured, or the one in
`--schema`. Without `--schema`, `init --from-db` still drafts contracts for
every database the user can read. The output says how many tables that
leaves without counts.

**Values from your data.** The short lists, and the first and last date of
columns whose type is a date or a timestamp, are values from your tables,
stored unless you turn them off. A number column with more than 50 different
values keeps none, not even its smallest and largest. Nor does a column
that holds dates as text or as numbers (`20240131`, or seconds since 1970)
under another type: TrueQuery goes by the type and doesn't guess. Values are
only in that file. The questions below print them, in quotes, to standard
output or the MCP answer and nowhere else: none goes into a contract, the
evidence, a receipt or an error message. The summary says how many columns have
values in the file, which have lists (the first five; `--json` names them
all), how many were left out, where the file is and how to keep none:

```
  values       in the file: the list of values of 19 columns (at most 50 different), and the first and last date of 5 columns
               lists: main.calls.agent_no, main.calls.territory_code, main.calls.minutes, main.invoices.memo, main.legacy_codes.product_id and 14 more
               no value of 6 other columns: 5 may be personal, 1 marked pii in a contract
               to keep none: --no-values for this database, or facts_values: false in ~/.config/truequery/config.yaml for all
```

These columns get none:

- one that looks personal, or like a password, a key, a card, account or
  identity number, by its name or by any of its values;
- long text (a value over 40 characters with spaces), which can hold
  anything;
- one the database computes from others (a generated column), in a table
  with any column of this list;
- one a contract marks `pii`, read as every other command reads it, and
  whatever the contract calls the connection, unless that is surely another
  database. A contract that mentions `pii` and has a mistake in the file
  could mean any column of any table, and so could a `contracts/` folder that
  can't be read: the build then stops before anything is measured, and names
  the file and the mistake. Facts stored by an earlier build stay, with none
  of their values shown, until the mistake is fixed or `facts forget`
  deletes them.
  Marking a column removes its stored values on the next run, before
  anything is read, and the mark stays until `facts forget`.

The check can miss a column. Where no value may be copied, turn them off:

- for one database, with `--no-values`. It is remembered for that
  connection string's host, user and database (and `--schema`) until
  `--values`, which measures the tables again. If the record of that choice
  is damaged, no values are kept.
- for every database, in your own config:

  ```yaml
  # ~/.config/truequery/config.yaml (or $XDG_CONFIG_HOME/truequery/config.yaml)
  facts_values: false
  ```

  `--values` is then an error. A config that can't be read counts as
  `false`. Only your own config can say it: a `DATA.md` with `facts_values`
  is refused. Take the line out and the next `--measure` stores values
  again, except for a database with `--no-values`.

Either way the next `--measure` first removes the values stored before, also
when the run then fails. Until then your config already hides them:
nothing that reads the facts sees a value. `truequery facts forget` removes
everything at once.

**Ask before you write SQL.** Five questions read the facts file. They
never connect to the database, and they work in any agent or terminal:

```
truequery facts map                              # every table once, look-alikes grouped
truequery facts search unpaid orders by region   # tables, columns and values that match
truequery facts table orders                     # one table (orders.status: one column)
truequery facts path orders customers            # how to join two tables, in up to 3 steps
truequery facts name custmer_id                  # the closest real names
```

- `map` lists every table once, in the order of their names, so you can
  see the tables that look alike before you pick one. A table that is in
  no group gets one line: its rows, columns, key and how many links
  `table` lists for it. **The rule for a group:** two tables go in one
  group when `table` lists one of them under the other's look-alikes: a
  near-copy, a cut-down copy (most of its columns are in the other), or a
  table that may hold the same thing (see below). The surest pairs join
  first: near-copies, then cut-down copies, then the others by how alike
  they look. A pair that would make a group of more than 8 tables doesn't
  join it; the group names those tables under "Also like". The build keeps
  at most 5 near-copies for each table; when it found more, the first page
  says how many pairs it left out, and so does each group with a table that
  has 5, since its near-copies may go on where no group shows them. Each table of a
  group says how it differs from the table it was put beside: the columns
  in both and those only in one, how many columns match on their values,
  and the share of key values in both. A group stands where its first
  table's name puts it and a page never cuts it: in a long group the map
  leaves out column names first, then the keys and the differences. The map holds names and
  counts only, never a value from the data. A name longer than 80
  characters is cut in the middle (`…`); `search` with a word of it gives
  it whole. Like the lists in `table`, a group is a candidate from names,
  types and values: it doesn't say which table is right. The map is worked
  out once for each facts file and kept beside it as `map.json` (names and
  counts only, readable by you alone); a new build or another version of
  TrueQuery works it out again, and `facts forget` removes it.

- `search` lists the best tables first (at most 25) and puts tables that
  look alike next to each other, with what tells them apart. It matches
  words and parts of words, not meanings: a search for "women" won't find a
  `gender` column. It names every word it didn't find, and those it found
  only as a part of a name. A small word ("in",
  "or", "show") counts only when it is a whole table, column or value name;
  otherwise the answer lists it as ignored. In small letters it never puts a
  table before one that matches another word. It never says which of two
  similar tables is right.
- `table` shows keys, look-alikes and joins first, then every column. "One
  row per X" is said only of a key with no empty cells. A unique column with
  empty cells reads "no value twice where filled", with how many are empty.
- `search` and `table` also name tables that **may hold the same thing**: up
  to 8 that share rare words of their name or many of their columns with the
  table, or match it on three columns or more, without being near-copies. A
  column matches another when at least half of the values of one are in the
  other; the line says the lowest share. A word or a column that half the
  tables have says nothing, and neither does a column that 40 tables have.
  Tables that only resemble one of these come last, marked "like X". `table`
  puts the differences beside each: rows, what one row is, the columns only
  one of them has, dates and short lists of values that differ. With more than
  four such tables the lines are shorter: how many columns match, and two that
  only the other has. These are candidates from names, types and values:
  TrueQuery doesn't know what a name means, so you (or the agent) choose. In a
  large schema expect wrong ones too, above all tables of one shape, such as
  many lists of codes or many event logs.
- `path` writes the join out and says whose rows it repeats, how many times,
  and what to do about it. Those are counts of the values both tables have.
  "May be REPEATED" means the two columns weren't compared with each other, so
  only the most it can be is known. Where the join or one of its columns calls
  values equal that are written in different ways (`a` and `A`, or `1` and
  `01`), it says so, and to bring both columns to one type and one text rule before you aggregate. For a
  column that only holds the same values as the one compared, the rows per
  value of such a join "weren't measured", unless both have each value once or
  compare text by one rule. They weren't either when the two may not spell all
  the values alike and the join may tell spellings apart; then it doesn't say
  how many values match.
  It says what each link is based on: declared, measured, or columns that hold
  the same values. A join that returns no rows, such as a declared link nobody
  filled, says so and comes last. When it finds none it says what wasn't
  measured anywhere in the database, and names the columns TrueQuery never
  compares: bytes, JSON, true/false, times, numbers with fractions and texts
  over 100 characters. "No path" never means there is none. A column that
  fits another by name only, where the other just counts rows (a
  `sort_order`), is named as a guess to check, not as a link; `table` lists
  it under "Can't tell". A link candidate is shown under "Not counted as
  links", with the share of values found each way, the rows per value in both
  and the share a link would need. It never becomes a path. Another line
  names up to 8 columns that have the same name in both tables and aren't in
  the joins above, with the share of the first table's values that the second
  has, where the database counted it, else under "share not known", "never
  compared" or "empty in one of them". Names that more than half of the
  tables have, such as a load date, are only counted there. Both come before
  a list of paths.
- `name` finds the real name behind a wrong one.

`path` lists links in one step first. When each of them repeats rows of
both tables, it also looks for a path through another table that doesn't,
and the first line says so.

Add `--connection NAME` when `DATA.md` declares several and no default. An
answer has at most 4,000 characters; its last line says how to get the next
page. Exit codes: 0 answered (also when nothing matched), 2 nothing is
measured yet, or no such table or page. The facts are as old as the date on
the first line, and nobody has confirmed them. A column marked `pii: true`
after the facts were made shows no values. While a contract that
mentions `pii` has a mistake in the file, no value is shown at all, and
`search` and `table` name the file and the mistake.

When there are facts, `truequery context` says so in one line, with how many
tables and from when.

When a database refuses a query in `verify --query` because a table or
column doesn't exist, and there are facts for it, the message ends with the
closest real names. The query itself is never refused or changed for it.

```
truequery facts status                       # what is stored, and where
truequery facts forget --connection shop     # remove it (or --all)
```

Views are listed with their columns, not measured. Links of two columns
together are found only when declared. Postgres and DuckDB aren't
supported here yet: the command says so and exits 2.

## 6. Not supported yet

- BigQuery and Snowflake.
- MySQL through a dbt profile (use `dsn_env`).
