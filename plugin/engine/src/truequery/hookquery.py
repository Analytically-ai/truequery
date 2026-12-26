"""Result checks run by the hook (`hook_result_checks`, on by default;
`hook_result_checks: false` in DATA.md or the user config turns it off).

With the setting on, the hook runs the same result checks `truequery
verify --query` runs, through the same read-only gate, row cap and probe
budget, under a shorter time cap, and speaks only when there is a finding:

- PostToolUse, a shell command that runs a `.sql` file or inline SQL with
  `sqlite3` or `duckdb` against a database DATA.md declares (`connections:`,
  kind sqlite or duckdb). Anything else is left alone; Postgres never.
- Stop, a touched `.sql` file that was never checked, or changed since its
  last check, when the default connection is sqlite or duckdb: checked here
  instead of nudging. Not run (refused, an error, a cap): the nudge stays.

Loaded only when the setting is on and there is something to check (the
hook imports it inside the function that needs it), and it imports `truequery.adapters` only when a
check actually runs. Values from the data go to the agent's message only
(like `verify --query`'s stdout), never into session.json, evidence or a
receipt.
"""

from __future__ import annotations

import os
import re
import shlex
import time
from dataclasses import dataclass, field

from truequery import project as P

# One hard time cap per hook event, for every query and probe it runs.
HOOK_TIME_CAP_MS = 5_000
# Below this much time left, a check isn't started (Stop then nudges).
MIN_START_MS = 200
# A longer shell command isn't read at all (the shell parser is slow on
# huge pastes); Stop's nudge still applies to the files.
MAX_COMMAND_CHARS = 64 * 1024
# At most this many queries checked per shell command.
MAX_QUERIES_PER_EVENT = 5
# A quoted literal in a hook message is cut to this many characters.
LITERAL_WIDTH = 80
LOCAL_KINDS = ("sqlite", "duckdb")
TOOLS = ("sqlite3", "duckdb")
INLINE = "inline query"
# Mentions one of the two shells as a word (also used by the plugin shim).
MENTIONS = re.compile(r"(?<![\w.-])(sqlite3|duckdb)(?![\w-])")

# Options that take a value: their value is never the database or the SQL.
_VALUE_OPTS = {
    "sqlite3": {"-cmd", "-init", "-separator", "-newline", "-nullvalue",
                "-vfs", "-lookaside", "-pagecache", "-heap", "-maxsize",
                "-mmap", "-escape"},
    "duckdb": {"-cmd", "-init", "-separator", "-newline", "-nullvalue",
               "-c", "-f", "-s"},
}
_SEPARATORS = {";", "&&", "||", "&", "\n"}
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


@dataclass
class ShellQuery:
    """One query a shell command ran: a `.sql` file or inline text."""
    connection: str
    kind: str                       # "file" | "inline"
    path: str | None = None         # absolute path of the .sql file
    sql: str | None = None          # the inline text


@dataclass
class Outcome:
    """What one hook-run check found. `status` is clean, finding or not_run.
    `lines` are for the agent only (they may hold values from the data)."""
    status: str
    lines: list[str] = field(default_factory=list)
    open_slugs: list[str] = field(default_factory=list)
    entry: dict | None = None
    reason: str = ""


# -- reading the shell command ---------------------------------------------------
def mentions_query_tool(command) -> bool:
    return isinstance(command, str) and bool(MENTIONS.search(command))


def _split_heredoc(command: str) -> tuple[str, str | None, bool] | None:
    """(command without the heredoc body, body or None, body is literal).
    None when the heredoc isn't closed (do nothing)."""
    match = _HEREDOC.search(command)
    if not match:
        return command, None, True
    line_end = command.find("\n", match.end())
    if line_end < 0:
        return None
    strip_tabs, quoted, word = match.group(1), match.group(2), match.group(3)
    lines = command[line_end + 1:].split("\n")
    for i, line in enumerate(lines):
        if (line.lstrip("\t") if strip_tabs else line).rstrip() == word:
            body = "\n".join(lines[:i])
            rest = "\n".join(lines[i + 1:])
            head = command[:line_end]
            return head + ("\n" + rest if rest else ""), body, bool(quoted)
    return None


