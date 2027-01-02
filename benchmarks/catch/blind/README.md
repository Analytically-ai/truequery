# The blind set: how it was made

The catch table reports two sets of cases. The **blind set** (40 cases, 20 pairs) was written by a session that was
given nothing about TrueQuery and, as its transcript shows, never looked at it. The **main set** was written by the TrueQuery team, who know what the checker looks for, so
its numbers are likely to flatter TrueQuery. This file says how the blind set was made and checked, so you can judge it.

## A set we set aside

An earlier set of 16 cases (8 pairs), called "set B" in the runner's output, was also meant to be blind. Its writer,
a Claude Code session, was started inside our own project folder, where its context was loaded automatically with our
internal project notes. Those notes describe TrueQuery's rules and past results. So set B is not blind. It stays in
the repository and in the runner's output, labelled "not blind", but it is left out of every published number. A
first attempt at the 40 cases was started the same way, so we set it aside before any run and wrote the 40 again as
described below.

## How the blind 40 were written

- **The writer:** one headless Claude Code session (model Claude Opus 5.5, Claude Code 2.1.358), started on
  2027-01-01 at 18:17 US Pacific time. It finished at 18:29, after 14 turns.
- **What it started with:** the prompt below, and nothing of ours. It ran in a new, empty folder with a fresh home
  folder and a fresh Claude Code configuration: no project or user settings, no memory, no plugins, no skills, no MCP
  servers. Its first log line records `plugins: []`, `skills: []` and `mcp_servers: []`. Its tools were Read, Write,
  Edit, Bash and Glob.
- **No TrueQuery:** TrueQuery wasn't on the writer's PATH. The first Python on that PATH had only the standard library
  and DuckDB 2.0.1 (SQLite 3.50.4), with no pip; the rest of the PATH was the operating system's own folders. The
  launch script refused to start if `truequery` was on that PATH or if either Python could import it. The prompt doesn't name TrueQuery or describe what it checks.
- **What it chose:** both databases, their business rules, the questions, the 20 kinds of mistake and the data are
  its own. It checked every pair itself: in each, the planted and clean queries give different answers on its data,
  and the clean answer follows its rules (`VERIFY.md`, `verify.py`). We re-ran its check and got the same result
  (20 of 20 pairs).
- **Its transcript, checked afterwards:** TrueQuery isn't mentioned in it, in any spelling. It made 13 tool calls
  (7 Bash, 5 Write, 1 Edit), all inside its own folder. It installed nothing and used no network. Asked at the end
  what it knew beyond the prompt, it listed Claude Code's standard system prompt and environment details (folder,
  operating system, date), and said there were no memory files or other documents.

The transcript is published with this file (`blind-writer-transcript.jsonl`), with folder paths, the username and
session IDs replaced or removed. Nothing else was changed. It keeps every message, tool call and tool result, and
leaves out token and rate-limit counters. sha256 of that file: `f7712e593ba78d99a3dea6ff92460b3efe283db419029d3a8daa5b4e39381eba`.

## The writer's prompt, in full

~~~~text
You are writing test cases for a benchmark of SQL mistakes. Write them from your own experience only. Don't open, list or search any folder on this computer other than the current one, don't search the web, and don't run any SQL checking tool. Write only in ./out/.

Step 1: design two small databases of your own, on business topics of your choosing (not retail orders and not shipping logistics), one for SQLite and one for DuckDB. For each, write `out/schemas/<name>.sql` (CREATE TABLE and INSERT statements, 4 to 8 tables, a few dozen rows, the kinds of messiness real data has) and add its business definitions to `out/RULES.md` (what counts as active, test or internal rows, how each metric is defined, time zones, units), the way a data team would write them down.

Step 2: write 20 pairs (40 cases) of SQL queries, split across the two databases (at least 8 pairs each). Each pair answers one business question an analyst might be asked about that data, following your RULES.md:
- `<id>_planted.sql`: a query with exactly ONE realistic mistake that makes the answer wrong on this data, the kind an analyst or a coding agent really makes (choose freely from your own experience: joins, NULLs, dates and time zones, filters, grouping, ratios, deduplication, units, ranking, anything). It must run without error. Use a wide variety of mistakes across the 20 pairs; don't repeat one mistake class more than 3 times.
- `<id>_clean.sql`: a correct query for the same question. It must run and give the right answer. Make at least 7 of the clean ones "tricky": they look like they might have the mistake but don't (for example a join that looks like it could repeat rows but can't on this schema).
Verify every pair yourself: load each schema into a scratch database (python3 -I with sqlite3 and the `duckdb` package, both already installed; install nothing) and show that planted and clean give different results, and that the clean result is right by your RULES.md. If you can't make a pair differ on the data, drop it and write another (you may add rows to the data, as long as every earlier pair still verifies).

