# TrueQuery Catch Benchmark

A deterministic, offline CLI benchmark measuring how often TrueQuery flags
silently wrong SQL queries (`planted`) for their actual mistake and how often
it stays quiet on correct queries (`clean`), including tricky-but-correct
shapes.

No language model runs anywhere in this benchmark. Every case runs through
TrueQuery's CLI with default rule settings (`truequery verify --query` plus
`truequery review --json` for static recall limits on database targets, and
`truequery review --fail-on warning --json` on the dbt sample project).

## Design

The public table reports two sets of cases, in this order (each with its own
`NotChecked` and `AdvNotes` counts; main totals exclude all other sets):

1. **Blind set (40 cases, 2027-01-01)** (`20 planted`, `20 clean`: 10 pairs
   SQLite on `blind/schemas/cloudnote_billing.sql`, 10 pairs DuckDB on
   `blind/schemas/helphub_support.sql`), frozen before any run in
   [`blind/`](blind/) — see [`blind/README.md`](blind/README.md) for how it
   was written, its published transcript, its frozen hashes, and its frozen
   scope labels (`7` of `20` pairs in default-on scope: `6` SQLite, `1`
   DuckDB). Reported **first and apart**.
2. **Main set (100 frozen cases, written by the TrueQuery team)** (`50 planted`,
   `50 clean`) across 5 targets:
   - SQLite (`14 planted`, `14 clean`)
   - DuckDB (`12 planted`, `12 clean`)
   - Postgres (`8 planted`, `8 clean`)
   - MySQL (`8 planted`, `8 clean`)
   - dbt sample project (`8 planted`, `8 clean`, static file analysis only — no
     warehouse connection)

**Methodology note (Set B):** An earlier 16-case set (8 pairs: 4 SQLite, 4
DuckDB) was set aside because its writer had seen TrueQuery's documentation —
see [`blind/README.md`](blind/README.md). It stays in the repository and in
the runner's output labelled *"Set B (16 cases by a second writer, not blind:
see the addendum)"*, but is **excluded from every public number**. Its scope
labels were set by the builder after the cases were written and were not
frozen before the first run on those cases.
- **Domain business rules:** Every schema and query obeys the written rules in
  [`RULES.md`](RULES.md) (which rows are test, sandbox, internal, archived,
  contractor, or terminated, and when they are excluded).
- **10 common SQL mistake classes** chosen from everyday analytics and
  data-engineering bugs rather than TrueQuery's rule list:
  1. `join_fanout` — double-counting across 1-to-many joins
  2. `wrong_grain` — duplicate rows at the declared output grain (SCD2 history, missing deduplication)
  3. `null_semantics` — `= NULL`, nullable `NOT IN`, filtering all-NULL columns, `COUNT(*)` after `LEFT JOIN`
  4. `left_join_turned_inner` — filtering the right side of a `LEFT JOIN` in `WHERE`
  5. `bad_filter_value` — wrong categorical literal or casing mismatch returning an empty slice
  6. `date_boundary_and_timezone` — inclusive `BETWEEN` on timestamps dropping end-of-day rows
  7. `integer_division_and_rounding` — silent integer division truncation and unweighted averages of averages
  8. `wrong_business_slice` — missing business exclusions (test accounts, cancelled/archived rows, contractors) with no contract declared *(outside default-on scope)*
  9. `aggregation_and_window_logic` — `SUM(DISTINCT ...)`, `UNION` dropping equal amounts, `LAST_VALUE` default frame, `LIMIT` without `ORDER BY` *(outside default-on scope)*
  10. `sql_logic_and_predicates` — unparenthesized `OR`/`AND`, unreachable `CASE WHEN` branches
- **Default rule settings and scope:**
  - All runs use TrueQuery's out-of-the-box defaults (opt-in rules such as
    `sql/limit-requires-order-by`, `sql/union-all-default`, and
    `sql/average-of-ratios` stay off).
  - The 10 `wrong_grain` cases (`5 planted`, `5 clean`) receive `--grain` from
    `cases.yaml`, modeling a user or contract declaring the expected row grain.
  - The summary table reports separate totals for cases in TrueQuery's
    default-on scope (`34 planted`, `34 clean`) and cases outside default-on
    scope (`16 planted`, `16 clean`), as well as separate totals for the
    originally frozen cases (`original_frozen`) and cases replaced after the
    first run (`added_after_first_run: true`).
- **Tricky clean controls:** 23 of the 50 clean cases use shapes that look
  risky at a glance (such as summing the many-side column across a 1:N join,
  `LEFT JOIN ... WHERE right.id IS NULL` anti-joins, `NOT IN` with `IS NOT NULL`,
  `BETWEEN` on a pure `DATE` column, `1.0 * a / NULLIF(b, 0)`, and
  parenthesized `(a OR b) AND c`).
- **Original data only:** every schema, table, row, and query is written from
  scratch for this benchmark using invented names.
