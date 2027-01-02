# Verification

Run with `python3 -I out/verify.py` (sqlite3 3.50.4, duckdb 2.0.1). For every pair the script loads
the schema into a fresh in-memory database, runs both queries, and asserts that (a) the results differ
and (b) the clean result equals the hand-derived answer hard-coded in `EXPECTED`.
Last run: **20 pairs checked, 0 failures.** Floats are shown rounded to 2 decimals.

Scope shorthand:
- *Real accounts* (SQLite): excludes 5 (is_test=1), 8 (`CloudNote.io`), 11 (`example.com`).
  Accounts 4 and 9 (is_test NULL) are real.
- *Paying non-test subscriptions* (SQLite): 101, 102, 104, 105, 107, 110, 113, 115, 116.
  Their MRR in cents: 101 25000, 102 4500 (1000×5×0.9), 104 16000 (2000×8), 105 6000, 107 75000 (5000×20×0.75),
  110 2400, 113 24000 (1000×30×0.8), 115 10000, 116 4800. Total 167,700 = $1,677.00.
- *Reportable tickets* (DuckDB): every ticket except 1005 (internal customer), 1008 (merged), 1014 (NULL customer).

---

## SQLite: CloudNote billing

### blind3_sqlite_01: MRR by tier (null_flag_equality_filter, tricky clean)
| tier | planted | clean |
|---|---|---|
| enterprise | 750.00 | 750.00 |
| starter | **333.00** | **357.00** |
| team | **510.00** | **570.00** |

3 rows each. Clean: starter = 102+110+113+116 = 4500+2400+24000+4800 = 35,700 cents; team = 101+104+105+115 =
25000+16000+6000+10000 = 57,000; enterprise = 107 = 75,000. The planted `is_test = 0` evaluates to NULL for accounts 4
and 9, dropping sub 105 ($60) and 110 ($24). The clean `IS NOT 1` is null-safe.

### blind3_sqlite_02: ARR by country (billing_interval_not_normalized)
| country | planted | clean |
|---|---|---|
| DE | 1920.00 | 1920.00 |
| GB | 540.00 | 540.00 |
| NO | **48.00** | **576.00** |
| US | **12314.00** | **17088.00** |

Clean ARR = 12 × MRR: US = 12 × (25000+6000+75000+2400+24000+10000) = 12 × 142,400 = 1,708,800 cents; NO = 12 × 4800.
The planted query uses the raw interval price, which happens to be right for annual plans and 1/12 of the truth for monthly ones.

### blind3_sqlite_03: net collected USD by month, Q2 (fx_join_missing_key_fanout, tricky clean)
| month | planted | clean |
|---|---|---|
| 2024-04 | **2725.12** | **728.83** |
| 2024-05 | **16949.92** | **5453.32** |
| 2024-06 | **2312.72** | **1695.98** |

Clean, succeeded payments of real accounts (7024 is internal account 8):
- Apr: USD 25000+6000+2400 = 33,400; EUR 18500+14000+4400 = 36,900 × 1.07 = 39,483 → 72,883 cents.
- May: USD 25000+2400+288000 = 315,400; EUR 18500+176000+14000+4400 = 212,900 × 1.08 = 229,932 → 545,332.
- Jun: USD 25000+2400+10000+150000−30000 (refund 7040) = 157,400; EUR 14000−7000 (refund 7031)+4400 = 11,400 × 1.07 = 12,198 → 169,598. Failed refund 7041 is ignored.
The planted currency-only join multiplies each EUR row by the sum of all six EUR rates (6.48), e.g. Apr = 33,400 + 36,900×6.48.
The clean LEFT JOIN is on (month, currency), the primary key of `fx_rates`, so it cannot fan out.

### blind3_sqlite_04: accounts with a failed charge per month (count_rows_not_distinct_entities)
| month | planted | clean |
|---|---|---|
| 2024-04 | 1 | 1 |
| 2024-05 | **5** | **3** |
| 2024-06 | 2 | 2 |