_PUNCT = "();<>|&\n"


def _tokens(text: str) -> list[str] | None:
    """Shell words; an unquoted newline is a token of its own (it ends a
    command, like `;`)."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None  # unbalanced quotes: do nothing


def _segments(tokens: list[str]) -> list[tuple[list[str], str]]:
    """[(words, the operator that ends it)]."""
    out, cur = [], []
    for tok in tokens:
        ends = tok in _SEPARATORS or tok == "|" or (
            tok and all(c in _PUNCT for c in tok)
            and ("\n" in tok or ";" in tok))
        if ends:
            out.append((cur, tok if tok in _SEPARATORS or tok == "|" else ";"))
            cur = []
        else:
            cur.append(tok)
    out.append((cur, ""))
    return out


def _plain(word: str) -> bool:
    """A word the shell would pass on as it is (no variable, no command
    substitution, no glob)."""
    return bool(word) and not any(c in word for c in "$`*?[{")


def _parse_tool(tool: str, words: list[str]):
    """(db, inline sql or None, sql file or None, unknown) from one
    `sqlite3`/`duckdb` command's words (after the program name). Redirects
    are handled by the caller."""
    db, inline, sql_file = None, None, None
    opts = _VALUE_OPTS[tool]
    i = 0
    positional = []
    while i < len(words):
        word = words[i]
        if word.isdigit() and i + 1 < len(words) and words[i + 1][:1] in "<>":
            i += 1  # the fd of a redirect (`2>`, `1>&2`)
            continue
        if word[:1] in "<>" or word.startswith("&>"):
            i += 2  # a redirect and its target
            continue
        if word.startswith("-") and len(word) > 1:
            name = "-" + word.lstrip("-")
            if name in opts:
                value = words[i + 1] if i + 1 < len(words) else None
                if value is None:
                    return None
                if tool == "duckdb" and name in ("-c", "-s"):
                    inline = value
                elif tool == "duckdb" and name == "-f":
                    sql_file = value
                i += 2
                continue
            i += 1
            continue
        positional.append(word)
        i += 1
    if not positional:
        return None
    db = positional[0]
    if len(positional) > 1:
        if inline is not None:
            return None
        inline = " ".join(positional[1:])
    return db, inline, sql_file


def _read_target(text: str) -> str | None:
    """`f.sql` from `.read f.sql` (one dot-command, nothing else)."""
    parts = text.strip().split()
    if len(parts) == 2 and parts[0] == ".read" and P.is_sql_path(parts[1]):
        return parts[1].strip("'\"")
    return None


def queries_from_shell(command, workdir, root: str, connections: dict
                       ) -> list[ShellQuery]:
    """The queries a shell command ran with `sqlite3`/`duckdb` against a
    declared sqlite/duckdb connection. Anything unclear: none."""
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    if not isinstance(command, str) or len(command) > MAX_COMMAND_CHARS:
        return []
    if not mentions_query_tool(command):
        return []
    local = _local_paths(root, connections)
    if not local:
        return []
    split = _split_heredoc(command)
    if split is None:
        return []
    head, body, literal = split
    tokens = _tokens(head)
    if tokens is None:
        return []
    cwd = workdir if isinstance(workdir, str) and workdir else root
    if not os.path.isabs(cwd):
        cwd = os.path.join(root, cwd)
    out: list[ShellQuery] = []
    previous: tuple[list[str], str] | None = None
    segments = _segments(tokens)
    # The heredoc body belongs to the first command that has a `<<`.
    owner = next((i for i, (words, _) in enumerate(segments)
                  if "<<" in words or "<<-" in words), None)
    for index, (words, op) in enumerate(segments):
        if not words:
            previous = (words, op)
            continue
        if words[0] == "cd" and len(words) == 2 and _plain(words[1]):
            target = words[1]
            cwd = target if os.path.isabs(target) else os.path.join(cwd, target)
            previous = (words, op)
            continue
        tool = os.path.basename(words[0].replace("\\", "/")).lower()
        if tool.endswith(".exe"):
            tool = tool[:-4]
        if tool not in TOOLS:
            previous = (words, op)
            continue
        parsed = _parse_tool(tool, words[1:])
        previous_words, previous_op = previous or ([], "")
        previous = (words, op)
        if parsed is None:
            continue
        db, inline, sql_file = parsed
        if not _plain(db):
            continue
        db_real = os.path.realpath(db if os.path.isabs(db)
                                   else os.path.join(cwd, db))
        conn = local.get(db_real)
        if conn is None:
            continue
        name, kind = conn
        if inline is not None:
            target = _read_target(inline)
            if target is not None:
                sql_file = target
                inline = None
        if sql_file is None and inline is None:
            if "<" in words:
                at = words.index("<")
                sql_file = words[at + 1] if at + 1 < len(words) else None
            elif index == owner and body is not None:
                if not literal and any(c in body for c in "$`\\"):
                    continue  # the shell expanded it: we can't know the text
                inline = body
            elif previous_op == "|" and len(previous_words) == 2 \
                    and previous_words[0] == "cat":
                sql_file = previous_words[1]
        if sql_file is not None:
            if not (_plain(sql_file) and P.is_sql_path(sql_file)):
                continue
            path = sql_file if os.path.isabs(sql_file) else os.path.join(
                cwd, sql_file)
            out.append(ShellQuery(name, "file", path=os.path.abspath(path)))
        elif inline is not None and inline.strip():
            if inline.lstrip().startswith("."):
                continue  # a dot-command (.schema, .tables): not a query
            out.append(ShellQuery(name, "inline", sql=inline))
    return out


def _local_paths(root: str, connections: dict) -> dict[str, tuple[str, str]]:
    """{real path: (connection name, kind)} for the declared sqlite/duckdb
    connections whose path stays inside the project (`verify`'s rules)."""
    from truequery import verify as V
    real_root = os.path.realpath(root)
    out = {}
    for name, spec in sorted((connections or {}).items()):
        if not isinstance(spec, dict) or spec.get("kind") not in LOCAL_KINDS:
            continue
        real = V.resolve_path_within_base(str(spec.get("path") or ""),
                                          real_root)
        if real is not None and real not in out:
            out[real] = (name, spec["kind"])
    return out


def stop_connection(cfg: dict) -> tuple[str, str] | None:
    """(name, kind) of the connection `verify --query` would pick at Stop
    (the default connection), when it is sqlite or duckdb."""
    name = (cfg or {}).get("default_connection")
    spec = ((cfg or {}).get("connections") or {}).get(name) if name else None
    if isinstance(spec, dict) and spec.get("kind") in LOCAL_KINDS:
        return name, spec["kind"]
    return None


# -- running the checks ------------------------------------------------------------
class Deadline:
    """The hook event's one time cap, shared by every check it runs."""

    def __init__(self, cap_ms: int | None = None):
        cap = HOOK_TIME_CAP_MS if cap_ms is None else cap_ms
        self.end = time.monotonic() + cap / 1000

    def left_ms(self) -> int:
        return int((self.end - time.monotonic()) * 1000)


def _declared_clears(root: str, rel: str | None, sql: str, kind: str) -> list:
    """The static findings a declared key alone keeps quiet in `sql`
    (engine's `declared_clears`), or [] when the project declares no key:
    the static pass runs again only then."""
    from truequery import keylookup
    path = os.path.join(root, rel) if rel else "<input>"
    if not keylookup.declared_keys_for(path, root=root):
        return []
    from truequery import engine as E
    from truequery import settings as S
    return E.check_file_full(path, dialect=kind,
                             settings=S.effective(root=root).check_map(),
                             text=sql, root=root)[3]


def run_check(root: str, cfg: dict, session: dict, *, connection: str,
              sql: str, rel: str | None, deadline: Deadline) -> Outcome:
    """Run `verify --query`'s result checks on `sql` (the file `rel`, or
    inline text when `rel` is None) and record them like `verify --query`
    does, marked as run by the hook. Never raises."""
    try:
        outcome = _run_check(root, cfg, session, connection=connection,
                             sql=sql, rel=rel, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - never break the session
        outcome = Outcome("not_run", reason=type(exc).__name__)
    if rel is not None:
        try:
            _note_skip(session, rel, sql, outcome)
        except Exception:  # noqa: BLE001 - the receipt note is optional
            pass
    return outcome


# Why the hook didn't check a file, for the receipt (fixed words, never a
# value from the data). An internal error is recorded by its type name.
SKIP_WORDS = {
    "empty or Jinja": "the file is empty or a Jinja template",
    "not a local connection": "the hook checks only SQLite and DuckDB",
    "time cap": "the hook's time limit ran out",
    "refused by the read-only gate": "not a read-only query",
    "no query in it": "there is no query in it",
    "more than one statement": "more than one statement: check each on its own",
    "doesn't parse": "the query doesn't parse",
    "DuckDB isn't installed": "DuckDB isn't installed",
    "couldn't open the database": "the database couldn't be opened",
    "the query couldn't run": "the query couldn't run",
    "a cap stopped a check": ("a time or query limit, or a failed query, "
                              "stopped a check"),
    "a declared reconcile undecided": ("a comparison declared in "
                                       "reconciles_with couldn't be decided"),
    "a measured key not re-confirmed": ("a measured key it needed doesn't "
                                        "hold now, or couldn't be checked "
                                        "again"),
}


# Skip reasons after which the same text isn't run again by PostToolUse: a
# limit or an undecided declared comparison would stop it the same way and
# cost the hook's whole time cap on every run. The file stays unrecorded,
# so Stop still names it (it tries once per turn chain).
_STOPPED = ("a cap stopped a check", "a declared reconcile undecided",
            "a measured key not re-confirmed")


def _stopped_before(session: dict, rel: str, sql: str) -> bool:
    from truequery import resultcheck as RC
    skip = (session.get("result_skipped") or {}).get(rel)
    return (isinstance(skip, dict)
            and skip.get("sql_sha256") == RC.sql_sha256(sql)
            and skip.get("reason") in {SKIP_WORDS[r] for r in _STOPPED})


def _note_skip(session: dict, rel: str, sql: str, outcome: Outcome) -> None:
    """Record (or clear) why the hook didn't check this text of `rel`."""
    from truequery import resultcheck as RC
    skipped = session.setdefault("result_skipped", {})
    if outcome.status == "not_run":
        skipped[rel] = {"sql_sha256": RC.sql_sha256(sql),
                        "reason": SKIP_WORDS.get(outcome.reason,
                                                 "an internal error")}
    else:
        skipped.pop(rel, None)


def _run_check(root, cfg, session, *, connection, sql, rel, deadline):
    from datetime import datetime, timezone
    from truequery import resultcheck as RC
    if not sql.strip() or RC.has_jinja(sql):
        return Outcome("not_run", reason="empty or Jinja")
    connections = cfg.get("connections") or {}
    spec = connections.get(connection) or {}
    kind = spec.get("kind")
    if kind not in LOCAL_KINDS:
        return Outcome("not_run", reason="not a local connection")
    max_rows, timeout_ms = RC.caps_from_config(cfg)
    left = deadline.left_ms()
    if left < MIN_START_MS:
        return Outcome("not_run", reason="time cap")
    timeout_ms = min(timeout_ms, left)
    from truequery.adapters import errors as AE, sql_gate
    gate = sql_gate.check_readonly(sql, kind)
    if not gate.ok:
        why = str(gate.reason or "")
        return Outcome("not_run", reason=(
            "no query in it" if "no query to run" in why else
            "more than one statement" if "statements found" in why else
            "doesn't parse" if "couldn't be parsed" in why else
            "refused by the read-only gate"))
    if kind == "duckdb":
        from truequery import verify as V
        if not V.duckdb_status()["installed"]:
            return Outcome("not_run", reason="DuckDB isn't installed")
    from truequery import adapters, keylookup
    contracts, _ = P.load_contracts_reporting(root)
    auto = RC.auto_facts(root, sql, kind, rel, contracts)
    reconcile_plans = RC.declared_reconciles(root, sql, kind, rel, contracts)
    try:
        adapter = adapters.connect(root, connection, connections,
                                   timeout_ms=timeout_ms)
    except AE.AdapterError:
        return Outcome("not_run", reason="couldn't open the database")
    try:
        started = time.monotonic()
        try:
            result = adapter.execute_readonly(sql, max_rows=max_rows,
                                              timeout_ms=timeout_ms)
        except AE.AdapterError:
            return Outcome("not_run", reason="the query couldn't run")
        checks, extra = RC.run_checks(
            adapter, sql, result, target=rel or INLINE, connection=connection,
            # Measured keys come last: the facts file is read only for a
            # table nothing else gives a key (facts.py, read only).
            contract_keys=keylookup.result_keys(root, rel, contracts, None, sql,
                                                kind, adapter, connection,
                                                connections),
            grains=RC.plan_grains([(auto.grain["cols"], auto.grain["decl"])]
                                  if auto.grain else [], None),
            dataset=None, expect_rows=False, max_rows=max_rows,
            timeout_ms=timeout_ms, started=started, metrics=auto.metrics,
            allow_empty=False, assertion_file=RC.is_assertion_path(rel),
            contracts=contracts, reconcile=reconcile_plans,
            # A COUNT(*) over outer joins the data shows are lookups that
            # keep one row per kept row: Stop then drops the static finding
            # for this text, as verify --query does (hook.py,
            # `_count_star_settled`).
            # Files only: Stop never sees an inline query.
            count_star=rel is not None,
            # A static finding only a declared key kept quiet is decided
            # on the data here, as verify --query does.
            declared_clears=_declared_clears(root, rel, sql, kind))
        checks = RC.note_auto(checks, auto)
    finally:
        adapter.close()
    if rel is None:
        checks = _inline_all_null(checks, sql, kind, result)
        checks = _inline_empty(checks)
    # The same split as verify --query: ignores hide our own guesses; a
    # declared finding stays open unless the owner's exception covers it.
    from truequery import declared as D
    waived = D.resolve(checks, root=root, rel=rel, sql=sql, dialect=kind,
                       contracts=contracts)
    checks = waived.checks
    failing = [c for c in checks if c.status == "fail"]
    open_slugs = waived.open_slugs
    hidden = waived.hidden_slugs
    summary = getattr(extra, "summary", None) or {}
    capped = RC.stopped(summary)
    # A comparison the owner declared that couldn't be decided is never a
    # clean pass either.
    undecided = any(c.rule == RC.RECONCILE and c.status == "not_verified"
                    for c in checks)
    # Nor is a key a verdict needed that doesn't hold now, or couldn't be
    # checked: a measured one, or a declared one before it clears a finding
    # (that one only when its check can't run, which is a cap: said as one).
    unconfirmed = any(RC.not_reconfirmed(c) for c in checks)
    sha = RC.sql_sha256(sql)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    entry = None
    if not open_slugs and (capped or undecided or unconfirmed):
        # Not every check ran: not a clean pass (Stop keeps its nudge).
        status = "not_run"
    else:
        status = "finding" if open_slugs else "clean"
    if rel is not None and status != "not_run":
        entries = session.setdefault("result_checks", {})
        entry = RC.record_attempt(entries.get(rel), sha, open_slugs, now)
        entry["overridden"] = hidden
        entry.update(waived.session_fields())
        entry["by"] = "hook"
        if capped:
            entry["capped"] = True
        if any(c.rule == RC.COUNT_STAR and c.status == "pass" for c in checks):
            entry["count_star_settled"] = True
        else:
            entry.pop("count_star_settled", None)
        settled = RC.declared_settled(checks)
        if settled:
            entry["declared_settled"] = settled
        else:
            entry.pop("declared_settled", None)
        entries[rel] = entry
    queries = [{"purpose": "query", "bytes_scanned": result.bytes_scanned,
                "duration_ms": result.duration_ms}] + list(extra)
    record = {"kind": "query_check", "by": "hook",
              "target": rel or INLINE, "connection": connection,
              "dialect": kind, "sql_sha256": sha,
              "attempt": entry["attempts"] if entry else None,
              "row_count": result.row_count, "truncated": result.truncated,
              "queries": queries, "probes": summary or None,
              "checks": [{"rule": c.rule, "status": c.status,
                          "metrics": c.metrics} for c in checks],
              "overridden": hidden, **waived.evidence_fields()}
    if rel is None:
        record["inline"] = True
    from truequery import verify as V
    try:
        V.append_evidence(root, [record])
    except OSError:
        pass
    if status != "finding":
        return Outcome(status, entry=entry, reason=(
            "a cap stopped a check" if capped else
            "a declared reconcile undecided" if status == "not_run" and undecided
            else "a measured key not re-confirmed" if status == "not_run"
            else ""))
    # A finding resting on a key from the dbt manifest says so, and says
    # when the manifest is older than the project's files.
    keyed = [f"[TrueQuery] {line}" for line in keylookup.key_lines(
        root, rel, [c for c in failing if c.rule in open_slugs], stale=True)]
    lines = _finding_lines(failing, open_slugs, rel, connection, entry, waived)
    # Before the last line, which says what to do.
    lines[-1:-1] = keyed
    return Outcome("finding", lines=lines, open_slugs=open_slugs, entry=entry)


def _computed_or_sorted(sql: str, dialect: str, columns: list[str]
                        ) -> set[str] | None:
    """The output columns (lowercase) of an inline query that are computed
    (an aggregate or any expression, not a bare column of a table) or that
    it sorts by. A subquery's columns count as computed. None when the
    query can't be read for sure (then every column counts). A view is
    read as a table."""
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001 - unreadable: keep the check as it is
        return None
    if not isinstance(tree, exp.Select) or tree.args.get("with") \
            or tree.args.get("with_"):
        return None
    from_ = tree.args.get("from") or tree.args.get("from_")
    sources = ([from_.this] if from_ is not None else []) + [
        join.this for join in tree.args.get("joins") or []]
    derived: dict[str, list[str]] = {}   # subquery alias -> its output names
    for src in sources:
        if isinstance(src, exp.Lateral):
            return None
        if isinstance(src, exp.Subquery):
            inner = src.this
            if not src.alias or not isinstance(inner, exp.Select):
                return None
            names = [n.lower() for n in inner.named_selects]
            if len(names) != len(inner.expressions) or "*" in names \
                    or any(_is_star(e) for e in inner.expressions):
                return None   # an unnamed expression or a star inside
            derived[src.alias.lower()] = names
    from_derived = {n for names in derived.values() for n in names}
    items = list(tree.expressions)
    stars = [_is_star(item) for item in items]
    if not any(stars) and len(items) != len(columns):
        return None
    out, sorted_cols = set(), set()
    order = tree.args.get("order")
    for ordered in (order.expressions if order else []):
        key = ordered.this
        if isinstance(key, exp.Literal) and key.is_int:
            at = int(key.this) - 1
            if 0 <= at < len(columns):
                out.add(str(columns[at]).lower())
            continue
        for col in key.find_all(exp.Column):
            sorted_cols.add(col.name.lower())
    out |= sorted_cols
    for at, item in enumerate(items):
        inner = item.this if isinstance(item, exp.Alias) else item
        if stars[at]:
            star = inner.this if isinstance(inner, exp.Column) else inner
            if star.args.get("replace") or star.args.get("rename"):
                return None   # DuckDB `* REPLACE (…)`: computed in place
            table = (inner.table or "").lower() \
                if isinstance(inner, exp.Column) else ""
            if table in derived:
                out.update(derived[table])     # `s.*` over a subquery
            elif not table and derived:
                return None   # a bare `*` mixes a subquery's columns in
            continue
        if isinstance(inner, exp.Column):
            table = (inner.table or "").lower()
            if not (table in derived
                    or (not table and inner.name.lower() in from_derived)
                    or inner.name.lower() in sorted_cols):
                continue   # a table's column, passed through
        # Its name in the result: by position when the list has no star,
        # else its own name (an unnamed expression beside a star: unsure).
        if not any(stars):
            out.add(str(columns[at]).lower())
        elif isinstance(item, exp.Alias) or isinstance(inner, exp.Column):
            out.add(item.alias_or_name.lower())
        else:
            return None
    return out


def _is_star(node) -> bool:
    """`*` or `t.*`."""
    from sqlglot import exp
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star))


