# Data team business definitions

Two warehouses are in scope. Every metric question is answered using these definitions
unless the requester explicitly says otherwise.

---

## 1. CloudNote billing (`schemas/cloudnote_billing.sql`, SQLite)

CloudNote sells per-seat subscriptions to a B2B note-taking product.

### Time and formats
- Every timestamp is **UTC**, stored as text. Most are `YYYY-MM-DD HH:MM:SS`, but rows
  migrated from the old CRM use the ISO `T` separator (`YYYY-MM-DDTHH:MM:SS`). Both mean
  the same instant. Compare on `date(...)`, or use half-open ranges (`>= start AND < next_start`).
- Calendar periods (day, month, quarter) are **UTC** calendar periods. Q2 2024 = 2024-04-01
  00:00:00 through 2024-06-30 23:59:59 UTC.

### Test and internal accounts
An account is **test/internal** and must be excluded from all customer metrics if
- `is_test = 1`, **or**
- `email_domain` is `cloudnote.io` or `example.com`, compared **case-insensitively**
  (the CRM stores some domains with mixed case, e.g. `CloudNote.io`).

`is_test IS NULL` is a legacy import from before the flag existed. Those accounts are
**real customers** unless the domain rule says otherwise.

Users whose email ends in `@cloudnote.io` are CloudNote support staff who hold a seat in the
customer's workspace. They are **internal users** and never count as customer users.

### Subscriptions
- Status values: `trialing`, `active`, `past_due`, `canceled`.
- A **paying subscription** has status `active` **or** `past_due`. (Past-due subscriptions still
  count as paying until dunning cancels them.) `trialing` and `canceled` do not count.
- The `status` column is the current state as of the data snapshot (2024-06-30 end of day UTC).
- `discount_pct` is a percentage off list price. `NULL` means **no discount (0 %)**.
- Plan tier comes from `plans.tier`. `legacy_m` is a grandfathered Team plan, so its tier is `team`.

### MRR / ARR
- `plans.price_cents` is the USD list price **per seat per billing interval**
  (`billing_interval` is `month` or `year`).
- **MRR of a subscription** (USD cents) = monthly-normalized price × seats × (1 − discount_pct/100),
  where the monthly-normalized price is `price_cents` for monthly plans and `price_cents / 12`
  for annual plans.
- **MRR** = sum over paying subscriptions of non-test accounts. **ARR** = MRR × 12.
- Report money in **USD dollars** rounded to 2 decimals unless asked for cents.

### Invoices, payments and collected revenue
- `invoices.amount_cents` and `payments.amount_cents` are in the **minor units of the invoice
  currency** (`USD`, `EUR`, `GBP`). Payment amounts are always positive; `kind` says whether a row
  is a `charge` or a `refund`.
- Only `status = 'succeeded'` payment rows move money. Failed rows are attempts only.
- **Net collected revenue** = succeeded charges − succeeded refunds, converted to USD.
- **FX**: `fx_rates` has one row per (`month`, `currency`) with `usd_per_unit`, for non-USD
  currencies only. Convert each payment with the rate of the **UTC calendar month of
  `attempted_at`**. USD needs no conversion (rate 1) and has no rows in `fx_rates`.
- Revenue is attributed to the month of the payment (`attempted_at`), not the invoice.
- `invoices.subscription_id` is `NULL` for one-off professional-services invoices
  (onboarding, training). They are real invoices but belong to no subscription.
- **Charge success rate** = succeeded charge attempts / all charge attempts (refund rows
  excluded), per attempt, not per invoice.

### Accounts and signups
- **New signups in a period** = non-test accounts whose `created_at` falls in the period,
  whether or not they ever subscribed.

### Active users
- A user is **active as of date D** if `deactivated_at` is NULL (or after D) **and** `last_login_at`
  falls within the 30 calendar days ending on D, inclusive (for D = 2024-06-30: any time on
  2024-06-01 through 2024-06-30 UTC). Users who never logged in (`last_login_at IS NULL`) are not active.
- Internal users (`@cloudnote.io`) are excluded.
- Per-account user counts must list every account in scope, **including accounts with 0**.

---

## 2. HelpHub support (`schemas/helphub_support.sql`, DuckDB)

HelpHub runs the customer-support desk: tickets, agent replies, CSAT surveys, time tracking.

### Time zones
- Every `TIMESTAMP` column is stored as **naive UTC**.
- The support org reports in **America/New_York** local time (EDT, UTC−4, in June 2024).
  "Tickets on June 5" means created between 2024-06-05 00:00 and 24:00 New York time.
  Convert with `timezone('America/New_York', timezone('UTC', ts))`.
- `time_logs.logged_on` is already a New York local **date**.
- Durations are exact elapsed time (`epoch(end - start)`), reported in minutes or hours
  with fractions. Do not count calendar/clock boundaries.

### Reportable tickets
A ticket is **reportable** (counted in every ticket metric) only if all of these are true:
- `customer_id` is not NULL (NULL = spam / unmatched sender),
- the customer is not internal (`customers.is_internal = false`),
- `status <> 'merged'` (merged tickets are duplicates of the ticket in `merged_into`).

Time logs, CSAT responses and events that belong to non-reportable tickets are excluded too.

### Status
- `tickets.status` is a **nightly snapshot**. The real-time source of truth for a ticket's
  current status is the **latest `status_change` event** in `ticket_events`.
- Tickets can be reopened (`solved` → `open`) and solved again.

### Agents
- `agents.agent_name` is a display name and is **not unique** (there are two people named
  "Sam Lee", one in Tier1 and one in Tier2). Always identify agents by `agent_id`.
- `is_bot = true` is the Answer Bot. Bot replies are **not** a first response.
- A **current agent** is a human (`is_bot = false`) with `left_at IS NULL`.

### First response time (FRT) and SLA
- **FRT** = exact minutes from `tickets.created_at` to the earliest `agent_reply` event by a
  **human** agent. Internal `note` events are not replies. Tickets without a human reply yet
  have no FRT and are left out of FRT averages.
- **First-response SLA met** if FRT ≤ `sla_targets.first_response_minutes` for the ticket priority.
  **SLA attainment** = tickets met / tickets with an FRT, pooled over tickets (not an average
  of per-agent rates).
- For team metrics, a ticket belongs to the team of the agent who sent the first human reply.

### Resolution time
- Only tickets whose current status is `solved` or `closed` have a resolution time.
- **Resolution time** = exact hours from `created_at` to the **latest** `status_change` to
  `solved` (the final solve if the ticket was reopened).

### CSAT
- Customers may answer the survey more than once. Only the **latest response per ticket**
  (by `submitted_at`) counts. A response with `score IS NULL` means the survey was opened but not
  answered. It is ignored, as if it did not exist.
- **Satisfied** = score 4 or 5. **CSAT %** = satisfied tickets / rated tickets × 100.

### Workload
- **Tickets per agent** = reportable tickets by `assignee_id`, by `created_at` in New York time.
- **Handle time** = sum of `time_logs.minutes`. Each row is a separate work session, and
  identical minute values on different rows are separate work. Handle time is attributed to
  the team of the agent who logged it (`time_logs.agent_id`), by `logged_on`.
- Rankings that ask for the "top N including ties" use standard competition rank
  (`RANK()`): every row whose rank ≤ N is returned.