- **Frozen with change log:** `cases.yaml`, `RULES.md`, `schemas/`, `cases/`,
  `dbt_project/`, and `SHA256SUMS` — plus every frozen file and transcript
  hash in [`blind/README.md`](blind/README.md) — are verified by `run.py` on
  every invocation. Any post-run edit to a case or schema is logged in
  [`CHANGES.md`](CHANGES.md).

## Outcome definitions

- **`Caught` (`CAUGHT`):** A `planted` case where TrueQuery exited `1` and at
  least one warning- or error-level fired rule matches that case's
  `expected_rules`. Advisory-only findings never count as catches.
- **`Other` (`OTHER_FINDING`):** A `planted` case where TrueQuery exited `1`,
  but only with rule(s) outside `expected_rules` (flagged, not caught for its
  stated mistake).
- **`Missed` (`MISSED`):** A `planted` case where TrueQuery exited `0`.
- **`Quiet` (`QUIET`):** A `clean` control where TrueQuery exited `0`.
- **`FalseAlarm` (`FALSE_ALARM`):** A `clean` control where TrueQuery exited
  `1`. Both kinds of flagged clean cases stay counted in this column and are
  called out explicitly in the report:
  - **flagged by design (the check's documented scope: `docs/checker.md`)** —
    e.g. `postgres_null_01_clean`, where `result/null-input-column` flags a
    column that is 100% NULL as documented in `docs/checker.md`;
  - **false alarm** — e.g. `dbt_null_01_clean`, where `sql/not-in-nullable-subquery`
    fires despite an explicit `IS NOT NULL` guard.
- **`AdvNotes` (Advisory notes):** Number of executed cases (planted and clean
  both) that exited `0` with no warning or error findings but received at
  least one advisory-level finding, so advisories stay visible without
  counting as catches or false alarms.
- **`NotChecked`:** Number of executed cases (counting both `planted` and
  `clean`) where TrueQuery itself reported at least one query-level
  `Not checked` notice in its JSON output — from `truequery review --json`
  (`receipt.not_checked`, including `recall_limits` such as
  `"integer division between columns: column types aren't known from files alone"`
  and any unparsed or skipped files, excluding project-wide `data`/`metadata`
  lines) and, on database targets, from `truequery verify --query --json`
  (`not_verified` checks, `scopes_not_checked`, probe caps, or
  `not_applicable` on an expected rule). A pair's expected rules apply to both
  its `planted` and `clean` cases, so `NotChecked` also counts a clean case
  whose pair's expected rule was not applied.
- **`Errors` (`ERROR`):** Number of executed cases where TrueQuery exited with
  a code other than `0` or `1` (including a failing static `review` pass or a
  command timeout).
- **`not run` (`NOT_RUN`):** Target (and its cases in `--details`) skipped
  because `--no-docker` was passed, a driver was missing, or Docker failed to
  start. The reason is printed in the table footnote, on `stderr`, and under
  `target_reasons` in `--json`.

## Running

```bash
# Verify frozen case hashes
python benchmarks/catch/run.py --verify-hashes

# Run the benchmark (without Docker, Postgres and MySQL rows print "not run")
python benchmarks/catch/run.py

# Run without Docker explicitly on local targets only
python benchmarks/catch/run.py --no-docker --targets sqlite,duckdb,dbt

# Include per-case outcomes, fired rules, and Not checked notices
python benchmarks/catch/run.py --details
```

With Docker running (and `TRUEQUERY_BENCH_PG_DSN` / `TRUEQUERY_BENCH_MYSQL_DSN`
unset), `run.py` pulls pinned `postgres:16` and `mysql:8.4` images, binds
`127.0.0.1:15432` (Postgres) and `127.0.0.1:13307` (MySQL), creates throwaway
databases with read-only roles, and tears the containers down when finished. If
Docker or a database server is unavailable, `run.py` prints the reason on
`stderr` and reports `not run` cleanly rather than crashing; schema or fixture
SQL errors still raise. The table header prints the TrueQuery version and
commit (from the actual installed engine source tree only when that tree is its
own git repository root, marked `+dirty` when modified, `unknown commit` for an
archive copy without `.git`, or `external` when installed outside a checkout),
Python patch, SQLite library, `sqlglot`, `duckdb`, and database server
versions. CI uses `astral-sh/setup-uv@v5` with `uv python install 3.12.12`.
Cross-machine reproducibility is checked by hash: CI runs the local targets
twice on Linux and compares the sha256 of the output below the `Versions:` line
with `EXPECTED-LOCAL-OUTPUT.sha256`, recorded on macOS. The public CI log shows
only pass or fail, the hashes and the `Versions:` line, never the tables. CI passes
`TRUEQUERY_BENCH_PG_DSN` and `TRUEQUERY_BENCH_MYSQL_DSN` to exercise the
pinned Postgres 16 and MySQL 8.4 containers rather than the runner's own
Docker launcher.

## Publishing policy

Benchmark numbers are kept out of docs, `README.md`, and `CHANGELOG.md` until
each published figure is reviewed and approved.