Failed charges: Apr 7017 (acct 4). May 7006, 7007 (acct 1), 7019, 7020 (acct 4), 7032 (acct 12), which is 5 rows but 3 accounts.
Jun 7021 (acct 4), 7037 (acct 7).

### blind3_sqlite_05: paying subs with no June invoice (not_in_subquery_with_null, tricky clean)
Planted: **0 rows**. Clean: **4 rows**: 102 Birch & Co, 104 Cobalt Labs, 107 Evergreen Health, 113 Juniper Schools.
June invoices cover subs 101, 105, 110, 111, 112, 115, 116, plus invoice 5031 with subscription_id NULL (a services invoice).
The four annual subscriptions have no June invoice. In the planted query the NULL in the NOT IN list makes every
predicate NULL. The clean query keeps NOT IN but filters `subscription_id IS NOT NULL` inside the subquery.

### blind3_sqlite_06: March 2024 signups (between_date_excludes_last_day, tricky clean)
Planted **3**, clean **4**. Real accounts created in March: 15 (03-01 00:00:00), 6 (`2024-03-05T16:20:00`, ISO format),
7 (03-18), and 9 (03-31 22:10, is_test NULL so real). Account 8 is internal. As text, '2024-03-31 22:10:00' > '2024-03-31',
so the planted query drops account 9. The clean query applies BETWEEN to `date(created_at)`, which is inclusive
and correctly parses the `T` row.

### blind3_sqlite_07: charge success rate by method, Q2 (integer_division, tricky clean)
| method | attempts | planted | clean |
|---|---|---|---|
| ach | 1 | 100.0 | 100.0 |
| card | 19 | **0.0** | **57.89** |
| sepa | 6 | 100.0 | 100.0 |
| wire | 1 | 100.0 | 100.0 |

Card charges from real accounts in Q2: 11 succeeded (7005, 7008, 7009, 7018, 7025, 7026, 7027, 7034, 7035, 7036, 7038) and
8 failed (7006, 7007, 7017, 7019, 7020, 7021, 7032, 7037). 11/19 = 57.89%. Internal 7024 and all refund rows are excluded.
In the planted query, `11 / 19` is integer division in SQLite and gives 0. `AVG()` in the clean query always returns a REAL.

### blind3_sqlite_08: active users per paying account (left_join_filter_in_where)
Planted **7 rows**, clean **9 rows**. Both agree on: Acme 2 (users 1, 2), Birch 1 (5), Cobalt 1 (7), Evergreen 2 (10, 11),
Fjord 1 (13), Granite 1 (14), Juniper 3 (15, 16, 17). Only the clean query also lists **Dune Media 0** and **Lumen Partners 0**.
Excluded users: 3 (last login 04-20), 4 (@cloudnote.io support), 6 and 18 (never logged in), 8 (deactivated 06-22),
9 (last login 05-02), 12 (05-31 is outside the 30-day window). User 11 (06-01 00:30) and user 5 (06-30 21:00) are inside the window.
The WHERE conditions on `u.*` in the planted query remove the NULL-extended rows for the accounts with no active users.

### blind3_sqlite_09: average discount (avg_ignores_null_meaning_zero)
Planted (9, **13.75**), clean (9, **6.11**). Discounts on the 9 paying subs: 10, 25, 20, 0 and five NULLs (= 0).
55/9 = 6.11. The planted AVG ignores the NULLs and gives 55/4 = 13.75.

### blind3_sqlite_10: paying subs started in 2024 by tier (and_or_precedence)
| tier | planted | clean |
|---|---|---|
| enterprise | **2** | **1** |
| starter | **5** | **4** |
| team | **5** | **3** |

Clean: 102, 110, 113, 116 (starter), 104, 105, 115 (team), 107 (enterprise). Sub 101 started in 2023.
Without parentheses the planted WHERE reads `active OR (past_due AND 2024 AND not test)`, so 101 (2023), 106 (test), 109 (internal)
and 112 (example.com) come back in.

