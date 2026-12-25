# Domain Business Rules (`benchmarks/catch/`)

Every benchmark query in a domain obeys that domain's default exclusion rules
unless the question explicitly asks for excluded rows (for example, a history
or audit question).

## 1. SQLite retail (`schemas/sqlite_retail.sql`)

- **Test accounts:** Exclude `customers.is_test = 1` (QA accounts) from every
  revenue total, rate, average, and customer or order listing unless the
  question explicitly asks for test rows.
- **Closed accounts (`deleted_at IS NOT NULL`):**
  - Historical orders placed by a customer before their account closed count
    in order revenue, order counts, and completion rates.
  - Active-customer listings and eligibility lists exclude
    `deleted_at IS NOT NULL`.
- **Grain:** `customers` is one row per `customer_id`; `customer_history` has
  multiple rows per `customer_id` (`is_current = 1` is the current row);
  `orders` is one row per `order_id`; `order_items` and `payments` are
  many-to-one with `orders`.

## 2. DuckDB logistics (`schemas/duckdb_logistics.sql`)

- **Internal warehouses:** Exclude `warehouses.is_internal = TRUE` from active
  logistics totals, rates, warehouse counts, and shipment listings unless the
  question explicitly asks for internal transfers.
- **Archived shipments:** Exclude `shipments.archived_at IS NOT NULL` from
  active logistics totals, rates, and listings unless the question explicitly
  asks for archived history.
- **Grain:** `warehouses` is one row per `warehouse_id`; `warehouse_targets`
  has history rows (`is_current = TRUE` is current); `shipments` is one row
  per `shipment_id`; `shipment_packages` and `carrier_events` are many-to-one
  with `shipments`.

## 3. PostgreSQL billing (`schemas/postgres_billing.sql`)

- **Sandbox accounts:** Exclude `accounts.is_sandbox = TRUE` from every
  billing total, rate, and invoice or account listing unless the question
  explicitly asks for sandbox rows.
- **Grain:** `accounts` is one row per `account_id`; `account_plans` has
  history rows (`is_current = TRUE` is current); `invoices` is one row per
  `invoice_id`; `invoice_lines` and `credits` are many-to-one with `invoices`.

## 4. MySQL HR (`schemas/mysql_hr.sql`)

- **Contractors and terminated employees:** Exclude `employees.is_contractor = 1`
  and `employees.terminated_at IS NOT NULL` from active FTE totals, averages,
  and timesheet listings unless the question explicitly asks for all workers.
- **Grain:** `employees` is one row per `emp_id`; `employee_roles` has history
  rows (`is_current = 1` is current); `timesheets` is one row per `sheet_id`;
  `sheet_entries` and `approvals` are many-to-one with `timesheets`.

## 5. dbt billing project (`dbt_project/`)

- Follows the same billing rules as PostgreSQL billing: exclude
  `is_sandbox = TRUE` from business totals unless asked; `stg_accounts.account_id`
  is `unique` and `not_null`; `stg_suppressed_accounts.account_id` is nullable
  (no `not_null` test).