def _inline_all_null(checks, sql, dialect, result):
    """On an inline query, an all-NULL bare column the query only passes
    through is in the agent's own output: not a finding. Computed columns
    and the columns it sorts by still are."""
    from dataclasses import replace
    from truequery import resultcheck as RC
    out = []
    for c in checks:
        if c.rule == RC.ALL_NULL and c.status == "fail":
            keep = _computed_or_sorted(sql, dialect, list(result.columns))
            if keep is not None:
                nulls = list(c.metrics.get("columns") or [])
                kept = [n for n in nulls if str(n).lower() in keep]
                if not kept:
                    c = replace(c, status="pass",
                                why="no computed or sorted column all NULL",
                                fix="", metrics={**c.metrics, "columns": [],
                                                 "passed_through": nulls})
                elif kept != nulls:
                    scope = c.why.partition(" 100% NULL ")[2]
                    verb = "is" if len(kept) == 1 else "are"
                    c = replace(c, why=f"{', '.join(kept)} {verb} 100% NULL "
                                       f"{scope}",
                                metrics={**c.metrics, "columns": kept,
                                         "passed_through": [
                                             n for n in nulls
                                             if n not in kept]})
        out.append(c)
    return out


def _inline_empty(checks):
    """On an inline query (often the agent looking at the data), no rows is
    a finding only when the diagnosis names the cause and it looks like a
    mistake: one WHERE condition that looks up a value (`=`, `IN`, `LIKE`
    against a literal) and matches no row of its table. A zero from a NULL
    test, a range or a join is often the answer the agent was checking
    for, and nothing points at a fix."""
    from dataclasses import replace
    from truequery import resultcheck as RC
    out = []
    for c in checks:
        if (c.rule == RC.EMPTY and c.status == "fail"
                and not (c.metrics or {}).get("zero_lookup")):
            c = replace(c, status="not_applicable", fix="",
                        why="no rows, but no value lookup was found to remove "
                            "them (an inline query: not reported)",
                        metrics={**(c.metrics or {}), "no_named_cause": True})
        out.append(c)
    return out


