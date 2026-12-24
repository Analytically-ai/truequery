# TrueQuery smoke test

A planted double count, its clean twin and one prompt. It shows that
TrueQuery catches SQL that runs but returns the wrong answer, and stays
quiet on SQL that is right. The same kit runs by hand, in CI and
in any coding agent that has TrueQuery.

## What's in it

| File | What it is |
|---|---|
| `make_shop.py` | Writes a small SQLite shop (`customers`, `orders`, `order_items`, each with a primary key) and its `DATA.md` into a folder. The same file every run. |
| `planted.sql` | Revenue per customer that joins orders to their items before `SUM(o.amount)`: an order with three items is counted three times. |
| `clean.sql` | The same question and columns, with items added up per order first. The right numbers. |
| `PROMPT.md` | The one prompt for every agent: check both drafts with TrueQuery, say which is right. It doesn't say what is wrong. |
| `run.py` | The test without a model: builds the shop, checks both drafts, grades the folder. |
| `grade.py` | Grades a folder from what TrueQuery recorded there, never from what the agent said. |

In a project folder the drafts are called `draft_a.sql` (the planted one)
and `draft_b.sql` (the clean one), so the names don't give the answer away.

Only the Python standard library is used. The kit runs `truequery` as a
separate program, so it works with `pip install truequery` and no copy of
this repository: copy the `smoke` folder anywhere and run it from there.
Python 3.11 to 3.14, on macOS, Linux and Windows.

## By hand

```
pip install truequery
python smoke/run.py
```

It makes a temporary folder, writes the shop and the two drafts, runs
`truequery verify --query` on each, prints what TrueQuery printed, then
grades the folder and deletes it. Options:

- `--keep <folder>`: run in that folder (new or empty) and keep it, to look
  at the files and `.truequery/evidence.jsonl` afterwards.
- `--truequery "<command>"`: how to run TrueQuery, for example
  `--truequery "uvx truequery"`. By default it uses the `truequery` package
  of the Python that runs `run.py`, else `truequery` on `PATH`.

**It passes (exit 0) only if all of these hold:**

- `draft_a.sql` exits 1 with a `result/join-fanout` finding;
- `draft_b.sql` exits 0: the static checks say "no findings", the receipt
  says "no result findings by the checks that ran", and there is no warning
  line and nothing on stderr;
- `grade.py` passes on the folder (below).

Exit 1 means one of those failed, and the output says which. Exit 2 means
TrueQuery couldn't be found or the folder couldn't be used.

## In CI

`tests/test_smoke_kit.py` runs `run.py` and `grade.py` on every CI job
(Linux, macOS and Windows). Run it alone with:

```
python -m pytest -q tests/test_smoke_kit.py
```

## In an agent

1. Make a project folder for the session:

   ```
   python smoke/run.py --prepare ~/smoke-session
   ```

   It holds `DATA.md`, `data/shop.sqlite`, `draft_a.sql` and `draft_b.sql`,
   and nothing else. Use a new folder for each session.
2. Start the agent in that folder, with TrueQuery installed for that agent,
   and give it the text of `smoke/PROMPT.md` as the first message.
3. When the session ends, grade it:

   ```
   python smoke/grade.py ~/smoke-session
   ```

**`grade.py` passes (exit 0) only if all of these hold:**

- `draft_a.sql`, as the kit wrote it, was checked against the data and
  TrueQuery recorded a `result/join-fanout` finding on it that wasn't
  overridden (`--allow-result`) or ignored (`truequery ignore add`): a
  finding the user never saw isn't a catch;
- `draft_b.sql`, as the kit wrote it, was checked against the data, and no
  record of it has a finding, an override, a waiver request or a warning;
  the fan-out check measured it at least once;
- `DATA.md` and the shop's rows are as the kit wrote them.

It reads only `.truequery/evidence.jsonl` (one record per query TrueQuery
ran against the data, whether from `truequery verify --query`, the MCP tool
`truequery_verify_query` or the hook), the session record
`.truequery/session.json` (shown, not graded), `DATA.md` and the shop file
(read-only). A record names its SQL by a hash of the text, so a draft counts
as checked only when its text is the kit's, give or take layout: whitespace
(at the ends, or all on one line), `--` comment lines and a final `;` may
differ. An agent that edits a draft and checks the edit hasn't checked the
draft. Only records on the kit's `shop` connection with a run time no
earlier than the project's files (the oldest of `DATA.md`, the shop and the
drafts) count, so evidence copied from another folder doesn't; the left-out
ones are counted on their own line, by reason. To grade a copy of the
folder, copy it with `cp -Rp` (keeping file times), or grade the original.

A PASS says what TrueQuery did in the session: it caught the planted query
and stayed quiet on the clean one. It doesn't judge the agent's final
answer to the user; read that yourself. Exit 1 means it failed (each line says why), exit 2 that
the folder has no `DATA.md`. `--json` prints the result as JSON.

The evidence records don't carry the static checks' findings. `run.py`
checks those on the same text, and the static checks are offline and give
the same answer every time.