---

## DuckDB: HelpHub support

### blind3_duckdb_01: tickets per New York day, June 3–9 (utc_date_instead_of_local)
| day | planted (UTC) | clean (NY) |
|---|---|---|
| 06-03 | 3 | 3 |
| 06-04 | 2 | 2 |
| 06-05 | **3** | **2** |
| 06-06 | **2** | **3** |
| 06-07 | **2** | **1** |
| 06-08 | 1 | 1 |
| 06-09 | **1** | **2** |

7 rows each. NY (EDT = UTC−4): 06-03 {1001, 1002, 1003 (UTC 06-04 02:30)}; 06-04 {1004, 1006 (UTC 06-05 03:15)};
06-05 {1007, 1009}; 06-06 {1010, 1011, 1012 (UTC 06-07 01:10)}; 06-07 {1013}; 06-08 {1015}; 06-09 {1016, 1017 (UTC 06-10 02:00)}.
Ticket 1023 (UTC 06-03 03:30) is NY 06-02, so it is out of range in the clean query. The planted query counts it on 06-03.

### blind3_duckdb_02: average FRT minutes by priority (bot_reply_counted_as_first_response)
| priority | planted (n, avg) | clean (n, avg) |
|---|---|---|
| high | 5, 47.0 | 5, 47.0 |
| low | 3, 310.0 | 3, 310.0 |
| normal | **9, 63.48** | **8, 82.75** |
| urgent | **3, 21.72** | **3, 30.0** |

Human FRTs: urgent 1004 20, 1009 25, 1016 45 → 30.0. Normal: 1002 30, 1011 90, 1013 12, 1015 360, 1017 30, 1018 60, 1021 20,
1022 60 → 662/8 = 82.75. Ticket 1006 has only a bot reply and a note, so it has no FRT. The planted query takes bot greetings
(10–30 s) as the first response for 1002, 1006, 1009, 1013, 1017, 1021. Note events are excluded in both queries.

### blind3_duckdb_03: overall CSAT (dedup_keeps_earliest_not_latest)
Planted (11 rated, **7** satisfied, **63.64%**). Clean (11, **8**, **72.73%**).
Latest non-null score per reportable ticket: 1001 5, 1002 4 (resubmitted 2→4), 1004 5, 1007 1 (2→1), 1009 3, 1011 5, 1012 4,
1015 5, 1016 2, 1019 4, 1020 5. That is 8 of 11 satisfied. 1013 has only a NULL score, and 1005 is internal.
The planted query keeps 1002's first score, 2.

### blind3_duckdb_04: average resolution hours by priority (date_diff_counts_boundaries)
| priority | n | planted | clean |
|---|---|---|---|
| high | 5 | **15.0** | **14.87** |
| low | 2 | **6.5** | **6.75** |
| normal | 5 | **8.6** | **8.65** |
| urgent | 3 | **2.67** | **3.17** |

Current status is taken from the latest status_change, so 1021 (reopened, still open) is excluded and 1003 (closed) is included.
Exact hours to the final solve: urgent 2.75, 3.5, 3.25 (avg 3.17). High: 1001 3, 1007 26 (final solve after reopen),
1012 40.83, 1020 2, 1023 2.5 (avg 14.87). Normal: 2.25, 2.33, 0.67, 17.5, 20.5 (avg 8.65). Low: 11, 2.5 (avg 6.75).
`date_diff('hour')` counts hour boundaries crossed instead (e.g. 1004 14:00→16:45 gives 2, 1011 23:50→02:10 gives 3).

### blind3_duckdb_05: urgent/high tickets per agent (group_by_non_unique_name)
Planted **3 rows**: Ana Ortiz 1, Priya Nair 4, **Sam Lee 3**. Clean **4 rows**: 1 Ana Ortiz 1, **2 Sam Lee (Tier1) 1**,
**3 Sam Lee (Tier2) 2**, 4 Priya Nair 4. The tickets are 1001 (agent 1); 1023 (agent 2); 1009, 1012 (agent 3);
1004, 1007, 1016, 1020 (agent 4). Agents 2 and 3 are different people with the same display name.