_QUOTED = re.compile(r"'((?:[^'\n]|'')*)'")


def _short_literals(line: str) -> str:
    """Cut every quoted literal longer than LITERAL_WIDTH characters."""
    def cut(match):
        inner = match.group(1)
        if len(inner) <= LITERAL_WIDTH:
            return match.group(0)
        return "'" + inner[:LITERAL_WIDTH - 1] + "…'"
    return _QUOTED.sub(cut, line)


def _finding_lines(failing, open_slugs, rel, connection, entry,
                   waived=None) -> list[str]:
    from truequery import resultcheck as RC
    from truequery import declared as D
    label = rel or INLINE
    lines = []
    for c in failing:
        if (not waived.is_open(c) if waived is not None
                else c.rule not in open_slugs):
            continue
        tag = D.finding_tag(c, waived) if waived is not None else ""
        # Each part on its own: an apostrophe in the why and one in the
        # fix must not read as one long quoted literal.
        lines.append(_short_literals(f"[TrueQuery] {label} [{c.rule}] {c.why}")
                     + tag + (f" (fix: {_short_literals(c.fix)})"
                              if c.fix else ""))
        lines.extend(_short_literals(f"  {line}") for line in c.display)
    if entry is not None and entry.get("cap_reached"):
        lines.append("[TrueQuery] " + RC.CAP_MESSAGE.format(cap=RC.RETRY_CAP)
                     + ".")
    elif rel is not None:
        lines.append(
            f"[TrueQuery] checked the result of {rel} read-only on connection "
            f"{connection} (attempt {RC.shown_attempt(entry['attempts'])}/"
            f"{RC.RETRY_CAP}): fix the query and run it again, or tell the "
            "user if this result is intended.")
    else:
        lines.append(
            f"[TrueQuery] checked the result of this inline query read-only "
            f"on connection {connection}: fix the query and run it again, or "
            "tell the user if this result is intended.")
    return lines