Each file starts with one neutral comment line stating the question only (never the mistake). Ids: `blind3_<db>_<nn>` (db = sqlite or duckdb, nn from 01).

Also write `out/cases.yaml`:
```
version: 1
cases:
- id: blind3_sqlite_01_planted
  target: sqlite            # or duckdb
  mistake_class: <your own short name for the mistake>
  label: planted            # or clean
  tricky_control: false     # true for a tricky clean one
  sql_file: cases/<db>/<file>.sql
  description: <one sentence: the question, and for a planted one the mistake and its effect on this data>
  schema: schemas/<name>.sql
```
and `out/VERIFY.md`: per pair, the two results (row counts and the differing values) and why the clean one is right. Save the script you used to verify as `out/verify.py`. Put the SQL files in out/cases/sqlite/ and out/cases/duckdb/.

No network and no package installs. At the end, say: the list of ids with their mistake classes, which clean ones are tricky, anything you couldn't make work, every file you opened, and everything you knew at the start beyond this message (any instructions, documents or memories in your context), listed plainly.
~~~~

## Who set the scope labels, and when

"In scope" means TrueQuery's documentation says a rule that is on by default, at warning or error level, or one of
`verify --query`'s result checks, applies to the planted mistake. Advisory findings don't count as catches; they are
shown in their own column. Rules that are off by default don't count, even when they name the mistake.

TrueQuery's main developer, a Claude Code session working under the owner's direction, set the labels from TrueQuery's public documentation (`docs/checker.md`), applied to each
case's SQL, schema and data. TrueQuery was not run. The order, all on 2027-01-01, US Pacific time:

1. 18:29: the writer finished.
2. 18:38: the 40 cases, schemas, rules and the writer's own check were committed with their hashes to our
   evaluation repository.
3. 18:41: the scope labels were committed (sha256 of the labels file `37c6b35d2ecf9bcad66b2db58c7fd05cee334e7ce0c94038073cf6361449cbc6`).
4. Later: the first TrueQuery run on these cases.

The same day we checked the 40 against the main set: none repeats a main-set query, and the closest pair is 56%
similar as text.

7 of the 20 pairs are in scope (6 SQLite, 1 DuckDB):

| Pair | In scope | Expected rule | Why |
|---|---|---|---|
| `blind3_sqlite_01` | no | none | is_test = 0 dropping NULL flags: no default rule (null-equality-comparison is only = NULL) |
| `blind3_sqlite_02` | no | none | billing interval not normalised: business meaning |
| `blind3_sqlite_03` | yes | `result/join-fanout` | fx_rates joined on currency only (key month, currency) repeats payments rows (primary key payment_id) and the query sums payments.amount_cents |
| `blind3_sqlite_04` | yes | `result/join-fanout` | in scope by the data: invoices 5005 and 5015 each have two failed May charges, so the join repeats invoices rows (primary key invoice_id) and the query counts invoices.account_id; the planted mistake itself is counting rows, not distinct accounts |
| `blind3_sqlite_05` | yes | `sql/not-in-nullable-subquery`, `result/empty-result` | NOT IN over invoices.subscription_id, which is nullable; the answer has 0 rows |
| `blind3_sqlite_06` | yes | `sql/between-date-on-timestamp` | accounts.created_at holds times (TEXT, UTC) and is filtered with BETWEEN date literals |
| `blind3_sqlite_07` | yes | `sql/integer-division-truncation` | SUM(CASE ... 1 ELSE 0) / COUNT(*) in SQLite: integer by integer |
| `blind3_sqlite_08` | yes | `sql/left-join-null-rejecting-where` | conditions on users (the nullable side) in WHERE after LEFT JOIN users |
| `blind3_sqlite_09` | no | none | AVG skipping NULLs that mean zero: no default rule; the column isn't all NULL |
| `blind3_sqlite_10` | no | none | a OR b AND c without parentheses: no rule |
| `blind3_duckdb_01` | no | none | UTC to local day: no rule; the BETWEEN is on a DATE, not a timestamp |
| `blind3_duckdb_02` | no | none | bot reply counted: business meaning |
| `blind3_duckdb_03` | no | none | ROW_NUMBER ordered ascending keeps the earliest answer: direction, not a missing tiebreaker |
| `blind3_duckdb_04` | no | none | date_diff counts hour boundaries: no rule |
| `blind3_duckdb_05` | no | none | GROUP BY a non-unique name: no rule (group-by-bare-column is about ungrouped columns) |
| `blind3_duckdb_06` | no | none | average of ratios: sql/average-of-ratios is off by default |
| `blind3_duckdb_07` | no | none | LAST_VALUE default frame: no rule |
| `blind3_duckdb_08` | no | none | ROW_NUMBER cuts ties for a top-N: no rule |
| `blind3_duckdb_09` | yes | `sql/count-star-after-left-join` | COUNT(*) after agents LEFT JOIN june_tickets; no contract declares a key |
| `blind3_duckdb_10` | no | none | SUM(DISTINCT) collapses equal values: sql/distinct-dedup-bandaid is off by default and is about SELECT DISTINCT |

