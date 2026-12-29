# Planted shop (a test fixture)

The tests build `data/planted.duckdb` from `seeds/` with no keys.

```tq-config
version: 1
stack: dbt
connections:
  shop: {kind: duckdb, path: data/planted.duckdb}
default_connection: shop
hook_result_checks: false
```