# -- the two hook events -----------------------------------------------------------
def post_tool_use(root: str, cfg: dict, session: dict, command, workdir
                  ) -> str | None:
    """The message for a shell command that ran SQL, or None (clean, not
    run, nothing to check, or said already)."""
    from truequery import resultcheck as RC
    queries = queries_from_shell(command, workdir, root,
                                 cfg.get("connections") or {})
    if not queries:
        return None
    deadline = Deadline()
    said = session.setdefault("result_said", [])
    texts = []
    real_root = os.path.realpath(root)
    checked = skipped = 0
    for query in queries:
        if checked >= MAX_QUERIES_PER_EVENT:
            skipped += 1
            continue
        if query.kind == "file":
            real = os.path.realpath(query.path)
            if not os.path.isfile(real) or not (
                    real == real_root or real.startswith(real_root + os.sep)):
                continue
            rel = P._rel(real, real_root)
            try:
                with open(real, encoding="utf-8") as handle:
                    sql = handle.read()
            except (OSError, UnicodeDecodeError):
                continue
            entry = (session.get("result_checks") or {}).get(rel)
            if isinstance(entry, dict) and entry.get(
                    "sql_sha256") == RC.sql_sha256(sql):
                continue  # this text was checked already
            if _stopped_before(session, rel, sql):
                continue  # a cap stopped it last time: it would again
            checked += 1
            outcome = run_check(root, cfg, session, connection=query.connection,
                                sql=sql, rel=rel, deadline=deadline)
            if outcome.status == "finding":
                texts.append("\n".join(outcome.lines))
            continue
        sql = query.sql or ""
        key = f"inline\0{query.connection}\0{RC.sql_sha256(sql)}"
        if key in said:
            continue  # this text was said already this session
        checked += 1
        outcome = run_check(root, cfg, session, connection=query.connection,
                            sql=sql, rel=None, deadline=deadline)
        if outcome.status == "not_run":
            continue
        said.append(key)
        if outcome.status == "finding":
            texts.append("\n".join(outcome.lines))
    if checked:
        # A contract or metric that doesn't load drops its checks: said
        # once per session, where they would have run.
        from truequery.hook import declared_notes
        try:
            texts += declared_notes(root, session, changed=False)
        except Exception:  # noqa: BLE001 - the note is optional
            pass
    if texts and skipped:
        texts.append(
            f"[TrueQuery] {skipped} more {'query' if skipped == 1 else 'queries'}"
            f" in this command weren't checked (the hook checks at most "
            f"{MAX_QUERIES_PER_EVENT} per command): run the ones your answer "
            "uses on their own to have them checked.")
    return "\n".join(texts) if texts else None