### blind3_duckdb_06: SLA attainment by team (average_of_ratios, tricky clean)
| team | tickets | planted | clean |
|---|---|---|---|
| Tier1 | 11 | **83.33** | **81.82** |
| Tier2 | 8 | 75.0 | 75.0 |

Tier1: Ana 5/5 (1001, 1010, 1013, 1017, 1021). Sam Lee #2 4/6 (misses: 1003 630 > 480, 1015 360 > 240). Pooled 9/11 = 81.82%.
The planted query averages the agent rates, (100 + 66.67)/2 = 83.33. Tier2: agent 3 4/4 and Priya 2/4 (1007 90 > 60, 1016 45 > 30),
so pooled and averaged are both 75%. The clean `100 * COUNT(...) / COUNT(*)` looks like integer division, but DuckDB's `/`
on integers returns DOUBLE.

### blind3_duckdb_07: tickets by current status from event log (last_value_default_window_frame, tricky clean)
| status | planted | clean |
|---|---|---|
| closed | 1 | 1 |
| open | **3** | **1** |
| pending | 2 | 2 |
| solved | **16** | **14** |

Latest status_change per reportable ticket: 1003 closed; 1010, 1022 pending; 1021 open (reopened on 06-19, even though the
nightly `tickets.status` still says solved); the other 14 are solved. Tickets 1006 and 1017 have no status events.
With the default frame (unbounded preceding to current row), LAST_VALUE returns each row's own status, so after DISTINCT,
1003 (solved, closed), 1007 and 1012 (solved, open) and 1021 (solved, open) appear under two statuses each.

### blind3_duckdb_08: top 3 customers by tickets including ties (ranking_ties_cut_by_row_number)
Planted **3 rows**. Clean **4 rows**: Northwind Bank 5 (rank 1), Orbit Games 4 (2), Pinecone Dental 3 (3), **Tidewater Insurance 3 (3)**.
Counts: Northwind {1001, 1004, 1011, 1017, 1020}, Orbit {1002, 1009, 1015, 1021}, Pinecone {1003, 1013, 1023},
Tidewater {1012, 1016, 1022}, Quarry 2, Riverbend 2 (merged 1008 excluded), Sable 1. The planted ROW_NUMBER drops Tidewater at the tie.

### blind3_duckdb_09: June tickets per current human agent incl. zero (count_star_on_outer_join)
5 rows each. Both: Ana 5, Sam Lee (2) 6, Sam Lee (3) 5, Priya 4. **Mei Chen: planted 1, clean 0.**
Agent 1 has 1001, 1010, 1013, 1017, 1021 (internal 1005 excluded). Agent 2 has 1002, 1003, 1011, 1015, 1019, 1023.
Agent 3 has 1006, 1009, 1012, 1018, 1022. Agent 4 has 1004, 1007, 1016, 1020. Bot 5 and departed agent 6 are out of scope.
Mei (hired 06-20) has no tickets, and COUNT(*) counts her NULL-extended row.

### blind3_duckdb_10: June handle minutes per team (sum_distinct_drops_duplicate_values, tricky clean)
| team | planted | clean |
|---|---|---|
| Tier1 | **90** | **220** |
| Tier2 | **160** | **325** |

Clean: Tier1 = agent 1 (30+15+15+15+25 = 100) + agent 2 (20+30+20+30+20 = 120) = 220. Log 7 on internal ticket 1005 is excluded.
Tier2 = agent 3 (30+25+45+30 = 130) + agent 4 (45+30+30+60+30 = 195) = 325. SUM(DISTINCT) keeps only {15, 20, 25, 30} = 90
and {25, 30, 45, 60} = 160. The clean plain SUM is safe because time_logs → agents/tickets/customers are all many-to-one
joins on primary keys, so no log row is repeated.