## Case hashes

sha256 of every file in the blind set, as frozen at 18:38 on 2027-01-01 (paths are relative to this folder):

```
797a0b258813947fbcbf3419b7a454758a059ad7920df6de61d775047dc2abab  cases.yaml
2d450ecba2aa63f5a47b0573ef466cf3f3303061ee74a5f3eda36ed811c6e0e7  cases/duckdb/blind3_duckdb_01_clean.sql
c69da5becf472d39063336b0ad1e017f02031d726a33d8f5fbbcb6ad8feefd2f  cases/duckdb/blind3_duckdb_01_planted.sql
6eef14690df877388e540687b4de0c4931fa2ca12c5aa22f38393ae0ade2d11b  cases/duckdb/blind3_duckdb_02_clean.sql
2b1f2cb44c53f32ee06bba247030c31f24f01806646c57de28a29e8848b7b377  cases/duckdb/blind3_duckdb_02_planted.sql
de766e8badd7ece5bbc743803a16d9fcc641e62cb4316e5cdf4549488ae09f9e  cases/duckdb/blind3_duckdb_03_clean.sql
113b8911f8a71519ca1c15e3a035d8e322a43c9ae4a859e53eb027a5433333ca  cases/duckdb/blind3_duckdb_03_planted.sql
fcb32a3ecf7abc33570bbe888f7d2584bcec20d463bce168bfa03a72c290d2fb  cases/duckdb/blind3_duckdb_04_clean.sql
c3e4bbc22df8412535e2ed3b6f359bcb009368d7486bbf7f1a8f6064c7f29dd2  cases/duckdb/blind3_duckdb_04_planted.sql
3dc0a4e5e45a900ab656ef3ae48739350c4972b4811edabf6628f10aaccab2ae  cases/duckdb/blind3_duckdb_05_clean.sql
73b81bd47e50e2e3651023ab3b6d5851e17e26fd6ffe5c0dc3120820c28a9b21  cases/duckdb/blind3_duckdb_05_planted.sql
1140f2fec7846a777117886b58d224796fbef847231996bdf7b4cafe3ce5df74  cases/duckdb/blind3_duckdb_06_clean.sql
ab4ea28bef93630d3c3622df2cd6e868c169b0578a63ccdaf3cba4d168c3a177  cases/duckdb/blind3_duckdb_06_planted.sql
adc9ad17cba62d675be1e383848e66fc5b5bd8165f8610995fd4d1580057ee1a  cases/duckdb/blind3_duckdb_07_clean.sql
46b1a96ddeca2e8f667c8a2e43ae091bcd0367e85505a9b60bd0fa1546a6aa14  cases/duckdb/blind3_duckdb_07_planted.sql
862d459ea99151fa1018dffce7ea136a88ad2b3c7ff8cc0504d3ff7adf955865  cases/duckdb/blind3_duckdb_08_clean.sql
30dc96e7293988c75bc0ff04d6bd86e9aa35b549cbc46f9c8e37dbb9dc5469d5  cases/duckdb/blind3_duckdb_08_planted.sql
660dd490a4c4f05780e2de37602455481a9fe030fb8d9f36b76db5f2c7e01a14  cases/duckdb/blind3_duckdb_09_clean.sql
1e16b4a601613e097e67ffa39206ef95ed4d7b1a8f4856e940d43fc94db66847  cases/duckdb/blind3_duckdb_09_planted.sql
1b7e26e6a39b4ebe646c1171c92e0fbab594323c1548812f5b100d68f5c20c7d  cases/duckdb/blind3_duckdb_10_clean.sql
8e4bb6f6a03a70bdab0e2af5203bd2d51cb1ced051dfb4edfb957dbb1f08e9d0  cases/duckdb/blind3_duckdb_10_planted.sql
06b899da05262a8cded53b6a23a2bcee2c67311f341e5519c7ffdf5efda70ea6  cases/sqlite/blind3_sqlite_01_clean.sql
133bf960edf0e550fbd6c4c48508e36639e32b3cadadd9db37ac91479269424c  cases/sqlite/blind3_sqlite_01_planted.sql
f31577d8e64045416bcc60102b8c58c3d24fc40655c56c0643d862e9a37a2e83  cases/sqlite/blind3_sqlite_02_clean.sql
ea850464ed826a38454719ec41a47a48254fc2b02b6dab7098af67739cc7b1da  cases/sqlite/blind3_sqlite_02_planted.sql
cf546f6550c0ddd8e3d796e6e7ba224c80518b2c61cca98e812e3a492f98a78a  cases/sqlite/blind3_sqlite_03_clean.sql
2de15c79825a7d3c0d6b5c13ba5cfe2bf977de1cf5f2cecd9ae5f877ab89036c  cases/sqlite/blind3_sqlite_03_planted.sql
aa429f0c7ebf370b46432ceac058b4b9e34c6f43b6463232f24094f74010657d  cases/sqlite/blind3_sqlite_04_clean.sql
0732643003ef56b92c7dd7d8cab00ef8e357a5eeee6f857ce795e606d1176130  cases/sqlite/blind3_sqlite_04_planted.sql
9093a86c8b147dcf4058fa1059fb19809edeebf8836ba71dcc09ac5b70db17a7  cases/sqlite/blind3_sqlite_05_clean.sql
386158c11e2442bddff7d7eb9253206ec1e60156f8c30d6d84476d0619e565b1  cases/sqlite/blind3_sqlite_05_planted.sql
5e820654046a88e7524ee00e450a1bd1fdc872cf9da8c75295f818d93bdaa258  cases/sqlite/blind3_sqlite_06_clean.sql
66859de491f7f7f2664fb89f3c3935e504122cf8719c54f06024aedb6742a294  cases/sqlite/blind3_sqlite_06_planted.sql
55f8613c0391ab094361ff785a0d130e40ee86d370a41bc2cf1aa1fe12226b4a  cases/sqlite/blind3_sqlite_07_clean.sql
5a8152b3bc53409bd6629edec90fce5c6c0f2c8c6f1bd09323844cfb63518b62  cases/sqlite/blind3_sqlite_07_planted.sql
5b9a100c3a085e2eae4da479ae55a45846ff22fbed12e9bf4a7832e3d50e7f22  cases/sqlite/blind3_sqlite_08_clean.sql
5c4cd0fa351836931ca72be1ad939f10d55b10f9aa0f4197b48695418cdc930e  cases/sqlite/blind3_sqlite_08_planted.sql
36e7baecf09bb80bdc44ba585200eba6ef4a6f5c8b96445f7aa5cae30291c937  cases/sqlite/blind3_sqlite_09_clean.sql
13547bd9bdd5d70c9c21dd1f845d3e9f5194ea441fd7dc1bd33a9ac1068ac811  cases/sqlite/blind3_sqlite_09_planted.sql
c0f660d1eba4bc3b90ebc74ffb3e57fa71cb07559a4eb68520d624ac33f75e74  cases/sqlite/blind3_sqlite_10_clean.sql
6785a349aa6b27bebadd00882ffcf20f3f5a0c717094b74727e8625d538677ba  cases/sqlite/blind3_sqlite_10_planted.sql
b7b3dfdc70cf4e91f39cbde41797d6b0bd68e02903661c4acee3b5700be65a65  RULES.md
98e7f62734c1c9dc69357dd29d055b8a0693b1dd8e07a069626928e8337323e5  schemas/cloudnote_billing.sql
6f0a5d1052495f6cde3645a0f52a738c5fa32b7b4854cab8ea591e23e34a41f6  schemas/helphub_support.sql
4037cd94f90884e2152e42f0b56f3e8c57f682e83bfcfab87acdcad408de056d  VERIFY.md
71f237fc83c86c95e2f3aee9be71aa0a038dd5d0025a5e5d914effb81dd008c3  verify.py
```
