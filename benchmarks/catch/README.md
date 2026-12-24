# TrueQuery Catch Benchmark

A deterministic, offline CLI benchmark measuring how often TrueQuery flags
silently wrong SQL queries (`planted`) and how often it stays quiet on correct
queries (`clean`), including tricky-but-correct shapes.

No language model runs anywhere in this benchmark. Every case runs through
TrueQuery's CLI (`truequery verify --query` on database targets, `truequery
detect --fail-on warning` on the dbt sample project).

## Design

- **100 frozen cases** (`50 planted`, `50 clean`) across 5 targets:
  - SQLite (`14 planted`, `14 clean`)
  - DuckDB (`12 planted`, `12 clean`)
  - Postgres (`8 planted`, `8 clean`)
  - MySQL (`8 planted`, `8 clean`)
  - dbt sample project (`8 planted`, `8 clean`)
- **10 common SQL mistake classes** chosen from everyday analytics and
  data-engineering bugs rather than TrueQuery's rule list:
  1. `join_fanout` — double-counting across 1-to-many joins
  2. `wrong_grain` — duplicate rows at the declared output grain (SCD2 history, missing deduplication)
  3. `null_semantics` — `= NULL`, nullable `NOT IN`, filtering all-NULL columns, `COUNT(*)` after `LEFT JOIN`
  4. `left_join_turned_inner` — filtering the right side of a `LEFT JOIN` in `WHERE`
  5. `bad_filter_value` — wrong categorical literal or casing mismatch returning an empty slice
  6. `date_boundary_and_timezone` — inclusive `BETWEEN` on timestamps dropping end-of-day rows
  7. `integer_division_and_rounding` — silent integer division truncation and unweighted averages of averages
  8. `wrong_business_slice` — missing business exclusions (test accounts, cancelled/archived rows, contractors) with no contract declared *(outside TrueQuery's current claims)*
  9. `aggregation_and_window_logic` — `SUM(DISTINCT ...)`, `UNION` dropping equal amounts, `LAST_VALUE` default frame, `LIMIT` without `ORDER BY` *(mostly outside TrueQuery's current claims)*
  10. `sql_logic_and_dbt_hygiene` — unparenthesized `OR`/`AND`, unreachable `CASE WHEN` branches *(outside TrueQuery's current claims)*, `SELECT *` and hardcoded tables in dbt
- **Tricky clean controls:** 23 of the 50 clean cases use shapes that look
  risky at a glance (such as summing the many-side column across a 1:N join,
  `LEFT JOIN ... WHERE right.id IS NULL` anti-joins, `NOT IN` with `IS NOT NULL`,
  `BETWEEN` on a pure `DATE` column, `1.0 * a / NULLIF(b, 0)`, and
  parenthesized `(a OR b) AND c`).
- **Original data only:** every schema, table, row, and query is written from
  scratch for this benchmark.
- **Frozen before the first run:** `cases.yaml`, `schemas/`, `cases/`,
  `dbt_project/`, and `SHA256SUMS` were committed before TrueQuery ran on any
  case. `run.py` verifies `SHA256SUMS` on every invocation.

## Running

```bash
# Verify frozen case hashes
python benchmarks/catch/run.py --verify-hashes

# Run the benchmark (without Docker, Postgres and MySQL rows print "not run")
python benchmarks/catch/run.py

# Run without Docker explicitly on local targets only
python benchmarks/catch/run.py --no-docker --targets sqlite,duckdb,dbt

# Include per-case outcomes and fired rules
python benchmarks/catch/run.py --details
```

With Docker running (or `TRUEQUERY_BENCH_PG_DSN` and `TRUEQUERY_BENCH_MYSQL_DSN`
set in the environment), `run.py` creates throwaway databases with read-only
roles and runs all 5 targets.

## Publishing policy

Benchmark numbers are kept out of docs and `README.md` until each published
figure is reviewed and approved.
