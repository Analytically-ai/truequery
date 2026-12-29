# dbt projects: tests as declared facts

A dbt project's tests say what the team expects of its tables: this column
is unique, that one is never empty, this one points at that table. dbt
writes them all into `target/manifest.json` every time it parses the
project. TrueQuery reads that file and uses the tests as **declared** facts:
the team wrote them. TrueQuery hasn't checked them against the data, and the
database doesn't enforce them.

TrueQuery never runs dbt and never imports it. It reads one JSON file, and
writes nothing.

## What each test becomes

| dbt test | Declared fact |
|---|---|
| `unique` on a column | a key |
| `dbt_utils.unique_combination_of_columns` | a key of those columns |
| `not_null` | the column is never empty |
| `relationships` | a link from the column to the target's field (the target as dbt resolved it) |
| `accepted_values` | the values the column may hold |

Tests on models, seeds, snapshots and sources all count. Each fact is on
the relation dbt builds or reads: `database.schema.alias` for a model, seed
or snapshot, `database.schema.identifier` for a source.

## What isn't used, and why

Every other test is listed as unused, with the first reason that applies:

- **disabled**: dbt turned it off (`enabled: false`);
- **singular test**: a hand-written SQL test: TrueQuery can't tell what it
  declares;
- **no fact for this test**: a generic test TrueQuery has no fact for, such
  as `dbt_utils.expression_is_true` or your own;
- **warn only**: `severity: warn`, so a failure doesn't stop a build;
- **where filter**: `where:` limits it to some rows, so it says nothing
  about the rest;
- **threshold changed**: `fail_calc`, `warn_if` or `error_if` isn't dbt's
  default, so some failing rows are allowed;
- **test on an expression**: the column is an expression such as
  `lower(email)`, not a column;
- **values not plain text**: `accepted_values` with `quote: false`;
- **target not found**: a `relationships` test whose target isn't an
  enabled model, seed, snapshot or source;
- **tested node not found**: what it tests isn't enabled (a test on a
  disabled model), or isn't built as a table (an ephemeral model).

Unit tests (`unit_tests:`) give no fact: they check a model's logic on rows
written in YAML, not the data. They are counted apart.

## See them

```bash
truequery dbt facts                       # this dbt project's target/manifest.json
truequery dbt facts path/to/manifest.json
truequery dbt facts path/to/dbt_project   # a folder with dbt_project.yml
truequery dbt facts --json
```

It lists every test in the manifest, each with its fact or its reason.

## Where TrueQuery uses them

- **`truequery verify --query`** and the hook's own result checks take a
  table's key from a confirmed contract first, then from the database's own
  primary or unique key, then from the manifest, then from measured facts
  (see [databases.md](databases.md#measured-facts-sqlite-and-mysql)). Of a
  table's several `unique` tests, it takes the column the query counts or
  groups by, not the first by name. A dbt test's key finds a double count
  as declared; it clears one only after a counting query checks it on the
  data ([checker.md](checker.md)). So `result/join-fanout`
  can tell that `orders` rows repeat after a join to its items when the
  only thing that says `orders.order_id` is unique is a dbt `unique` test.
  `verify --query` prints a line naming the keys it took from the manifest,
  and the hook adds the same line to a finding that rests on one (with a
  line when the manifest is out of date). In `--json` and the evidence,
  `key_source` says where each key came from: `contract`, `database`,
  `dbt` or `measured`.
  A table takes a key from the manifest only when the name the query
  writes resolves, on the connection the query runs on, to the relation
  the test is on: the same schema and table (and, on DuckDB, the same
  database file). So `orders` that the database finds as `main.orders`
  takes no key from a model built as `analytics.orders`, and neither does
  `raw.orders`. When the manifest was parsed for another target (a dev
  schema) than the one the query reads, parse it for that target. On
  Postgres the names must match exactly, as dbt quotes them: a model
  `"Big_Orders"` gives no key to an unquoted `big_orders`. A table that a
  contract names takes no key from the manifest.
- **The checker** (`truequery detect`, `review`, the per-edit hook) adds the
  manifest's keys to the keys it already reads from contracts and from
  `unique` tests in schema YAML. When one of these keys is all that keeps a
  finding quiet, `detect` and `review` say so: "cleared by a declared key,
  not checked against the data." For a bare column in a `GROUP BY`,
  `verify --query` and the hook's result checks check that key on the data
  first; `COUNT(*)` over an outer join stays the static rule there, and
  `verify --query` and the end-of-turn hook give the same line as a warning,
  naming the key to check in the data ([checker.md](checker.md)).
- **`truequery facts table NAME`** shows the manifest's keys, links, not-null
  columns and allowed values next to the measured facts, each marked as
  declared by a dbt test, on the table with the same schema and name. It
  reads the manifest of a dbt project at the project root only (not one in
  a subfolder). `facts path` and `facts search` don't use them yet.
- **`truequery mcp`** reads a manifest only inside the project root: a
  `target/` or `manifest.json` that links out of it is not read.

Keys from schema YAML alone (a `unique` test in a `.yml` file, with no
manifest) don't give the result checks a key: without the manifest,
TrueQuery can't tell which relation the model is built as. The one
exception is a bare column in a `GROUP BY` such a key keeps quiet:
`verify --query` checks that key on the table the query names.

Allowed values come from the project's own YAML, not from the data. Even
so, they are only printed on the terminal; they are never written into
evidence or the receipt.

## Where the manifest is found

- the nearest folder with a `dbt_project.yml`, from the file being checked
  up to the project root, else the project root itself;
- then its `target-path` (`target` unless `dbt_project.yml` sets another
  plain folder), and `manifest.json` in it;
- or the file given with `truequery verify --query FILE --dbt-manifest PATH`.

`DBT_TARGET_PATH` and `--target-path` aren't read: give the file with
`--dbt-manifest` if you write it elsewhere.

The per-edit checker reads manifests up to 20 MB, to keep each edit fast.
A larger manifest is still read by `verify --query` and `dbt facts`.

## Keep it fresh

The manifest is as old as the last `dbt parse`, `dbt compile`, `dbt run` or
`dbt build`. TrueQuery still uses an out-of-date manifest and says so in one
line when:

- a file under the project's model, seed, snapshot, test or macro folders,
  or `dbt_project.yml`, is newer than the manifest;
- one of those folders is newer: a file in it was added, renamed or
  removed;
- a model, seed or snapshot file the manifest lists is no longer there.

Only the project's own folders are looked at: a folder in `dbt_project.yml`
that is outside the project, or links out of it, is skipped. Run `dbt parse`
to bring the manifest up to date: it reads the project without connecting
to the warehouse.

## Versions

TrueQuery reads manifest v10 to v12: manifests from dbt 1.6 (v10), 1.7 (v11)
and 1.12 (v12) were read from real `dbt parse` runs. An older manifest is
refused with a message; a newer one is read with a warning line that names
its version. dbt v2 manifests haven't been tested.