TRY_PREFIX = "hooktry\0"


def stop_checks(root: str, cfg: dict, session: dict, continued: bool
                ) -> dict[str, list[str]] | None:
    """Check the touched `.sql` files that `result_stop_text` would nudge
    about (never run, or changed since their last check), on the default
    connection when it is sqlite or duckdb. Returns {rel: finding lines}
    for the files with an open finding (at the retry cap, the lines end
    with the cap message); a clean file is recorded, so no nudge comes.
    A file's text is tried once per turn chain. None when the default
    connection isn't sqlite or duckdb (the hook can't re-check at Stop)."""
    from truequery import resultcheck as RC
    conn = stop_connection(cfg)
    said = session.setdefault("result_said", [])
    if not continued:
        said[:] = [k for k in said if not k.startswith(TRY_PREFIX)]
    if conn is None:
        return None
    entries = session.get("result_checks") or {}
    deadline = Deadline()
    out: dict[str, list[str]] = {}
    for rel in session.get("touched", []):
        full = os.path.join(root, rel)
        if not P.is_sql_path(rel) or not os.path.isfile(full):
            continue
        try:
            with open(full, encoding="utf-8") as handle:
                sql = handle.read()
        except (OSError, UnicodeDecodeError):
            continue
        sha = RC.sql_sha256(sql)
        entry = entries.get(rel)
        if isinstance(entry, dict) and entry.get("sql_sha256") == sha:
            continue  # checked, and unchanged since
        key = f"{TRY_PREFIX}{rel}\0{sha}"
        if key in said:
            continue
        said.append(key)
        outcome = run_check(root, cfg, session, connection=conn[0], sql=sql,
                            rel=rel, deadline=deadline)
        if outcome.status == "finding":
            # Stop says its own last line (block, or at the cap the cap
            # message, kept here).
            out[rel] = [line for line in outcome.lines
                        if not line.startswith("[TrueQuery] checked the result")]
    return out
