"""truequery: deterministic SQL checks for the agent edit loop. Offline, no LLM."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys

from truequery import declared as D
from truequery import engine as E
from truequery import hook
from truequery import project as P
from truequery import report as RP
from truequery import safewrite
from truequery import schema
from truequery import settings as S
from truequery import shellarg as SA
from truequery import std_registry
from truequery import projectread as PR
from truequery.analyzers import sql as analyzer
from truequery.engine import ENGINE_VERSION, active_overrides, run

EXIT_CLEAN = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2
EXIT_UNVERIFIED = 3

EXIT_HELP = ("Exit codes: 0 = everything checked, no findings at or above "
             "--fail-on (default error); 1 = findings at or above it; "
             "2 = usage or config error; 3 = no such findings, but some "
             "files could not be checked (parse failures, undecodable "
             "text, or files over the size limit, "
             "listed on stderr). --allow-unverified turns 3 into 0.")

VERIFY_EXIT_HELP = (
    "Exit codes: 0 = every dataset with local data was read and matches its "
    "contract; 1 = the data breaks a contract; 2 = usage or config error "
    "(a bad --now, a dataset with no contract, an unreadable DATA.md); "
    "3 = no failures, but some data couldn't be verified (files missing or "
    "unreadable, no rows, checked only in part, an invalid contract). "
    "--allow-unverified turns 3 into 0. When the data reader isn't "
    "installed, datasets that need it are listed as not checked and the "
    "exit code ignores them, unless --require data, which makes that 3 even "
    "with --allow-unverified. With --query: 0 = no finding at or above "
    "--fail-on (default warning); 1 = findings; 2 = usage, the read-only "
    "gate refused the query, or Jinja; 3 = the query couldn't run (time "
    "cap, an error).")

FAIL_LEVELS = ("error", "warning", "advisory")
SCAFFOLD_OUT = "pipeline"  # truequery scaffold --out default


def _dump(args, text: str, json_doc: str, sarif_doc: str) -> None:
    if args.sarif:
        print(sarif_doc)
    elif args.json:
        print(json_doc)
    elif text:
        print(text)


def _cli_layer(args) -> dict | None:
    """CLI rule flags (the highest-precedence settings layer)."""
    rules: dict[str, dict] = {}
    for item in getattr(args, "rule_tier", None) or []:
        slug, sep, tier = item.partition(":")
        if not sep or tier not in ("immediate", "stop"):
            return None
        rules.setdefault(slug, {})["tier"] = tier
    for slug in getattr(args, "enable_rule", None) or []:
        rules.setdefault(slug, {})["enabled"] = True
    for slug in getattr(args, "disable_rule", None) or []:
        rules.setdefault(slug, {})["enabled"] = False
    return {"rules": rules} if rules else None


def _add_rule_flags(parser) -> None:
    parser.add_argument("--rule-tier", action="append",
                        metavar="SLUG:TIER",
                        help="override a rule's tier for this run "
                             "(highest precedence)")
    parser.add_argument("--enable-rule", action="append", metavar="SLUG",
                        help="enable a rule for this run")
    parser.add_argument("--disable-rule", action="append", metavar="SLUG",
                        help="disable a rule for this run")


def _effective_for(args, root):
    """(Effective, settings map) for CLI verbs; None layer on bad flags."""
    layer = _cli_layer(args)
    if layer is None and (getattr(args, "rule_tier", None)
                          or getattr(args, "enable_rule", None)
                          or getattr(args, "disable_rule", None)):
        raise ValueError("bad --rule-* flags (want SLUG[:TIER])")
    eff = S.effective(root=root, cli=layer)
    return eff, eff.check_map()


def _fail_level(args) -> int:
    return RP.SEVERITY_RANK[args.fail_on]


def _exit_for(results, args) -> int:
    threshold = _fail_level(args)
    for finding in RP.all_findings(results):
        if RP.SEVERITY_RANK.get(finding.severity, 0) >= threshold:
            return EXIT_FINDINGS
    if not args.allow_unverified and any(not r.verified for r in results):
        return EXIT_UNVERIFIED  # a CI gate must not pass on unchecked SQL
    return EXIT_CLEAN


def _stderr_diagnostics(results, verbose: bool = False) -> None:
    for diagnostic in RP.all_diagnostics(results):
        print(SA.shown(f"{diagnostic.file}: {diagnostic.message}"),
              file=sys.stderr)
        if verbose and diagnostic.detail:
            print(f"  detail: {diagnostic.detail}", file=sys.stderr)


def _unverified_reason(results) -> str:
    """Why files went unchecked: parse failures, procedural code, the
    size limit."""
    diags = [d for r in results if not r.verified for d in r.diagnostics]
    reasons = []
    if any(E.parse_failed(d) for d in diags):
        reasons.append("could not parse")
    if any(E.is_procedural(d) for d in diags):
        reasons.append("procedural code")
    if any(d.message == E.TOO_LARGE for d in diags):
        reasons.append("over the size limit")
    if any(d.message == E.NOT_A_FILE for d in diags):
        reasons.append("not a regular file")
    return " / ".join(reasons) or "could not parse"


def _summary_line(results, findings) -> str:
    """Summarize checked files and findings without claiming semantic correctness."""
    macros = sum(1 for r in results if r.kind == "macro")
    embedded = sum(1 for r in results if E.is_embedded(r))
    results = [r for r in results if r.kind not in ("macro", "embedded")]
    verified = sum(1 for r in results if r.verified)
    unverified = len(results) - verified
    checked = RP._plural(verified, "file")
    hidden = sum(len(r.suppressed) for r in results)
    ignored = f" ({hidden} hidden by ignores)" if hidden else ""
    reason = _unverified_reason(results)
    skipped = (f" · {RP._plural(macros, 'dbt macro file')} not checked "
               "(macro definitions)") if macros else ""
    embedded_note = (f" · SQL inside {RP._plural(embedded, 'Python file')} "
                     "not checked") if embedded else ""
    if not findings:
        if unverified:
            return (f"no findings in {checked} checked{ignored} · "
                    f"{unverified} not checked ({reason})"
                    f"{skipped}{embedded_note}")
        if skipped or embedded_note:
            return (f"no findings in {checked} checked offline{ignored}"
                    f"{skipped}{embedded_note}")
        return f"no findings in {checked} checked offline{ignored}"
    counts = [RP._plural(sum(1 for f in findings if f.severity == sev), sev)
              for sev in ("error", "warning")]
    advisories = sum(1 for f in findings if f.severity == "advisory")
    if advisories:
        counts.append(RP._plural(advisories, "advisory"))
    line = f"{', '.join(counts)} in {checked} checked offline{ignored}"
    if unverified:
        line += f" ({unverified} not checked: {reason})"
    return line + skipped + embedded_note


def _dialect_arg(value: str) -> str | None:
    try:
        return P.normalize_dialect(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _add_output(parser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true",
                       help="machine-readable report")
    group.add_argument("--sarif", action="store_true",
                       help="SARIF 2.1.0 report")
    parser.add_argument("--dialect", default=None, type=_dialect_arg,
                        help="sqlglot dialect; else DATA.md tq-config; else, in a "
                             "Python file, the driver it imports; else the "
                             "kind of the database DATA.md declares; else "
                             "auto (`auto` can't override those)")
    parser.add_argument("--mode", default=None,
                        choices=["explore", "build", "change", "assure"],
                        help="override DATA.md mode globs")
    parser.add_argument("--fail-on", default="error", choices=FAIL_LEVELS,
                        help="lowest severity that fails (default error)")
    parser.add_argument("--verbose", action="store_true",
                        help="print full parse-error detail on stderr")
    parser.add_argument("--allow-unverified", action="store_true",
                        help="exit 0 even when some files could not be "
                             "checked")


def cmd_detect(args: argparse.Namespace) -> int:
    root = os.path.abspath(".")
    try:
        _, settings_map = _effective_for(args, root)
        results = run(args.paths, root, dialect=args.dialect,
                      mode=args.mode, settings=settings_map)
    except (P.ContextError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    modes = [r.mode for r in results]
    findings = RP.all_findings(results)
    if not results:
        note = "truequery detect: no SQL files found"
        if args.sarif:
            print(RP.render_sarif(results, ENGINE_VERSION))
        elif args.json:
            print(RP.render_json(results, ENGINE_VERSION, modes))
        else:
            print(note)
        return EXIT_CLEAN
    _dump(args,
          RP.render_text(results, ENGINE_VERSION)
          or _summary_line(results, findings),
          RP.render_json(results, ENGINE_VERSION, modes),
          RP.render_sarif(results, ENGINE_VERSION))
    _stderr_diagnostics(results, verbose=args.verbose)
    if not (args.json or args.sarif) and findings:
        print(_summary_line(results, findings))
    clear = RP.declared_clear_line(RP.declared_clear_items(results))
    if clear and not (args.json or args.sarif):
        print(clear)
    return _exit_for(results, args)


def _review_tables(results, dialect) -> list[str]:
    # Only files the checker read: a skipped file (over the size limit,
    # unparseable) is never opened again for the receipt.
    tables = P.tables_in_files([r.path for r in results
                                if r.kind == "sql" and r.verified], dialect)
    seen = {t.lower() for t in tables}
    for result in results:  # the SQL checked inside Python files
        for frag in result.fragments:
            if not frag.checked:
                continue
            # Parsed as the checks parsed it: the file's driver import
            # can differ from the project's dialect.
            for table in P.referenced_tables(frag.sql, frag.dialect):
                if table.lower() not in seen:
                    seen.add(table.lower())
                    tables.append(table)
    return tables


def cmd_review(args: argparse.Namespace) -> int:
    from truequery.verify import local_data_contracts  # not loaded by hooks
    root = os.path.abspath(".")
    paths = args.paths or [root]
    require_data = getattr(args, "require", None) == "data"
    read_data = bool(getattr(args, "data", False)) or require_data
    DV = None
    if read_data:  # the data module loads only when the data is read
        from truequery import dataverify as DV
    try:
        now = DV.parse_now(args.now) if DV else None
    except ValueError as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    try:
        eff, settings_map = _effective_for(args, root)
        results = run(paths, root, dialect=args.dialect, mode=args.mode,
                      settings=settings_map)
    except (P.ContextError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    modes = [r.mode for r in results]
    contracts, invalid_contracts = P.load_contracts_reporting(root)
    try:
        data_doc = DV.run(root, now=now) if DV else None
    except Exception as exc:  # noqa: BLE001 - a refused role or setting, no driver
        if not _database_stop(exc):
            raise
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _, invalid_metrics = P.load_metrics_reporting(
        root, contracts=contracts)
    config = P.load_config(root)  # run() already refused a broken one
    tables = _review_tables(results, args.dialect or P.dialect_for(config))
    receipt = RP.build_receipt(results, modes, contracts, tables,
                               tier_overrides=active_overrides(config),
                               rule_settings=eff.settings_line(),
                               invalid_contracts=invalid_contracts,
                               invalid_metrics=invalid_metrics,
                               contracts_changed=hook.session_contracts_changed(
                                   root),
                               data=data_doc,
                               local_data=local_data_contracts(contracts),
                               result_checks=hook.result_check_summary(
                                   root, [r.rel for r in results
                                          if r.kind == "sql"],
                                   P.load_config(root)),
                               declared_changed=hook.declared_changes(root),
                               user_config_changed=(
                                   hook.session_user_config_change(root)),
                               session_record=(
                                   hook.session_record_missing(root)))
    if args.sarif:
        print(RP.render_sarif(results, ENGINE_VERSION))
    elif args.json:
        print(RP.render_json(results, ENGINE_VERSION, modes,
                             receipt=receipt))
    else:
        text = RP.render_text(results, ENGINE_VERSION)
        if text:
            print(text)
            print()
        else:
            line = _summary_line(results, RP.all_findings(results))
            if data_doc is not None:
                # The summary line is about the code; the data's verdict is in
                # the receipt, and may be partial. Never let one read as both.
                line += " (the data is in the receipt)"
            print(line)
            print()
        print(RP.render_receipt(receipt))
    _stderr_diagnostics(results, verbose=args.verbose)
    code = _exit_for(results, args)
    if data_doc is not None and code != EXIT_FINDINGS:
        # Code findings rank first; then the data: a failure is a finding,
        # data that couldn't be read is unverified.
        data_code = DV.exit_code(data_doc, args.allow_unverified,
                                 require_data, include_invalid=False)
        if data_code == EXIT_FINDINGS or (data_code == EXIT_UNVERIFIED
                                          and code == EXIT_CLEAN):
            code = data_code
    return code


# Connection kinds `verify --query` and `context` read.
QUERY_KINDS = ("sqlite", "duckdb", "postgres", "mysql")


def _database_stop(exc: BaseException) -> bool:
    """A refused role, a missing driver or a connection that can't be
    opened: the adapters' errors are already free of values."""
    mod = sys.modules.get("truequery.adapters.errors")
    return mod is not None and isinstance(exc, mod.AdapterError)


def _open_connection(root: str, name: str):
    """(adapter, None) or (None, exit code) after printing why."""
    from truequery import adapters  # not loaded by hooks
    try:
        config = P.load_config(root) or {}
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return None, EXIT_ERROR
    try:
        adapter = adapters.connect(root, name, config.get("connections") or {})
    except Exception as exc:  # noqa: BLE001 - adapter errors are scrubbed
        if not _database_stop(exc):
            raise
        print(f"truequery: connection {name}: {exc}" if not str(exc).startswith(
            "connection ") else f"truequery: {exc}", file=sys.stderr)
        return None, EXIT_ERROR
    if getattr(adapter, "allow_write_role", False):
        words = getattr(adapter, "role_words", "can write")
        print(f"truequery: connection {name}: connected as a role that "
              f"{words}; reads only, in a read-only transaction "
              "(allowed by `allow_write_role` in your own config)",
              file=sys.stderr)
    for notice in getattr(adapter, "notices", ()):
        print(f"truequery: {notice}", file=sys.stderr)
    return adapter, None


def cmd_verify_schema(args: argparse.Namespace) -> int:
    from truequery import fromdb  # not loaded by hooks
    root = os.path.abspath(".")
    try:
        contracts, _invalid = P.load_contracts_reporting(root)
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    wanted = {d.lower() for d in args.datasets} if args.datasets else None
    chosen = []
    for key, c in sorted(contracts.items()):
        loc = c.get("location") if isinstance(c.get("location"), dict) else {}
        if not loc.get("connection") or (c.get("kind") or "table") == "files":
            continue
        if args.connection and loc["connection"] != args.connection:
            continue
        if wanted is not None and not ({key, str(c.get("dataset")).lower()} & wanted):
            continue
        chosen.append(c)
    tables_by_conn: dict = {}
    write_role: list[str] = []
    more_than_read: list[str] = []
    for name in sorted({c["location"]["connection"] for c in chosen}):
        adapter, code = _open_connection(root, name)
        if adapter is None:
            return code
        try:
            tables_by_conn[name] = adapter.introspect_schema()
        except Exception as exc:  # noqa: BLE001
            if not _database_stop(exc):
                raise
            print(f"truequery: connection {name}: {exc}", file=sys.stderr)
            return EXIT_ERROR
        finally:
            adapter.close()
        if getattr(adapter, "allow_write_role", False):
            write_role.append(name)
            if getattr(adapter, "role_words", "") == "can do more than read":
                more_than_read.append(name)
    report = fromdb.schema_report(chosen, tables_by_conn)
    differs = any(r["differences"] for r in report)
    if args.json:
        print(json.dumps({"tables": report, "write_role": write_role,
                          "exit_code": EXIT_FINDINGS if differs else EXIT_CLEAN},
                         indent=2, sort_keys=True))
    else:
        print(fromdb.render_schema(report, write_role, more_than_read))
    return EXIT_FINDINGS if differs else EXIT_CLEAN


def cmd_verify(args: argparse.Namespace) -> int:
    if args.reconcile is not None:
        return cmd_verify_reconcile(args)
    if args.query is not None or args.sql is not None:
        return cmd_verify_query(args)
    from truequery import dataverify as DV  # not loaded by hooks
    if args.schema:
        return cmd_verify_schema(args)
    if args.connection:
        print("truequery: verify: --connection goes with --schema",
              file=sys.stderr)
        return EXIT_ERROR
    root = os.path.abspath(".")
    require_data = args.require == "data"
    try:
        now = DV.parse_now(args.now)
        doc = DV.run(root, datasets=args.datasets or None, now=now)
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - a refused role, no driver
        if not _database_stop(exc):
            raise
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if doc["unknown"]:
        contracts, _ = P.load_contracts_reporting(root)
        known = sorted(str(c.get("dataset") or c.get("table"))
                       for c in contracts.values())
        print(f"truequery: no valid contract for {', '.join(doc['unknown'])}"
              f" (contracts here: {', '.join(known) or 'none'})",
              file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        out = DV.public_doc(doc)
        out["warnings"] = DV.warning_lines(doc)
        out["exit_code"] = DV.exit_code(doc, args.allow_unverified,
                                        require_data)
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(DV.render_text(doc))
        if args.verbose:
            for name, detail in sorted(doc["not_checked_detail"].items()):
                print(f"{name}: {detail}", file=sys.stderr)
    return DV.exit_code(doc, args.allow_unverified, require_data)


def _query_text(args, root):
    """(sql, target, rel_path or None), or raises ValueError."""
    if args.sql is not None:
        if args.query is not None:
            raise ValueError("give --query or --sql, not both")
        return args.sql, None, None
    if args.query == "-":
        return sys.stdin.read(), None, None
    path = args.query if os.path.isabs(args.query) else os.path.join(
        root, args.query)
    try:
        with PR.open_text(path) as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"can't read {args.query}") from None
    rel = P._rel(os.path.abspath(path), root)
    return text, rel, rel


def _static_findings(root, rel, sql, dialect, settings_map, cfg,
                     clears: list | None = None):
    """The same static checks as `detect`: from the file (ignores apply),
    or from the text for --sql and stdin. `clears` gets the findings a
    declared key alone kept quiet (verify checks the group-by ones on the
    data and names the COUNT(*) ones as not checked)."""
    if rel is not None:
        results = run([os.path.join(root, rel)], root, dialect=dialect,
                      settings=settings_map, config=cfg)
        if clears is not None:
            clears += [c for r in results for c in r.declared_clears]
        return [f for r in results for f in r.findings]
    findings, _, _, found = E.check_file_full(
        "<input>", dialect=dialect, settings=settings_map, text=sql, root=root)
    if clears is not None:
        clears += found
    return findings


def _query_connection(args, cfg) -> tuple[str, str]:
    """(name, dialect) of the connection `--query`/`--reconcile` reads, or
    raises ValueError with the reason."""
    connections = cfg.get("connections") or {}
    name = args.connection or cfg.get("default_connection")
    if not name:
        raise ValueError("no connection: name one with --connection, or "
                         "declare `connections:` and `default_connection:` in "
                         "the DATA.md tq-config (for example `shop_local: "
                         "{kind: duckdb, path: data/shop.duckdb}`)")
    spec = connections.get(name)
    if spec is None:
        raise ValueError(f"no connection named {name} in DATA.md (declared: "
                         f"{', '.join(sorted(connections)) or 'none'})")
    if spec.get("kind") not in QUERY_KINDS:
        raise ValueError(f"{spec.get('kind')} connections are not read yet "
                         "(sqlite, duckdb, postgres and mysql are)")
    return name, spec["kind"]


def _connect_for_query(root, name, connections, timeout_ms):
    """(adapter, warnings, None) or (None, [], exit code). On Postgres and
    MySQL, connecting runs the role check first: a role that can write is
    refused (exit 2) unless the person's own config allows it for this
    project and connection (never DATA.md)."""
    from truequery import adapters
    from truequery.adapters import errors as AE
    try:
        adapter = adapters.connect(root, name, connections,
                                   timeout_ms=timeout_ms)
    except AE.AdapterError as exc:
        if type(exc).__name__ in ("RoleRefused", "DriverMissing",
                                  "ServerUnsupported", "ConfigRefused"):
            print(f"truequery: {exc}", file=sys.stderr)
            return None, [], EXIT_ERROR
        print(f"truequery: can't open {name}: {exc}", file=sys.stderr)
        return None, [], EXIT_UNVERIFIED
    warnings = []
    if getattr(adapter, "allow_write_role", False):
        words = getattr(adapter, "role_words", "can write")
        warnings.append(f"connection {name} uses a role that {words} "
                        "(allowed by `allow_write_role` in your own "
                        "config); TrueQuery read only, in a read-only "
                        "transaction")
        print(f"truequery: {warnings[-1]}", file=sys.stderr)
    for notice in getattr(adapter, "notices", ()):
        warnings.append(notice)
        print(f"truequery: {notice}", file=sys.stderr)
    return adapter, warnings, None


def cmd_verify_reconcile(args: argparse.Namespace) -> int:
    """`truequery verify --reconcile <left> <right>`: compare two queries or
    tables inside the database. Exit 0 / 1 a declared expectation failed /
    2 usage or refused / 3 couldn't run or not decided."""
    import time
    from truequery import reconcile as RN, resultcheck as RC
    from truequery.adapters import sql_gate
    root = os.path.abspath(".")
    for flag in ("query", "sql", "grain", "dataset", "target", "allow_result",
                 "metric"):
        if getattr(args, flag, None):
            print(f"truequery: --{flag.replace('_', '-')} doesn't go with "
                  "--reconcile", file=sys.stderr)
            return EXIT_ERROR
    if args.expect_rows or args.allow_empty or args.rows or args.schema:
        print("truequery: --expect-rows, --allow-empty, --rows and --schema "
              "don't go with --reconcile", file=sys.stderr)
        return EXIT_ERROR
    try:
        cfg = P.load_config(root) or {}
        max_rows, timeout_ms = RC.caps_from_config(cfg)
        name, dialect = _query_connection(args, cfg)
        keys = RN.parse_columns(args.keys, "keys")
        measures = RN.parse_columns(args.measures, "measures")
        left, right = (RN.read_side(s, root, dialect) for s in args.reconcile)
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    for side in (left, right):
        gate = sql_gate.check_readonly(side.sql, dialect)
        if not gate.ok:
            print(f"truequery: not run: {side.label}: {gate.reason}",
                  file=sys.stderr)
            return EXIT_ERROR
    contracts, _ = P.load_contracts_reporting(root)
    pii_keys = bool(keys) and RC.hidden_keys((left, right), dialect, keys,
                                             contracts)
    adapter, warnings, code = _connect_for_query(
        root, name, cfg.get("connections") or {}, timeout_ms)
    if adapter is None:
        return code
    txn = getattr(adapter, "transaction", None)
    try:
        with (txn() if txn else contextlib.nullcontext()):
            runner = RC.Runner(adapter, dialect, max_rows, timeout_ms,
                               time.monotonic())
            try:
                rec = RN.run(runner, left, right, keys=keys, measures=measures,
                             expect=args.expect, pii_keys=pii_keys)
            except ValueError as exc:
                print(f"truequery: {exc}", file=sys.stderr)
                return EXIT_ERROR
            except RuntimeError as exc:
                print(f"truequery: not reconciled: {exc}", file=sys.stderr)
                return EXIT_UNVERIFIED
    finally:
        adapter.close()
    record = RN.evidence_record(rec, name, dialect, runner.queries)
    record["probes"] = runner.summary()
    record["warnings"] = warnings
    from truequery import verify as V
    try:
        ev_path = V.append_evidence(root, [record])
        evidence = (f"{P._rel(ev_path, root)} (+1 record)" if ev_path else None)
    except OSError as exc:
        evidence = f"not written: {_evidence_problem(exc)}"
    code = {"fail": EXIT_FINDINGS, "not_verified": EXIT_UNVERIFIED}.get(
        rec.status, EXIT_CLEAN)
    if args.json:
        out = RN.to_dict(rec)
        out.update({"connection": name, "dialect": dialect, "exit_code": code,
                    "warnings": warnings, "queries": runner.queries})
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
        return code
    if rec.status == "fail":
        print(SA.shown(f"{rec.target} [{rec.rule}] {rec.why}"))
    extra = RN.example_lines(rec)
    for line in extra:   # keys from the data: one line each
        print(SA.shown(line))
    if rec.status == "fail" or extra:
        print()
    print(RP.render_reconcile_receipt(rec, name, dialect, evidence=evidence,
                                      warnings=warnings))
    return code


def cmd_verify_query(args: argparse.Namespace) -> int:
    """`truequery verify --query`: static checks, the read-only gate, one
    capped read-only run, then the result checks. Exit 0 / 1 findings /
    2 usage, refused or Jinja / 3 the query couldn't run."""
    import time
    from datetime import datetime, timezone
    from truequery import resultcheck as RC
    root = os.path.abspath(".")
    if args.rows and not args.json:
        print("truequery: --rows goes with --json (the text output already "
              "shows the result table)", file=sys.stderr)
        return EXIT_ERROR
    if args.expect_rows and args.allow_empty:
        print("truequery: choose --expect-rows or --allow-empty, not both",
              file=sys.stderr)
        return EXIT_ERROR
    bad = [a for a in (args.allow_result or []) if a not in RC.OVERRIDABLE]
    if bad:
        print(f"truequery: --allow-result takes a result rule "
              f"({', '.join(RC.OVERRIDABLE)})", file=sys.stderr)
        return EXIT_ERROR
    try:
        cfg = P.load_config(root) or {}
        max_rows, timeout_ms = RC.caps_from_config(cfg)
        sql, target, rel = _query_text(args, root)
    except ValueError as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if target is None:
        target = args.target or args.dataset or "ad-hoc"
    if rel is not None and (args.target or args.allow_result):
        print("truequery: --target and --allow-result are for --sql; for a "
              "file, use `truequery ignore add result/<slug> <path:line>`",
              file=sys.stderr)
        return EXIT_ERROR
    if not sql.strip():
        print("truequery: the query is empty", file=sys.stderr)
        return EXIT_ERROR
    # 1. Jinja first: never run stripped template placeholders.
    if RC.has_jinja(sql):
        print(f"truequery: {RC.JINJA_MESSAGE}", file=sys.stderr)
        return EXIT_ERROR
    connections = cfg.get("connections") or {}
    try:
        name, dialect = _query_connection(args, cfg)
    except ValueError as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    # 2. The offline static checks, the same as `detect`.
    try:
        _, settings_map = _effective_for(args, root)
        clears: list = []
        static = _static_findings(root, rel, sql, dialect, settings_map, cfg,
                                  clears)
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    # 3. The read-only gate.
    from truequery.adapters import errors as AE, sql_gate
    gate = sql_gate.check_readonly(sql, dialect)
    if not gate.ok:
        print(f"truequery: not run: {gate.reason}", file=sys.stderr)
        return EXIT_ERROR
    contracts, _ = P.load_contracts_reporting(root)
    # A flag adds a check; it never replaces or quiets a declared one.
    flag_grain = [g.strip() for g in (args.grain or "").split(",")
                  if g.strip()]
    declared_grains = []   # (columns, id): a contract's key is a declaration
    contract = (RC.dataset_contract(contracts, args.dataset)
                if args.dataset else None)
    if args.dataset and (contract is None or P.is_draft_contract(contract)):
        if not flag_grain:  # with --grain, --dataset only names the target
            print(f"truequery: no confirmed contract for dataset "
                  f"{args.dataset}", file=sys.stderr)
            return EXIT_ERROR
    elif args.dataset:
        keys = RC.contract_keys({args.dataset: contract}).get(
            args.dataset.lower())
        if keys:
            declared_grains.append((list(keys[0]), D.key_id(
                RC.contract_name(contract, args.dataset))))
    metric = None
    if args.metric:
        metrics = P.load_metrics(root)
        spec_m = metrics.get(args.metric.lower())
        if spec_m is None:
            print(f"truequery: no metric named {args.metric} in metrics/ "
                  f"(metrics here: {', '.join(sorted(metrics)) or 'none'})",
                  file=sys.stderr)
            return EXIT_ERROR
        metric = (str(spec_m.get("metric") or args.metric), spec_m,
                  RC.dataset_contract(contracts, str(spec_m.get("dataset") or "")))
    # What contracts/ and metrics/ declare for this file and query, always.
    auto = RC.auto_facts(root, sql, dialect, rel, contracts)
    if auto.grain:
        declared_grains.insert(0, (auto.grain["cols"], auto.grain["decl"]))
    grains = RC.plan_grains(declared_grains, flag_grain)
    metrics_run = RC.plan_metrics(metric, auto.metrics)
    # The comparisons declared in reconciles_with (no flag turns them off).
    reconcile_plans = RC.declared_reconciles(root, sql, dialect, rel, contracts)
    # The dbt manifest (--dbt-manifest, else the project's own): a problem
    # with it, and its notes (such as its being out of date).
    from truequery import keylookup
    lines, error = keylookup.manifest_lines(root, rel, sql, dialect, contracts,
                                            args.dbt_manifest)
    if error:
        print(f"truequery: {error}", file=sys.stderr)
        return EXIT_ERROR
    for line in lines:
        print(f"truequery: {line}", file=sys.stderr)
    # 4. One capped read-only run.
    # On Postgres and MySQL, connecting runs the role check first: a role
    # that can write is refused (exit 2) unless the person's own config
    # allows it for this project and connection (never DATA.md).
    adapter, warnings, code = _connect_for_query(root, name, connections,
                                                 timeout_ms)
    if adapter is None:
        return code
    # Postgres and MySQL: the query and the checks' own queries share one
    # read-only snapshot, and the same caps.
    txn = getattr(adapter, "transaction", None)
    try:
        with (txn() if txn else contextlib.nullcontext()):
            started = time.monotonic()
            try:
                result = adapter.execute_readonly(sql, max_rows=max_rows,
                                                  timeout_ms=timeout_ms)
            except AE.QueryRefused as exc:
                print(f"truequery: not run: {exc}", file=sys.stderr)
                return EXIT_ERROR
            except AE.AdapterError as exc:
                print(f"truequery: the query couldn't run: {exc}",
                      file=sys.stderr)
                if getattr(exc, "unknown", None):
                    from truequery import factstool
                    close = factstool.hint(root, name, connections, exc.unknown, sql)
                    if close:
                        print(f"truequery: {close}", file=sys.stderr)
                return EXIT_UNVERIFIED
            # 5. The result checks.
            checks, extra = RC.run_checks(
                adapter, sql, result, target=target, connection=name,
                contract_keys=keylookup.result_keys(
                    root, rel, contracts, args.dbt_manifest, sql, dialect,
                    adapter, name, connections), grains=grains,
                dataset=args.dataset, expect_rows=args.expect_rows,
                max_rows=max_rows, timeout_ms=timeout_ms, started=started,
                metrics=metrics_run, allow_empty=args.allow_empty,
                assertion_file=RC.is_assertion_path(rel), contracts=contracts,
                reconcile=reconcile_plans,
                declared_clears=clears)
            checks = RC.note_auto(checks, auto,
                                  flag_metric=metric[0] if metric else None)
    finally:
        adapter.close()
    # Which tables took their key from the dbt manifest (its notes were
    # printed before the run).
    for line in keylookup.key_lines(root, rel, checks, args.dbt_manifest):
        print(f"truequery: {line}", file=sys.stderr)
    # Ignores hide our own guesses; a declared finding stays open unless
    # an exception in its contract or metric file covers it.
    changes = hook.declared_changes(root)
    record_missing = hook.session_record_missing(root)  # before it's saved
    user_config = hook.session_user_config_change(root)
    waived = D.resolve(checks, root=root, rel=rel, sql=sql, dialect=dialect,
                       contracts=contracts, allow_result=args.allow_result,
                       changed={p for p, _ in changes["git"]
                                + changes["session"]})
    # Said once: a contract the grain line names already isn't repeated.
    invalid = [note for note in D.invalid_declarations(root)
               if not any(note.split(" is not valid", 1)[0] + "," in c.why
                          for c in checks)]
    checks = waived.checks
    failing = [c for c in checks if c.status == "fail"]
    open_slugs = waived.open_slugs
    hidden = waived.hidden_slugs
    sha = RC.sql_sha256(sql)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    session = hook.load_session(root, os.environ.get("MUSE_SESSION_ID") or None)
    entries = session.setdefault("result_checks", {})
    entry = RC.record_attempt(entries.get(target), sha, open_slugs, now)
    entry["overridden"] = hidden
    entry.update(waived.session_fields())
    settled = RC.declared_settled(checks)
    if settled:
        entry["declared_settled"] = settled   # the receipt names them checked
    else:
        entry.pop("declared_settled", None)
    summary = getattr(extra, "summary", None) or {}
    if RC.stopped(summary):
        entry["capped"] = True  # some checks didn't run (the receipt says so)
    if any(c.rule == RC.RECONCILE and c.status == "not_verified"
           for c in checks):
        entry["undecided"] = True  # a declared comparison wasn't decided
    entries[target] = entry
    recorded = True
    try:
        safewrite.check(root, os.path.join(root, ".truequery", hook.SESSION_NAME))
    except OSError:
        recorded = False
    if recorded:
        hook.save_session(root, session)
    queries = [{"purpose": "query", "bytes_scanned": result.bytes_scanned,
                "duration_ms": result.duration_ms}] + extra
    record = {"kind": "query_check", "target": target, "connection": name,
              "dialect": dialect, "sql_sha256": sha,
              "attempt": entry["attempts"], "row_count": result.row_count,
              "truncated": result.truncated, "queries": queries,
              "probes": getattr(extra, "summary", None),
              "checks": [{"rule": c.rule, "status": c.status,
                          "metrics": c.metrics} for c in checks],
              "overridden": hidden, **waived.evidence_fields()}
    # Connection warnings (a role that can write, a certificate not
    # checked) go in the record that is written, as --reconcile's do.
    record["warnings"] = warnings
    from truequery import verify as V
    try:
        ev_path = V.append_evidence(root, [record])
        evidence = (f"{P._rel(ev_path, root)} (+1 record)" if ev_path else None)
    except OSError as exc:
        evidence = f"not written: {_evidence_problem(exc)}"
    static_dicts = [RP.finding_to_dict(f, ENGINE_VERSION) for f in static]
    report = RC.QueryCheckReport(
        target=target, connection=name, dialect=dialect, sql_sha256=sha,
        attempt=RC.shown_attempt(entry["attempts"]), retry_cap=RC.RETRY_CAP,
        cap_reached=entry["cap_reached"], static_findings=static_dicts,
        result_checks=checks, row_count=result.row_count,
        bytes_scanned=result.bytes_scanned, duration_ms=result.duration_ms,
        evidence_record=record)
    cap_line = (RC.CAP_MESSAGE.format(cap=RC.RETRY_CAP)
                if entry["cap_reached"] else None)
    levels = FAIL_LEVELS[:FAIL_LEVELS.index(args.fail_on) + 1]
    code = EXIT_FINDINGS if (
        any(waived.is_open(c) and c.severity in levels for c in failing)
        or any(f.severity in levels for f in static)) else EXIT_CLEAN
    # The result's values: stdout only, never evidence, session or receipt.
    masked = RC.masked_columns(
        sql, dialect, result.columns, contracts,
        building=RC.builds(contracts, rel, getattr(args, "dataset", None)))
    # The count-star findings a declared key alone kept quiet; an inline or
    # stdin query is named as the receipt names it, not `<input>`.
    star_clears = [dict(c, file=target) if rel is None else c
                   for c in clears if c["rule"] == RC.COUNT_STAR]
    if args.json:
        out = report.to_dict()
        out["exit_code"] = code
        out["overridden"] = hidden
        if waived.requested:
            out["waiver_requests"] = waived.requested
        if waived.excepted:
            out["excepted"] = waived.excepted
        out["session_recorded"] = recorded
        # The static findings a declared key alone kept quiet, not checked
        # against the data (as `review`'s not_checked.declared_clears), and
        # until W3-4b a warning too.
        out["declared_clears"] = RP.clear_items(star_clears)
        warnings = [*warnings, *RP.declared_clear_warnings(star_clears)]
        out["warnings"] = warnings
        # Names only, as in the text receipt's Changed lines.
        if user_config:
            out["user_config_changed"] = RP.user_config_json(user_config)
        if record_missing:
            out["session_record"] = record_missing
        if args.rows:
            if masked and RC.marks_unreadable(contracts):
                out["warnings"] = [*warnings, RC.hidden_why(contracts)]
            out["columns"] = list(result.columns)
            out["rows"] = RC.shown_rows(result, masked)
            out["value_hints"] = [line for c in checks for line in c.display]
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
        return code
    for f in static:
        print(SA.shown(f"{f.file}:{f.line} [{f.rule}] {f.why} (fix: {f.fix})"))
    for c in failing:
        tag = D.finding_tag(c, waived)
        print(SA.shown(f"{target} [{c.rule}] {c.why}{tag}"
                       + (f" (fix: {c.fix})" if c.fix else "")))
        for line in c.display:   # values from the data: stdout only
            print(SA.shown(f"  {line}"))
    notes = [line for c in checks if c.status == "pass" for line in c.display]
    for line in notes:   # e.g. an IN-list value no row holds: stdout only
        print(SA.shown(f"note: {line}"))
    if static or failing or notes:
        print()
    print(RC.render_result_table(result, masked, contracts))
    print()
    counts = {}
    for f in static:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    print(RP.render_query_receipt(
        report, counts, overrides=[(r, target, why)
                                   for r, why in waived.override_lines()],
        cap_line=cap_line, evidence=evidence, warnings=warnings,
        waivers=waived, changed=changes, invalid=invalid,
        user_config=user_config, record_missing=record_missing,
        # COUNT(*) over an outer join stays the static rule here (the
        # owner's split): a declared key keeps it quiet as offline, and the
        # receipt says it wasn't checked against the data.
        offline_clears=star_clears))

    if not recorded:
        print("truequery: session.json not written (a link in .truequery/); "
              "the retry count wasn't recorded", file=sys.stderr)
    if cap_line:
        print(f"truequery: {cap_line}", file=sys.stderr)
    return code


def cmd_setup(args: argparse.Namespace) -> int:
    from truequery import datasetup
    if args.yes and args.no:
        print("truequery: choose --yes or --no, not both", file=sys.stderr)
        return EXIT_ERROR
    return datasetup.run_setup(args, os.path.abspath("."))


def cmd_facts(args: argparse.Namespace) -> int:
    """`facts`: what is stored, the questions about it (`factstool.py`),
    and how it goes away. Connects to nothing."""
    from truequery import facts  # not loaded by hooks
    root = os.path.abspath(".")
    if args.facts_command in FACTS_QUESTIONS:
        return _ask_facts(root, args)
    only = args.connection
    forget_all = getattr(args, "all", False)
    if args.facts_command == "forget" and bool(only) == forget_all:
        print("truequery: facts forget needs --connection NAME (one "
              "connection's facts) or --all (every database's)", file=sys.stderr)
        return EXIT_ERROR
    try:
        # --all needs no project: it removes what is stored on this machine.
        config = {} if forget_all else (P.load_config(root) or {})
        connections = config.get("connections") or {}
        if args.facts_command == "status":
            code, out, err = facts.run_status(root, connections, only)
        else:
            code, out, err = facts.run_forget(root, connections, only)
    except facts.FactsError as exc:
        code, out, err = EXIT_ERROR, [], [f"truequery: {exc}"]
    for line in out:
        print(line)
    for line in err:
        print(line, file=sys.stderr)
    return code


# `truequery facts <question>`: the names of its arguments.
FACTS_QUESTIONS = {"search": ("words",), "table": ("table",),
                   "path": ("table", "other"), "name": ("name",), "map": ()}


def _ask_facts(root: str, args: argparse.Namespace) -> int:
    from truequery import factstool
    asked = [" ".join(v) if isinstance(v, list) else v for v in
             (getattr(args, a) for a in FACTS_QUESTIONS[args.facts_command])]
    try:
        config = P.load_config(root) or {}
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    code, out, err = factstool.answer(root, config, args.facts_command, asked,
                                      args.connection, args.page)
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    return code


def cmd_dbt(args: argparse.Namespace) -> int:
    """`dbt facts`: the manifest's tests as declared facts. Reads one
    file; writes nothing."""
    from truequery import dbtmanifest, keylookup
    root = os.path.abspath(".")
    given = args.manifest
    if given and os.path.isdir(given):
        if not os.path.isfile(os.path.join(given, "dbt_project.yml")):
            print(f"truequery: {given} has no dbt_project.yml: give the "
                  "manifest.json itself", file=sys.stderr)
            return EXIT_ERROR
        given = os.path.relpath(dbtmanifest.target_path(
            os.path.abspath(given), P._read_yaml_file), root)
    elif not given:
        if keylookup.dbt_project_dir(None, root) is None:
            print("truequery: no dbt_project.yml here: run this in a dbt "
                  "project, or give the path of a manifest.json",
                  file=sys.stderr)
            return EXIT_ERROR
        given = os.path.relpath(dbtmanifest.target_path(root, P._read_yaml_file),
                                root)
    found, notes, error = keylookup.manifest_for(None, root, explicit=given)
    if error:
        hint = (" (run `dbt parse` to write it)"
                if error.endswith("no such file") else "")
        print(f"truequery: {error}{hint}", file=sys.stderr)
        return EXIT_ERROR
    shown = keylookup._shown(found.path, root)
    if args.json:
        print(json.dumps(dbtmanifest.as_json(found, shown, notes), indent=2))
    else:
        for line in notes:
            print(f"truequery: {line}", file=sys.stderr)
        for line in dbtmanifest.lines(found, shown):
            print(line)
    return 0


def cmd_init_from_db(args: argparse.Namespace) -> int:
    from truequery import facts, fromdb, measure  # not loaded by hooks
    root = os.path.abspath(args.path or ".")
    if args.from_paths or args.force:
        print("truequery: init --from-db can't be used with --from or "
              "--force (it only adds draft contracts)", file=sys.stderr)
        return EXIT_ERROR
    if not os.path.isfile(os.path.join(root, "DATA.md")):
        print("truequery: init --from-db: no DATA.md here. Run `truequery "
              "init` first, then declare the connection under `connections:`",
              file=sys.stderr)
        return EXIT_ERROR
    target = None
    if args.measure:
        turned_off = False
        keep = flag = True if args.values else False if args.no_values else None
        try:
            if flag:
                facts.refuse_values()
            connections = (P.load_config(root) or {}).get("connections") or {}
            # Refuses a kind it can't measure before anything is opened.
            target = facts.resolve(root, args.from_db, connections,
                                   args.db_schema, must_exist=False)
            facts.require_outside(root)
            # First: nothing after this can leave a value behind.
            off = S.facts_values_off()
            if off:
                print(f"truequery: no values stored: {off}", file=sys.stderr)
            if args.no_values:
                gone = facts.REMOVED if facts.turn_values_off(target) else ""
                turned_off = True
            else:
                gone = facts.remove_values(target)
            if gone:
                print(f"truequery: {gone}", file=sys.stderr)
            private = measure.private_columns(root, connections, target,
                                              args.from_db)
            store = facts.Store(target.id, root)
            if store.files()[0]:     # before the database is even opened
                with store.lock():
                    keep, _marks = measure.prepare(
                        store, target, flag, private,
                        lambda line: print(f"truequery: {line}", file=sys.stderr))
                # Not --no-values: that would be remembered for the database.
                keep = flag if off else keep
            facts.resolve(root, args.from_db, connections, args.db_schema)
        except (P.ContextError, ValueError, facts.FactsError) as exc:
            print("truequery: init --from-db --measure: "
                  f"{facts.shown(exc)}", file=sys.stderr)
            if args.no_values and not turned_off:
                print("truequery: --no-values couldn't reach the facts stored "
                      "before, so any values in them are still there. "
                      "truequery facts status says what is stored; truequery "
                      "facts forget removes it", file=sys.stderr)
            return EXIT_ERROR
    adapter, code = _open_connection(root, args.from_db)
    if adapter is None:
        return code
    tables = None
    if args.tables:
        tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    try:
        metas = adapter.introspect_schema(schema=args.db_schema, tables=tables)
    except Exception as exc:  # noqa: BLE001
        if not _database_stop(exc):
            raise
        print(f"truequery: connection {args.from_db}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        adapter.close()
    if tables:
        found = {m.relation.lower() for m in metas} | {
            m.relation.split(".")[-1].lower() for m in metas}
        missing = [t for t in tables if t.lower() not in found]
        if missing:
            print(f"truequery: init --from-db: not in the database (or this "
                  f"role can't read it): {facts.shown(', '.join(missing))}",
                  file=sys.stderr)
            return EXIT_ERROR
    built = None
    if target and not any(m.relation.startswith(f"{target.database}.")
                          for m in metas):
        print(f"truequery: init --from-db --measure: no table to measure in "
              f"{facts.shown(target.database)} (or this role can't read it)",
              file=sys.stderr)
        return EXIT_ERROR
    if target:
        for meta in metas:
            why = meta.relation.startswith(f"{target.database}.") and \
                fromdb.no_draft(meta)
            if why:
                print(facts.shown(f"truequery: {meta.relation} gets no draft "
                                  f"contract: {why}. It is measured"),
                      file=sys.stderr)
        away = [m for m in metas
                if not m.relation.startswith(f"{target.database}.")]
        if away:
            print(facts.shown(
                f"truequery: measuring the tables of {target.database} only. "
                f"{facts._plural(len(away), 'table')} of other databases "
                "this user can read get draft contracts without counts "
                "(--schema NAME measures another, and drafts only its tables)"),
                file=sys.stderr)
        built, code = _measure(root, args, target, tables, private, keep)
        if built is None:
            return code
    try:
        result = fromdb.plan(root, args.from_db, metas, {
            name: {"rows": t["measured"]["rows"], "keys": t["measured"]["keys"]}
            for name, t in built.doc["tables"].items() if "measured" in t
        } if built else None)
        written = fromdb.write(root, result)
    except (safewrite.UnsafePathError, P.ContextError, ValueError, OSError) as exc:
        unsafe = isinstance(exc, safewrite.UnsafePathError)
        head = "init: nothing written" if unsafe else "init --from-db"
        if isinstance(exc, OSError) and exc.filename and not unsafe:
            exc = facts.shown(f"{os.path.relpath(exc.filename, root)} can't be read or "
                              f"written: {exc.strerror}")
        print(f"truequery: {head}: {exc}", file=sys.stderr)
        if built:      # hours of work: say that the facts are stored
            print(json.dumps({"facts": measure.summary(built)}, indent=2,
                             sort_keys=True) if args.json else
                  "\n".join(measure.summary_lines(args.from_db, built)))
        return EXIT_ERROR
    if args.json:
        out = fromdb.public(result, written)
        out["write_role"] = bool(getattr(adapter, "allow_write_role", False))
        if built:
            out["facts"] = measure.summary(built)
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        if getattr(adapter, "allow_write_role", False):
            words = getattr(adapter, "role_words", "can write")
            print(f"Warning: connection {args.from_db}: connected as a role "
                  f"that {words}; reads only, in a read-only transaction")
        for line in fromdb.render_text(result, written):
            print(line)
        if built:
            if away:
                print(facts.shown(
                    f"Only {target.database} was measured "
                    f"({facts._plural(len(metas) - len(away), 'table')}), not the "
                    f"{facts._plural(len(away), 'table')} of other databases "
                    "(--schema NAME measures another)"))
            for line in measure.summary_lines(args.from_db, built):
                print(line)
    return EXIT_CLEAN


def _measure(root: str, args, target, tables: list[str] | None, private: dict,
             values: bool | None):
    """`--measure`: (the result, None) or (None, exit code) after saying
    why. Progress on stderr, names and counts only."""
    from truequery import adapters, facts, measure
    connections = P.load_config(root)["connections"]
    go_on = ("The tables finished so far are kept: run the same command "
             + ("without --fresh " if args.fresh else "") + "to go on. "
             "truequery facts status says what is stored")

    def say(line: str) -> None:
        print(f"truequery: {facts.shown(line)}", file=sys.stderr, flush=True)

    try:
        built = measure.build(
            target, lambda: adapters.connect(root, args.from_db, connections,
                                             timeout_ms=measure.TIMEOUT_MS),
            wanted=tables, values=values, fresh=args.fresh,
            private=private, say=say)
    except KeyboardInterrupt:
        say(f"stopped. {go_on}")
        return None, 130
    except facts.FactsError as exc:
        say(f"init --from-db --measure: {exc}")
        return None, EXIT_ERROR
    except (measure.Stopped, adapters.AdapterError) as exc:
        say(f"connection {args.from_db}: {exc}. {go_on}")
        return None, EXIT_ERROR
    return built, None


def cmd_init(args: argparse.Namespace) -> int:
    if not args.measure and (args.values or args.no_values or args.fresh):
        print("truequery: init: --values, --no-values and --fresh go with "
              "--from-db NAME --measure", file=sys.stderr)
        return EXIT_ERROR
    if args.from_db:
        return cmd_init_from_db(args)
    if args.db_schema or args.tables or args.measure:
        print("truequery: init: --schema, --tables and --measure go with "
              "--from-db",
              file=sys.stderr)
        return EXIT_ERROR
    root = os.path.abspath(args.path or ".")
    drafts = None
    if args.from_paths and args.force:
        # --force rewrites DATA.md, dropping its `bases:`, which the drafts
        # would point at: they'd fail `truequery contract validate`.
        print("truequery: init: --force and --from can't be used together "
              "(--force rewrites DATA.md and would drop the bases the drafts "
              "use). Run `truequery init --force` first, then `--from`",
              file=sys.stderr)
        return EXIT_ERROR
    if args.from_paths:
        from truequery import initfrom  # not loaded by hooks
        try:
            # Every source is checked before anything is written.
            drafts = initfrom.plan(root, args.from_paths)
        except (initfrom.InitFromError, P.ContextError, ValueError) as exc:
            print(f"truequery: init --from: {exc}", file=sys.stderr)
            return EXIT_ERROR
    stack = P.detect_stack(root)
    dialect = P.detect_dialect(root, stack)
    config = P.default_config(stack, dialect)
    wrote, kept = [], []
    data_md = os.path.join(root, "DATA.md")
    write_data_md = args.force or not os.path.exists(data_md)
    contracts_dir = os.path.join(root, "contracts")
    skipped_models: list[tuple[str, str, str]] = []
    seeds = P.seed_plan(root, skipped_models)
    try:
        # Never through a link: every target is checked before anything
        # is written.
        if write_data_md:
            safewrite.check(root, data_md)
        safewrite.check(root, contracts_dir)
        for dest, _spec, _source in seeds:
            safewrite.check(root, dest)
        if drafts is not None:
            for dest in initfrom.targets(root, drafts):
                safewrite.check(root, dest)
        if write_data_md:
            with safewrite.open_text(root, data_md, "w") as handle:
                handle.write(P.render_data_md(config))
            wrote.append(data_md)
        else:
            kept.append(data_md)
        safewrite.makedirs(root, contracts_dir)
        # Contracts hold the team's confirmed answers: seeded when missing,
        # never overwritten, not even with --force.
        for path in P.seed_contracts(root, seeds):
            wrote.append(path)
        drafted: list[str] = []
        if drafts is not None:
            drafted = initfrom.write(root, drafts)
    except safewrite.UnsafePathError as exc:
        print(f"truequery: init: nothing written: {exc}", file=sys.stderr)
        return EXIT_ERROR
    summary = {"stack": stack, "dialect": dialect, "wrote": wrote,
               "kept": kept}
    if skipped_models:
        summary["skipped_models"] = [
            {"name": n, "source": src, "reason": why}
            for n, src, why in skipped_models]
    if drafts is not None:
        summary["from"] = initfrom.public(drafts, drafted)
    if args.sarif:
        print(RP.render_sarif([], ENGINE_VERSION))
    elif args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        for path in wrote:
            print(f"wrote {path}")
        for path in kept:
            print(f"kept existing {path} (use --force to overwrite)")
        for name, src, why in skipped_models:
            print(f"skipped dbt model {json.dumps(name)} in {src}: {why}, "
                  "so it can't be a contract file name")
        print(f"init: stack={stack} dialect={dialect or 'auto'} "
              f"({len(wrote)} wrote, {len(kept)} kept)")
        if drafts is not None:
            for line in initfrom.render_text(drafts, drafted):
                print(line)
    return EXIT_CLEAN


def cmd_scaffold(args: argparse.Namespace) -> int:
    from truequery import scaffold as SC  # not loaded by hooks
    root = os.path.abspath(".")
    try:
        result = SC.plan(args.contracts, args.out, root)
        written = SC.write(result, args.force, root)
    except SC.ScaffoldError as exc:
        print(f"truequery: scaffold: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps({"written": [P._rel(os.path.abspath(p), root)
                                      for p in written],
                          "contracts": [{"contract": r["contract"],
                                         "dataset": r["dataset"],
                                         "draft": r["draft"]}
                                        for r in result]},
                         indent=2, sort_keys=True))
        return EXIT_CLEAN
    for item in result:
        note = " (from a draft contract: confirm it, then regenerate)" \
            if item["draft"] else ""
        for key in ("module", "tests"):
            print(f"wrote {P._rel(os.path.abspath(item[key]), root)}{note}")
    print(f"scaffold: {RP._plural(len(result), 'contract')}. Write the "
          "transform between read_<dataset>() and check_<dataset>(); run "
          "the tests with pytest")
    return EXIT_CLEAN


def _context_catalog(root, name, connections, tables) -> str:
    """One TABLES line from the connection's catalog (no scans); one line
    saying so when it can't be read. Never fails `context`."""
    from truequery import resultcheck as RC
    kind = connections[name]["kind"]
    try:
        from truequery import adapters
        adapter = adapters.connect(root, name, connections)
        for notice in getattr(adapter, "notices", ()):
            print(f"truequery: {notice}", file=sys.stderr)
        try:
            return RC.catalog_line(adapter, name, kind, tables)
        finally:
            adapter.close()
    except Exception as exc:  # noqa: BLE001 - context must never fail on this
        head = f"TABLES on {name} ({kind}): "
        if type(exc).__name__ == "ConfigRefused":
            # An agent reads this line: say who decides, not the user's fix.
            if "allow_write_role in DATA.md" in str(exc):
                return head + "not read: " + adapters.AGENT_WRITE_ROLE_NOTE
            check = SA.command("truequery verify --sql 'SELECT 1' "
                               "--connection {name}", name=name)
            return (head + "not read: the user's own TrueQuery config isn't "
                    f"valid; run {check} for the error, and tell the user")
        if kind not in ("postgres", "mysql"):
            return (head + "the catalog couldn't be read; check the "
                    "connection's path in DATA.md")
        # One line, no values: the adapters' errors are already scrubbed.
        if type(exc).__name__ == "RoleRefused":
            how = getattr(getattr(exc, "role", None), "how", None)
            why = ("the user can do more than read its data" if kind == "mysql"
                   else "the role can do more than read"
                   if how == "the role can do more than read"
                   else "the role can write")
            return (head + f"not read: {why}, so TrueQuery won't use it; run "
                    "`truequery verify --schema` for the fix and give it to "
                    "the user (don't change DATA.md or their config "
                    "yourself)")
        if type(exc).__name__ == "DriverMissing":
            return head + "not read: " + str(exc)
        if _database_stop(exc):
            return head + "not read: " + str(exc).split("\n")[0]
        return head + "not read: the connection couldn't be opened"


def cmd_context(args: argparse.Namespace) -> int:
    root = os.path.abspath(".")
    config = P.load_config(root)
    stale = config is None
    if stale:
        config = P.default_config(P.detect_stack(root), None)
    dialect = P.dialect_for(config)
    rel, target_text = None, ""
    if args.target and os.path.isdir(args.target):
        # A folder: every SQL file in it. One MODE when they agree, else
        # "mixed" with the modes listed.
        rel = P._rel(os.path.abspath(args.target), root)
        files = P.discover([args.target])
        modes = sorted({P.resolve_mode(P._rel(f, root), config, None)
                        for f in files}) or [P.resolve_mode("", config, None)]
        mode = modes[0] if len(modes) == 1 else "mixed (" + ", ".join(modes) + ")"
        tables = P.tables_in_files(files, dialect)
    else:
        if args.target:
            rel = P._rel(os.path.abspath(args.target), root)
            try:
                with PR.open_text(args.target) as handle:
                    target_text = handle.read()
            except OSError:
                print(f"truequery: no such file or folder: {args.target}",
                      file=sys.stderr)
                return EXIT_ERROR
        mode = P.resolve_mode(rel or "", config, None)
        tables = P.referenced_tables(target_text, dialect)
    contracts = P.load_contracts(root)
    metrics = P.load_metrics(root)
    scoped_metrics = (P.metrics_for_tables(tables, contracts, metrics)
                      if args.target else {m["metric"]: m
                                           for _, m in sorted(metrics.items())})
    data = _context_data(root, tables if args.target else None, contracts,
                         config)
    conns = (config or {}).get("connections") or {}
    conn_name = (config or {}).get("default_connection")
    conn = conns.get(conn_name) if conn_name else None
    local_conn = bool(conn) and conn.get("kind") in QUERY_KINDS
    evidence = (["file", "data"] if data["readable"] or local_conn
                else ["file"])
    directives = [f"MODE: {mode}", "STANDARD: 0.1",
                  "EVIDENCE_AVAILABLE: " + ", ".join(evidence)]
    if local_conn:
        directives.append(
            f"CONNECTION: {conn_name} ({conn['kind']}); before giving any "
            "number from a query, check what it returns: truequery verify "
            "--query <file.sql> (or --sql \"...\")")
        directives.append(_context_catalog(root, conn_name, conns,
                                           tables if args.target else None))
    if conns:
        with contextlib.suppress(Exception):   # context must never fail on this
            from truequery import factstool
            directives += factstool.context_lines(root, config)
    if data["readable"]:
        names = data["readable"]
        # The names go into a command: only when each is one plain word
        # (`truequery verify` with no names checks them all).
        if (len(names) <= CONTEXT_DATA_LIMIT
                and all(SA.arg(n) == n for n in names)):
            directives.append(
                f"DATA: {_context_names(names)} (local data; check it before "
                f"writing code: truequery verify {' '.join(names)})")
        else:  # one bracket, not two in a row
            directives.append(
                f"DATA: {_context_names(names)}; local data, so run "
                "truequery verify before writing code")
    if data["reader_missing"]:
        names = data["reader_missing"]
        why = ("DATA.md says this project doesn't want it (`setup: data: "
               "false`)" if data["reader_declined"]
               else "with the user's yes, run: truequery setup data")
        tail = f"the data reader isn't installed; {why}"
        directives.append(
            f"DATA_READER_MISSING: {_context_names(names)} (local data, but "
            f"{tail})" if len(names) <= CONTEXT_DATA_LIMIT else
            f"DATA_READER_MISSING: {_context_names(names)}; local data, but "
            f"{tail}")
    for table in tables:
        key = P.match_contract(table, contracts)
        if key is None:
            directives.append(f"CONTRACT_MISSING: {table}")
        elif contracts[key].get("status") == "draft":
            src = contracts[key].get("inferred_from") or "unconfirmed"
            directives.append(f"CONTRACT_DRAFT: {table} ({src})")
    if stale:
        directives.append("CONTEXT_STALE")
    doc = {"mode": mode, "standard": "0.1",
           "evidence_available": evidence,
           "data": {"datasets": data["readable"],
                    "reader_missing": data["reader_missing"]},
           "config": config, "target": rel,
           "tables_referenced": tables,
           "contracts": {t: contracts[P.match_contract(t, contracts)]
                         for t in tables
                         if P.match_contract(t, contracts) is not None},
           "metrics": scoped_metrics,
           "directives": directives,
           "stale": stale}
    if args.sarif:
        print(RP.render_sarif([], ENGINE_VERSION))
    elif args.json:
        print(json.dumps(doc, indent=2, sort_keys=True))
    else:
        print(f"# truequery context (project root: {root})")
        print(f"stack={config.get('stack')} "
              f"dialect={P.dialect_for(config) or 'auto'}")
        if rel:
            print(f"target={rel}")
        for table in tables:
            key = P.match_contract(table, contracts)
            contract = contracts.get(key) if key is not None else None
            if contract is not None:
                line = (f"contract {table}: grain={contract['grain']} "
                        f"keys={P._format_keys(contract['keys']) or '—'}")
                if contract.get("version") == 2:
                    line += f" kind={contract.get('kind', 'table')}"
                    if contract.get("status") == "draft":
                        line += " status=draft"
                    loc_str = _format_location_short(contract.get("location"))
                    if loc_str:
                        line += f" location={loc_str}"
                    sla_str = _format_freshness_short(
                        contract.get("freshness_sla"))
                    if sla_str:
                        line += f" freshness_sla={sla_str}"
                print(line)
                for cline in _format_v2_contract_details(table, contract):
                    print(cline)
        for mname, metric in sorted(scoped_metrics.items()):
            print(_format_metric_context_line(mname, metric))
        if not tables:
            print("(target references no tables)")
        for directive in directives:
            print(directive)
    return EXIT_CLEAN


CONTEXT_DATA_LIMIT = 10  # datasets named on one directive line


def _evidence_problem(exc: OSError) -> str:
    """Why the evidence log wasn't written, in plain words."""
    if isinstance(exc, safewrite.UnsafePathError):
        return str(exc)
    from truequery import verify as V
    return (f"`.truequery/{V.EVIDENCE_FILE}` can't be written "
            f"({exc.strerror or type(exc).__name__})")


def _context_names(names: list[str]) -> str:
    """At most CONTEXT_DATA_LIMIT names, then how many more."""
    names = [SA.shown(n) for n in names]
    if len(names) <= CONTEXT_DATA_LIMIT:
        return ", ".join(names)
    more = len(names) - CONTEXT_DATA_LIMIT
    return (", ".join(names[:CONTEXT_DATA_LIMIT])
            + f" and {more} more (truequery verify checks them all)")


def _context_data(root: str, tables: list[str] | None, contracts: dict,
                  config: dict | None) -> dict:
    """The local data `context` names: with a target (`tables` not None),
    only the contracts it references that point at local data; without
    one, every such contract in the project. Split into what `truequery
    verify` can read now and what needs the data reader."""
    from truequery import verify as V  # light: DuckDB isn't imported
    if tables is not None:
        keys = [P.match_contract(t, contracts) for t in tables]
        scoped = {k: contracts[k] for k in keys if k is not None}
    else:
        scoped = contracts
    local = [c for c in scoped.values() if V.has_local_data(c)]
    reader_ok = None
    readable, missing = [], []
    for contract in local:
        name = str(contract.get("dataset") or contract.get("table"))
        if V.needs_duckdb(contract):
            if reader_ok is None:
                reader_ok = V.duckdb_status()["installed"]
            if not reader_ok:
                missing.append(name)
                continue
        readable.append(name)
    declined = ((config or {}).get("setup") or {}).get("data") is False
    return {"readable": sorted(set(readable)),
            "reader_missing": sorted(set(missing)),
            "reader_declined": declined}


def _format_location_short(loc) -> str:
    if not isinstance(loc, dict):
        return ""
    bits: list[str] = []
    if loc.get("path"):
        bits.append(str(loc["path"]))
    if loc.get("format"):
        bits.append(f"format={loc['format']}")
    if loc.get("database"):
        bits.append(f"db={loc['database']}")
    if loc.get("relation"):
        bits.append(f"relation={loc['relation']}")
    if loc.get("base"):
        bits.append(f"base={loc['base']}")
    return "(" + ", ".join(bits) + ")" if bits else ""


def _format_freshness_short(sla) -> str:
    if isinstance(sla, str) and sla.strip():
        return sla.strip()
    if isinstance(sla, dict) and sla.get("column") and sla.get("max_age"):
        return f"{sla['column']}<={sla['max_age']}"
    return ""


def _format_measure_short(block) -> str:
    if not isinstance(block, dict):
        return ""
    expr = f"{block.get('agg')}({block.get('column')})"
    if block.get("where"):
        expr += f" where {block['where']}"
    return expr


def _format_metric_context_line(mname: str, metric: dict) -> str:
    parts = [f"metric {mname}: kind={metric['kind']}",
             f"dataset={metric['dataset']}"]
    if metric.get("meaning"):
        parts.append(f"meaning={metric['meaning']!r}")
    if metric["kind"] == "ratio":
        parts.append(
            f"numerator={_format_measure_short(metric.get('numerator'))}")
        parts.append(
            f"denominator={_format_measure_short(metric.get('denominator'))}")
    elif metric.get("measure"):
        parts.append(
            f"measure={_format_measure_short(metric.get('measure'))}")
    grain = metric.get("grain")
    if grain:
        g_str = (",".join(str(g) for g in grain)
                 if isinstance(grain, list) else str(grain))
        parts.append(f"grain={g_str}")
    if metric.get("unit"):
        parts.append(f"unit={metric['unit']}")
    return " ".join(parts)


def _format_v2_contract_details(table: str, contract: dict) -> list[str]:
    if contract.get("version") != 2:
        return []
    lines: list[str] = []
    cols = contract.get("columns") or {}
    if isinstance(cols, dict):
        col_bits: list[str] = []
        for cname, spec in cols.items():
            if not isinstance(spec, dict):
                continue
            tags: list[str] = []
            if spec.get("type"):
                tags.append(str(spec["type"]))
            if spec.get("nullable") is False:
                tags.append("nullable=false")
            elif spec.get("nullable") is True:
                tags.append("nullable=true")
            if spec.get("unit"):
                u = str(spec["unit"])
                if spec.get("currency"):
                    u += f" {spec['currency']}"
                elif spec.get("currency_column"):
                    u += f" @{spec['currency_column']}"
                tags.append(f"unit={u}")
            if spec.get("size_of"):
                tags.append(f"size_of={spec['size_of']}")
            if spec.get("time_zone"):
                tags.append(f"tz={spec['time_zone']}")
            if spec.get("relative_to"):
                tags.append(f"base={spec['relative_to']}")
            if spec.get("status_column"):
                tags.append(f"status_column={spec['status_column']}")
            if isinstance(spec.get("values"), dict):
                vals = ",".join(
                    f"{k}:{v['means']}" if isinstance(v, dict) and v.get("means")
                    else str(k)
                    for k, v in spec["values"].items()
                )
                tags.append(f"values=[{vals}]")
            elif isinstance(spec.get("values"), list):
                tags.append("values=[" + ",".join(
                    str(v) for v in spec["values"]) + "]")
            if spec.get("pii") is True:
                tags.append("pii=true")
            if tags:
                col_bits.append(f"{cname}({', '.join(tags)})")
        if col_bits:
            lines.append(f"  columns {table}: " + "; ".join(col_bits))
    return lines


def cmd_contract_validate(args: argparse.Namespace) -> int:
    root = os.path.abspath(".")
    try:
        report = P.validate_contracts_and_metrics(root, args.paths or None)
    except (P.ContextError, ValueError) as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    problems = report["problems"]
    warnings = D.exception_warnings(root)
    if warnings:
        report["warnings"] = warnings
    nc = len(report["contracts_checked"])
    nm = len(report["metrics_checked"])
    if args.sarif:
        sarif_results = [{
            "ruleId": f"{p['kind']}-schema",
            "level": "error",
            "message": {"text": p["message"]},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": p["file"]},
                }}],
        } for p in problems]
        doc = {
            "version": "2.1.0",
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "runs": [{
                "tool": {"driver": {
                    "name": "truequery",
                    "version": ENGINE_VERSION,
                    "informationUri":
                        "https://github.com/Analytically-ai/truequery",
                    "rules": [
                        {"id": "contract-schema",
                         "name": "Dataset contract validation",
                         "shortDescription": {
                             "text": "Dataset contract schema or cross-file "
                                     "reference error."}},
                        {"id": "metric-schema",
                         "name": "Metric definition validation",
                         "shortDescription": {
                             "text": "Metric schema, filter allowlist, or "
                                     "dataset/column reference error."}},
                    ],
                }},
                "results": sarif_results,
            }],
        }
        print(json.dumps(doc, indent=2, sort_keys=True))
    elif args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for p in problems:
            print(f"{p['file']}: [error] {p['kind']}: {p['message']}")
        for w in warnings:
            print(f"{w['file']}: [warning] {w['kind']}: {w['message']}")
        checked_parts = []
        if nc or not nm:
            checked_parts.append(RP._plural(nc, "contract"))
        if nm:
            checked_parts.append(RP._plural(nm, "metric"))
        checked_str = " and ".join(checked_parts)
        if not problems:
            if nc == 0 and nm == 0:
                print("truequery contract validate: no contract or metric "
                      "files found")
            else:
                print(f"no errors in {checked_str} validated")
        else:
            print(f"{RP._plural(len(problems), 'error')} in "
                  f"{checked_str} checked")
    return EXIT_FINDINGS if problems else EXIT_CLEAN


def _rules_set(args: argparse.Namespace, root) -> int:
    """`tq rules set` — a HUMAN command: writes rule settings to
    the project (DATA.md tq-config) or user config. Agents never run
    this; SKILL.md says so."""
    slug = args.target
    updates = {}
    if args.enabled is not None:
        updates["enabled"] = args.enabled == "on"
    if args.tier is not None:
        updates["tier"] = args.tier
    if args.severity is not None:
        updates["severity"] = args.severity
    problem = S.guard(slug, updates, std_registry.RECORDS)
    if problem:
        print(problem, file=sys.stderr)
        return EXIT_ERROR
    try:
        if args.scope == "user":
            where = S.write_user_rule(slug, updates)
        else:
            data_md = os.path.join(root, "DATA.md")
            try:
                with PR.open_text(data_md) as handle:
                    text = handle.read()
            except OSError:
                print("truequery: no DATA.md here; run `truequery init` first "
                      "(or use --scope user)", file=sys.stderr)
                return EXIT_ERROR
            new_text = S.data_md_with_rule(text, slug, updates)
            try:
                with safewrite.open_text(root, data_md, "w") as handle:
                    handle.write(new_text)
            except safewrite.UnsafePathError as exc:
                print(f"truequery: rules set: not written: {exc}",
                      file=sys.stderr)
                return EXIT_ERROR
            where = data_md
    except ValueError as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    eff = S.effective(root=root).rules[slug]
    state = ("on" if eff["enabled"] else "off") + f" tier={eff['tier']}"
    if eff["severity"]:
        state += f" severity={eff['severity']}"
    print(f"wrote {where}")
    print(f"{slug} is now {state} (effective, from the {eff['source']} "
          "settings)")
    if args.scope == "user" and eff["source"] == "project":
        print("note: DATA.md in this project sets this rule too, and a "
              "project setting overrides your user setting here.")
    return EXIT_CLEAN


def cmd_rules(args: argparse.Namespace) -> int:
    records = std_registry.RECORDS
    if getattr(args, "slug", None) == "set":
        return _rules_set(args, os.path.abspath("."))
    if args.slug:
        slug = args.slug
        if slug not in records:
            print(f"truequery: unknown rule: {slug}", file=sys.stderr)
            return EXIT_ERROR
        try:
            full = schema.load_all()[slug]
        except (schema.SchemaError, KeyError, OSError) as exc:
            print(f"truequery: cannot load {slug}: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if args.sarif:
            print(RP.render_sarif([], ENGINE_VERSION))
        elif args.json:
            print(json.dumps({
                "rule": full.id, "title": full.title,
                "domain": full.domain, "modes": list(full.modes),
                "enforcement": full.enforcement,
                "evidence": full.evidence,
                "severity": full.severity, "tier": full.tier,
                "implemented": full.implemented,
                "enabled": full.enabled,
                "statement": full.raw.get("statement"),
                "rationale": full.raw.get("rationale"),
                "fix": (full.raw.get("examples") or {}).get("good"),
                "proof": ({
                    "setup": full.proof.setup, "bad": full.proof.bad,
                    "bad_result": full.proof.bad_result,
                    "good": full.proof.good,
                    "good_result": full.proof.good_result,
                    "note": full.proof.note} if full.proof else None),
            }, indent=2, sort_keys=True))
        else:
            checked = "checked" if full.implemented else "not checked yet"
            print(f"{full.id} [{full.tier}] "
                  f"({checked}, {'on' if full.enabled else 'off'})")
            print(f"title: {full.title}")
            print(f"statement: {full.raw.get('statement')}")
            print(f"rationale: {full.raw.get('rationale')}")
            good = (full.raw.get("examples") or {}).get("good")
            if good:
                print(f"fix:\n{good}")
            if full.proof:
                print(f"proof bad:  {full.proof.bad}  "
                      f"-> {full.proof.bad_result}")
                print(f"proof good: {full.proof.good}  "
                      f"-> {full.proof.good_result}")
        return EXIT_CLEAN
    rows = [(slug, rec) for slug, rec in sorted(records.items())
            if args.all or rec["implemented"]]
    if args.sarif:
        print(RP.render_sarif([], ENGINE_VERSION))
        return EXIT_CLEAN
    try:
        eff, _ = _effective_for(args, os.path.abspath("."))
    except ValueError as exc:
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps(
            [{"rule": slug, "title": rec["title"],
              "implemented": rec["implemented"],
              "enabled": eff.rules[slug]["enabled"],
              "tier": eff.rules[slug]["tier"],
              "severity_override": eff.rules[slug]["severity"],
              "source": eff.rules[slug]["source"],
              "evidence": rec["evidence"],
              "enforcement": rec["enforcement"],
              "severity": rec["severity"]} for slug, rec in rows],
            indent=2, sort_keys=True))
    else:
        for slug, rec in rows:
            state = eff.rules[slug]
            head = f"{slug} [{'on' if state['enabled'] else 'off'} " \
                   f"{state['tier']}]"
            # The default list holds checked rules only; --all names the
            # rest in words.
            bits = [] if rec["implemented"] else ["not checked yet"]
            if state["severity"]:
                bits.append(f"severity: {state['severity']}")
            bits.append(f"source: {state['source']}")
            detail = f"({', '.join(bits)})"
            print(f"{head} {detail} {rec['title']}")
        if not args.all:
            hidden = sum(1 for rec in records.values()
                         if not rec["implemented"])
            print(f"({hidden} unimplemented records hidden; "
                  f"use --all)")
    return EXIT_CLEAN


def cmd_hook(args: argparse.Namespace) -> int:
    return hook.main(args)


def cmd_mcp(args: argparse.Namespace) -> int:
    from truequery import mcp_server

    if args.print_config is not None:
        try:
            print(mcp_server.format_client_config(args.print_config))
        except ValueError as exc:
            print(f"truequery mcp: {exc}", file=sys.stderr)
            return EXIT_ERROR
        return EXIT_CLEAN
    # Claude Code puts the project folder in CLAUDE_PROJECT_DIR for the
    # servers it starts; use it when --root isn't given.
    root = args.root or os.environ.get("CLAUDE_PROJECT_DIR") or None
    try:
        server = mcp_server.MCPServer(root=root)
    except ValueError as exc:
        message = str(exc)
        if not args.root and root:  # the folder came from the variable
            message = message.replace(
                "--root", "CLAUDE_PROJECT_DIR (no --root given)")
        print(f"truequery mcp: {message}", file=sys.stderr)
        return EXIT_ERROR
    return server.serve()


def cmd_install(args: argparse.Namespace) -> int:
    return hook.install(args)


def cmd_uninstall(args: argparse.Namespace) -> int:
    return hook.uninstall(args)


def cmd_status(args: argparse.Namespace) -> int:
    code = hook.status(args)
    from truequery import datasetup
    try:
        lines = datasetup.status_lines(os.path.abspath("."))
    except (P.ContextError, ValueError) as exc:
        lines = [f"unknown ({exc})"]
    print(f"truequery status: data reader: {lines[0]}")
    for line in lines[1:]:
        print(f"  {line}")
    return code


def cmd_ignore_add(args: argparse.Namespace) -> int:
    """Narrowest-ignore with a reason. Line scope is required: the agent
    may self-serve only one line; broader ignores are the user's call
    (hand-edit .truequery/ignores.json)."""
    from truequery.resultcheck import OVERRIDABLE as RESULT_RULES
    if args.rule not in std_registry.RECORDS and args.rule not in RESULT_RULES:
        print(f"truequery: unknown rule: {args.rule}", file=sys.stderr)
        return EXIT_ERROR
    if not args.reason or not args.reason.strip():
        print("truequery: --reason is required (who and what evidence)",
              file=sys.stderr)
        return EXIT_ERROR
    decl, problem = _waiver_declaration(args)
    if problem:
        print(f"truequery: {problem}", file=sys.stderr)
        return EXIT_ERROR
    match = re.match(r"^(.*):(\d+)$", args.target)
    if not match:
        print("truequery: target must be path:line — narrowest scope only; "
              "file-level ignores need a human", file=sys.stderr)
        return EXIT_ERROR
    raw_path, line = match.group(1), int(match.group(2))
    root = os.path.abspath(".")
    # Store the path the engine reports: relative to the project, with
    # forward slashes (`./models\\a.sql` -> `models/a.sql`).
    path = P._rel(os.path.abspath(raw_path), root)
    config = P.load_config(root)
    try:
        with PR.open_text(raw_path if os.path.isabs(raw_path)
                          else os.path.join(root, raw_path)) as handle:
            text = handle.read()
    except OSError:
        print(f"truequery: no such file: {raw_path}", file=sys.stderr)
        return EXIT_ERROR
    spans = E.statement_spans(path, text, (config or {}).get("dialect"),
                              P.connection_dialect(config))
    digest = E.stmt_hash_at(spans, line)
    # Outside any SQL statement, only an Airflow DAG (the DAG check) or
    # a file that imports pandas has findings a line ignore can cover.
    if digest is None and not (path.endswith(".py") and (
            E.project_checks.applies_to_file(path, text)
            or E.pandas_checks.imports_pandas(text))):
        print(f"truequery: line {line} is not inside a SQL statement",
              file=sys.stderr)
        return EXIT_ERROR
    state_dir = os.path.join(root, ".truequery")
    ignores_path = os.path.join(state_dir, "ignores.json")
    try:
        safewrite.check(root, ignores_path)  # never through a link
    except safewrite.UnsafePathError as exc:
        print(f"truequery: ignore add: not written: {exc}", file=sys.stderr)
        return EXIT_ERROR
    try:
        with PR.open_text(ignores_path) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {"ignores": []}
    if not isinstance(data, dict):
        data = {"ignores": []}
    entries = data.setdefault("ignores", [])
    entry = {"rule": args.rule, "path": path, "line": line,
             "stmt": digest, "offset": E.stmt_offset(spans, line),
             "reason": args.reason.strip()}
    if digest is None:
        # A Python line outside any statement span (an Airflow DAG
        # finding): that one line, matched by rule + file + line.
        del entry["stmt"], entry["offset"]
    if decl is not None:
        # A request, never an ignore: the finding stays open (declared.py).
        entry["declaration"] = decl.id
        entry["kind"] = D.REQUEST_KIND
    if decl is not None:
        # One request per declaration and statement: asking again replaces
        # the earlier reason instead of listing the request twice.
        same = ("rule", "path", "declaration", "kind", "stmt", "line")
        entries[:] = [e for e in entries if not (
            isinstance(e, dict) and e.get("kind") == D.REQUEST_KIND
            and all(e.get(k) == entry.get(k) for k in same))]
    if entry not in entries:
        entries.append(entry)
    try:
        safewrite.makedirs(root, state_dir)
        with safewrite.open_text(root, ignores_path, "w") as handle:
            json.dump(data, handle, indent=2)
    except safewrite.UnsafePathError as exc:
        print(f"truequery: ignore add: not written: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if decl is not None:
        source = P.declaration_source(root, decl.kind, decl.name) or (
            "metrics/" if decl.kind == "metric" else "contracts/")
        print(f"waiver requested with truequery ignore add: {args.rule} on "
              f"{path}:{line} for {decl.id} (reason recorded), not approved by "
              "the owner: the finding stays open, counts in the receipt and "
              "keeps the exit code. Tell the "
              "user: only the owner can waive it, by adding an exception "
              f"(reason, expires) under `exceptions:` in {source}"
              + (f" with check: {decl.check}"
                 if decl.check.startswith("reconciles_with:") else "") + ".")
        if decl.check == "key":
            print(f"If {path} doesn't build {decl.name}, ask the user (the "
                  "data's owner) to declare the files that do with "
                  f"`built_by:` in {source}; a waiver isn't the fix.")
        return EXIT_CLEAN
    print(f"ignore added: {args.rule} on {path}:{line} "
          f"(reason recorded)")
    if args.rule == D.GRAIN:
        print("It covers a grain given with --grain only. A grain from a "
              "contract (the file's name, built_by or --dataset) is a "
              "declaration: an ignore doesn't cover it (file a request with "
              "--declaration contract:<dataset>:key).")
    if args.rule == D.RECONCILE:
        print("It covers verify --reconcile's comparisons only. A comparison "
              "a contract declares in reconciles_with is a declaration: an "
              "ignore doesn't cover it (file a request for that one entry "
              "with --declaration contract:<dataset>:reconciles_with:<against>).")
    return EXIT_CLEAN


def _waiver_declaration(args):
    """(Declaration or None, problem or None) for `ignore add`'s
    --declaration: required for result/metric-reconciles, allowed for a
    rule a declaration can raise, refused for our own guesses."""
    raw = getattr(args, "declaration", None)
    if args.rule == D.METRIC and not raw:
        return None, (
            "result/metric-reconciles compares the query with a metric the "
            "owner declared in metrics/: an ignore can't silence it. To ask "
            "for a waiver, pass --declaration metric:<name> (a request: the "
            "finding stays open and the exit code doesn't change); the owner "
            "approves by adding an exception (reason, expires) under "
            "`exceptions:` in the metric's file")
    if not raw:
        return None, None
    if args.rule not in D.DECLARABLE:
        return None, (
            f"{args.rule} findings come from TrueQuery's own checks, not "
            "from a declaration: leave out --declaration")
    try:
        decl = D.parse_id(raw)
    except ValueError as exc:
        return None, str(exc)
    if decl.rule != args.rule:
        return None, f"{decl.id} raises {decl.rule} findings, not {args.rule}"
    root = os.path.abspath(".")
    if decl.kind == "metric":
        if decl.name.lower() not in P.load_metrics(root):
            return None, f"no metric named {decl.name} in metrics/"
    else:
        from truequery import resultcheck as RC
        contract = RC.dataset_contract(P.load_contracts(root), decl.name)
        if contract is None:
            return None, f"no contract for dataset {decl.name} in contracts/"
        if decl.check.startswith("reconciles_with:"):
            # One entry, named as the contract writes it: the request
            # matches that comparison's finding and no other.
            from truequery.contract_v2 import reconcile_against_key
            wanted = reconcile_against_key(decl.check.split(":", 1)[1])
            entries = [e for e in contract.get("reconciles_with") or []
                       if isinstance(e, dict)]
            match = [e for e in entries
                     if reconcile_against_key(e.get("against")) == wanted]
            if not match:
                listed = ", ".join(D.reconciles_id(RC.contract_name(contract),
                                                   e["against"])
                                   for e in entries) or "none"
                return None, (f"the {decl.name} contract has no reconciles_with "
                              f"entry against {decl.check.split(':', 1)[1]} "
                              f"(its entries: {listed})")
            decl = D.parse_id(D.reconciles_id(RC.contract_name(contract),
                                              match[0]["against"]))
    return decl, None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        # Program name follows the invoked entry point (`truequery`
        # or its `tq` alias), never a hardcoded default.
        prog=os.path.basename(sys.argv[0] or "truequery"),
        description="TrueQuery: catch SQL that silently returns the wrong "
                    "answer. Offline, deterministic, no LLM.")
    # The plugin's hook shim uses this as a handshake: it runs a
    # `truequery` on PATH only when it prints exactly "truequery <plugin
    # version>", so a stale or foreign binary is never trusted silently.
    parser.add_argument("--version", action="version",
                        version=f"truequery {ENGINE_VERSION}")
    sub = parser.add_subparsers(dest="command", required=False)

    # `check` is what agents tend to guess first; accept it.
    p_detect = sub.add_parser(
        "detect", aliases=["check"],
        help="run enabled checks on files/dirs (zero config)",
        epilog=EXIT_HELP)
    p_detect.add_argument("paths", nargs="+",
                          help=".sql and .py files or dirs")
    _add_output(p_detect)
    _add_rule_flags(p_detect)
    p_detect.set_defaults(func=cmd_detect)

    p_review = sub.add_parser(
        "review", help="checks plus the receipt (what was/wasn't checked)",
        epilog=EXIT_HELP)
    p_review.add_argument("paths", nargs="*",
                          help="files/dirs; default: the project")
    _add_output(p_review)
    _add_rule_flags(p_review)
    p_review.add_argument("--data", action="store_true",
                          help="also read the local data your contracts "
                               "point to (read-only) and add it to the "
                               "receipt; the same checks as `truequery "
                               "verify`. Data that breaks a contract exits "
                               "1; data that couldn't be verified exits 3")
    p_review.add_argument("--require", choices=["data"], default=None,
                          help="--require data: implies --data, and fails "
                               "(exit 3) when the data reader isn't "
                               "installed")
    p_review.add_argument("--now", default=None, metavar="ISO_TIME",
                          help="the time freshness is judged at (default: "
                               "now)")
    p_review.set_defaults(func=cmd_review)

    p_verify = sub.add_parser(
        "verify", help="check local data against its contracts (read-only)",
        epilog=VERIFY_EXIT_HELP)
    p_verify.add_argument("datasets", nargs="*",
                          help="dataset names; default: every contract with "
                               "local data")
    p_verify.add_argument("--json", action="store_true",
                          help="machine-readable report")
    p_verify.add_argument("--require", choices=["data"], default=None,
                          help="--require data: fail (exit 3) when the data "
                               "reader isn't installed, for CI")
    p_verify.add_argument("--now", default=None, metavar="ISO_TIME",
                          help="the time freshness is judged at, for "
                               "reproducible runs (default: now)")
    p_verify.add_argument("--allow-unverified", action="store_true",
                          help="exit 0 even when some data couldn't be "
                               "verified")
    p_verify.add_argument("--verbose", action="store_true",
                          help="print the reader's full error text on stderr "
                               "(it can quote a line of your data)")
    p_verify.add_argument("--schema", action="store_true",
                          help="compare the database's catalog (columns, "
                               "types, NOT NULL, keys) with the contracts "
                               "that name a connection; exit 1 on a "
                               "difference. Reads no rows")
    p_verify.add_argument("--query", default=None, metavar="FILE",
                          help="run a .sql file (or - for stdin) read-only on "
                               "a connection and check what it returns")
    p_verify.add_argument("--sql", default=None,
                          help="the same, for SQL given on the command line")
    p_verify.add_argument("--connection", default=None, metavar="NAME",
                          help="with --query or --reconcile: a connection "
                               "from DATA.md "
                               "(default: default_connection); with "
                               "--schema: only this connection")
    p_verify.add_argument("--grain", default=None, metavar="COL1,COL2",
                          help="with --query: the columns that should be "
                               "unique in the result")
    p_verify.add_argument("--dataset", default=None,
                          help="with --query: the dataset the query builds "
                               "(its confirmed keys are the grain)")
    p_verify.add_argument("--expect-rows", action="store_true",
                          help="with --query: zero rows is a finding (the "
                               "default; also inside a tests folder)")
    p_verify.add_argument("--allow-empty", action="store_true",
                          help="with --query: zero rows is an accepted "
                               "answer (a zero-row assertion query); skips "
                               "result/empty-result")
    p_verify.add_argument("--metric", default=None, metavar="NAME",
                          help="with --query: compare the result with this "
                               "metric from metrics/, compiled for the same "
                               "slice (result/metric-reconciles)")
    p_verify.add_argument("--target", default=None,
                          help="with --sql: the name the retry count is "
                               "kept under (default: --dataset, else ad-hoc; "
                               "naming ad-hoc queries keeps their retry "
                               "counts apart)")
    p_verify.add_argument("--allow-result", action="append", default=None,
                          metavar="RULE",
                          help="with --sql: a result rule the user asked to "
                               "ignore (printed as an override); never a "
                               "finding from a declaration (a metric, a "
                               "contract's key)")
    p_verify.add_argument("--fail-on", default="warning", choices=FAIL_LEVELS,
                          help="with --query: lowest severity that fails "
                               "(default warning: the result checks are "
                               "warnings)")
    p_verify.add_argument("--reconcile", nargs=2, default=None,
                          metavar=("LEFT", "RIGHT"),
                          help="compare two .sql files or tables "
                               "(schema.table) on a connection: row counts, "
                               "keys on one side only (--keys), totals "
                               "(--measures); exit 1 only when --expect "
                               "doesn't hold")
    p_verify.add_argument("--keys", default=None, metavar="K1,K2",
                          help="with --reconcile: the columns that match a "
                               "row on one side to the other")
    p_verify.add_argument("--measures", default=None, metavar="M1,M2",
                          help="with --reconcile: columns whose totals are "
                               "compared")
    p_verify.add_argument("--expect", default="none",
                          choices=["equal", "subset", "none"],
                          help="with --reconcile: equal (same rows, keys and "
                               "totals), subset (every left key is on the "
                               "right), none (default: a summary only)")
    p_verify.add_argument("--dbt-manifest", default=None, metavar="PATH",
                          help="with --query: the dbt manifest whose unique "
                               "tests give keys (default: the dbt project's "
                               "target/manifest.json, when there is one)")
    p_verify.add_argument("--rows", action="store_true",
                          help="with --query and --json: add the first 20 "
                               "result rows (pii columns as <pii>)")
    p_verify.set_defaults(func=cmd_verify)

    p_setup = sub.add_parser(
        "setup", help="install an optional part (only with --yes)")
    p_setup_sub = p_setup.add_subparsers(dest="setup_command", required=True)
    p_sdata = p_setup_sub.add_parser(
        "data", help="the data reader (DuckDB) that `truequery verify` uses "
                     "for data files and .duckdb databases")
    p_sdata.add_argument("--yes", action="store_true",
                         help="install it (without --yes: print the command "
                              "and change nothing)")
    p_sdata.add_argument("--no", action="store_true",
                         help="record in DATA.md that this project doesn't "
                              "want it; install nothing")
    p_sdata.set_defaults(func=cmd_setup)

    p_init = sub.add_parser(
        "init", help="detect stack/dialect; write DATA.md; seed contracts/ "
                     "(--from: draft contracts from data files)")
    p_init.add_argument("path", nargs="?", default=".",
                        help="project root (default .)")
    p_init.add_argument("--force", action="store_true",
                        help="rewrite DATA.md (contracts are never "
                             "overwritten)")
    p_init.add_argument("--from", dest="from_paths", nargs="+", default=None,
                        metavar="PATH",
                        help="also write draft contracts (version 2, status: "
                             "draft) from the CSV, JSONL and Parquet files "
                             "in these files or folders; they must be inside "
                             "the project or a base declared in DATA.md. A "
                             "relative path is looked up in the project "
                             "folder first, then in the current folder")
    p_init.add_argument("--from-db", dest="from_db", default=None,
                        metavar="CONNECTION",
                        help="also write draft contracts from a database's "
                             "catalog (a connection in DATA.md); reads no "
                             "rows, never overwrites a contract")
    p_init.add_argument("--schema", dest="db_schema", default=None,
                        metavar="SCHEMA",
                        help="with --from-db: only this schema")
    p_init.add_argument("--tables", default=None, metavar="T1,T2",
                        help="with --from-db: only these tables")
    p_init.add_argument("--measure", action="store_true",
                        help="with --from-db: also read the tables and keep "
                             "facts about them outside the project (rows, "
                             "NULLs, unique columns, links, near-copies; "
                             "see `truequery facts`). SQLite and MySQL; can "
                             "take hours on a large database, and goes on "
                             "where it stopped")
    p_vals = p_init.add_mutually_exclusive_group()
    p_vals.add_argument("--no-values", action="store_true",
                        help="with --measure: keep no value from the data, "
                             "and remove the ones kept before; remembered "
                             "for this database")
    p_vals.add_argument("--values", action="store_true",
                        help="with --measure: keep short value lists and "
                             "first and last dates again (the default until "
                             "--no-values; never for columns that look "
                             "personal)")
    p_init.add_argument("--fresh", action="store_true",
                        help="with --measure: measure every table again")
    p_init.add_argument("--json", action="store_true")
    p_init.add_argument("--sarif", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_facts = sub.add_parser(
        "facts", help="the facts `truequery init --from-db NAME --measure` "
                      "keeps about a database, outside the project: find a "
                      "table, its links and how to join two, a map of every "
                      "table, see what is "
                      "stored, remove it (never connects)")
    p_facts_sub = p_facts.add_subparsers(dest="facts_command", required=True)
    p_fstat = p_facts_sub.add_parser(
        "status", help="what is stored, from when, with or without values, "
                       "its size and where")
    p_fstat.add_argument("--connection", default=None, metavar="NAME",
                         help="only this connection (default: every "
                              "connection in DATA.md)")
    p_forget = p_facts_sub.add_parser(
        "forget", help="remove stored facts; only files TrueQuery wrote")
    p_forget.add_argument("--connection", default=None, metavar="NAME",
                          help="this connection's facts")
    p_forget.add_argument("--all", action="store_true",
                          help="every database's facts on this machine")
    for question, about, what in (
            ("search", "tables, columns and stored values that match some words",
             {"words": "what to look for"}),
            ("table", "one table: keys, look-alikes, links, then its columns",
             {"table": "a table, or TABLE.COLUMN for all that is known of one "
                       "column"}),
            ("path", "how to join two tables, and which rows that repeats",
             {"table": "one table", "other": "the other table"}),
            ("name", "the closest real names for a table or column that "
                     "doesn't exist", {"name": "the name that doesn't exist"}),
            ("map", "every table once, by name, with look-alikes grouped and how "
                    "they differ", {})):
        p_ask = p_facts_sub.add_parser(question, help=about)
        for arg, text in what.items():
            p_ask.add_argument(arg, metavar=arg.upper(), help=text,
                               **({"nargs": "+"} if arg == "words" else {}))
        p_ask.add_argument("--connection", default=None, metavar="NAME",
                           help="the connection in DATA.md (default: "
                                "default_connection, or the only one)")
        p_ask.add_argument("--page", type=int, default=1, metavar="N",
                           help="a later page of a long answer")
    p_facts.set_defaults(func=cmd_facts)

    p_dbt = sub.add_parser(
        "dbt", help="what a dbt project's tests declare, read from its "
                    "manifest (never runs dbt, never connects)")
    p_dbt_sub = p_dbt.add_subparsers(dest="dbt_command", required=True)
    p_dbtf = p_dbt_sub.add_parser(
        "facts", help="every test in the manifest: the declared fact it gives "
                      "(key, not null, link, allowed values) or why it gives "
                      "none")
    p_dbtf.add_argument("manifest", nargs="?", default=None, metavar="PATH",
                        help="a manifest.json, or a dbt project folder "
                             "(default: this folder's target/manifest.json)")
    p_dbtf.add_argument("--json", action="store_true",
                        help="machine-readable list")
    p_dbt.set_defaults(func=cmd_dbt)

    p_scaffold = sub.add_parser(
        "scaffold", help="generate a pipeline's boundaries in plain pandas "
                         "from contracts: typed readers, output checks, "
                         "pytest tests")
    p_scaffold.add_argument("contracts", nargs="+", metavar="CONTRACT",
                            help="contract files (or dataset names in "
                                 "contracts/); version 2, with columns")
    p_scaffold.add_argument("--out", default=SCAFFOLD_OUT, metavar="DIR",
                            help=f"where to write (default: {SCAFFOLD_OUT})")
    p_scaffold.add_argument("--force", action="store_true",
                            help="replace files a previous scaffold wrote")
    p_scaffold.add_argument("--json", action="store_true")
    p_scaffold.set_defaults(func=cmd_scaffold)

    p_context = sub.add_parser(
        "context", help="DATA.md summary + referenced contracts + directives")
    p_context.add_argument("--target", default=None,
                           help="only contracts this SQL file (or the SQL "
                                "files in this folder) references")
    p_context.add_argument("--json", action="store_true")
    p_context.add_argument("--sarif", action="store_true")
    p_context.set_defaults(func=cmd_context)

    p_rules = sub.add_parser(
        "rules", help="list rules with effective settings; "
                       "'set' adjusts a rule (human only)",
        epilog="truequery rules set <slug> --enabled on|off --tier T "
               "--severity S [--scope project|user]  # human-only "
               "command; agents must never change rule settings.")
    p_rules.add_argument("--all", action="store_true",
                         help="include unimplemented records")
    p_rules.add_argument("slug", nargs="?",
                         help="show one record (statement, fix, proof); "
                              "'set' writes rule settings")
    p_rules.add_argument("target", nargs="?",
                         help="slug for 'truequery rules set'")
    p_rules.add_argument("--json", action="store_true")
    p_rules.add_argument("--sarif", action="store_true")
    p_rules.add_argument("--enabled", choices=["on", "off"],
                         help="(set) enable or disable the rule")
    p_rules.add_argument("--tier", choices=["immediate", "stop"],
                         help="(set) per-edit or end-of-turn tier")
    p_rules.add_argument("--severity", choices=list(
                         ("error", "warning", "advisory")),
                         help="(set) severity in every mode")
    p_rules.add_argument("--scope", default="project",
                         choices=["project", "user"],
                         help="(set) write to DATA.md or user config")
    _add_rule_flags(p_rules)
    p_rules.set_defaults(func=cmd_rules)

    p_hook = sub.add_parser(
        "hook", help="agent-harness hook entrypoint (event JSON on stdin)")
    p_hook.add_argument("--harness", default="auto",
                        choices=["auto", "claude", "codex", "muse"])
    p_hook.add_argument("--event", default="auto",
                        choices=["auto", "post", "stop"],
                        help="override the payload event (tests)")
    p_hook.add_argument("--log-file", default=None)
    p_hook.set_defaults(func=cmd_hook)

    p_install = sub.add_parser(
        "install", help="write agent-harness hook configs")
    p_install.add_argument("--harness", default="auto",
                           choices=["auto", "claude", "codex", "muse"])
    p_install.add_argument("--scope", default="project",
                           choices=["project", "global"])
    p_install.set_defaults(func=cmd_install)

    p_uninstall = sub.add_parser(
        "uninstall", help="remove hook configs written by truequery install")
    p_uninstall.add_argument("--harness", default="auto",
                             choices=["auto", "claude", "codex", "muse"])
    p_uninstall.add_argument("--scope", default="project",
                             choices=["project", "global"])
    p_uninstall.set_defaults(func=cmd_uninstall)

    p_status = sub.add_parser(
        "status", help="report hook state per harness and the data reader "
                       "(never writes)")
    p_status.add_argument("--harness", default="auto",
                          choices=["auto", "claude", "codex", "muse"])
    p_status.add_argument("--scope", default="project",
                          choices=["project", "global"])
    p_status.set_defaults(func=cmd_status)

    p_ignore = sub.add_parser(
        "ignore", help="narrowest-ignore with a reason (line scope only)")
    p_ignore_sub = p_ignore.add_subparsers(dest="ignore_command",
                                           required=True)
    p_add = p_ignore_sub.add_parser("add")
    p_add.add_argument("rule", help="rule slug from truequery rules")
    p_add.add_argument("target", help="path:line (line required)")
    p_add.add_argument("--reason", default=None,
                       help="who and what evidence (required)")
    p_add.add_argument("--declaration", default=None, metavar="ID",
                       help="for a finding from a declaration "
                            "(metric:<name>, contract:<dataset>:key): file a "
                            "waiver request instead; it never hides the "
                            "finding (the owner approves an exception in the "
                            "contract or metric file)")
    p_add.set_defaults(func=cmd_ignore_add)

    p_contract = sub.add_parser(
        "contract", help="validate dataset contracts and metric definitions")
    p_contract_sub = p_contract.add_subparsers(dest="contract_command",
                                               required=True)
    p_cval = p_contract_sub.add_parser(
        "validate",
        help="validate contracts/*.yaml, metrics/*.yaml, and DATA.md bases")
    p_cval.add_argument("paths", nargs="*",
                        help="contract or metric files/dirs (default: "
                             "contracts/ and metrics/)")
    cval_out = p_cval.add_mutually_exclusive_group()
    cval_out.add_argument("--json", action="store_true",
                          help="machine-readable report")
    cval_out.add_argument("--sarif", action="store_true",
                          help="SARIF 2.1.0 report")
    p_cval.set_defaults(func=cmd_contract_validate)

    p_mcp = sub.add_parser(
        "mcp",
        help="run the read-only stdio MCP server, or print client config")
    p_mcp.add_argument(
        "--root", default=None, metavar="DIR",
        help="project root directory (default: $CLAUDE_PROJECT_DIR when set, "
             "else the current working directory)")
    p_mcp.add_argument(
        "--print-config", default=None, metavar="CLIENT",
        help="print copy-paste MCP config for a client without writing files "
             "(claude, cursor, vscode, codex, antigravity; alias: gemini)")
    p_mcp.set_defaults(func=cmd_mcp)

    p_demo = sub.add_parser(
        "demo",
        help="run an offline SQLite demo showing a planted double count "
             "and its receipt",
        description=(
            "Build an offline SQLite shop in a temporary folder, run "
            "`truequery verify --query` on a planted double count and its "
            "fixed twin, and print the finding and receipt. No account, "
            "key, or network needed."
        ),
    )
    p_demo.add_argument(
        "--keep", nargs="?", const="", default=None, metavar="DIR",
        help="keep the demo folder after the run (default: remove it); "
             "optionally name an empty or new folder")

    def _run_demo(args):
        from truequery.demo import cmd_demo
        return cmd_demo(args)

    p_demo.set_defaults(func=_run_demo)
    return parser


def _never_fail_to_print() -> None:
    """A letter the terminal's encoding doesn't have is printed as its
    number (``\\u8868``). Windows often pipes text in an older encoding: a
    table name or a value outside it ended the command with a traceback and
    exit 1, the code for findings."""
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "errors", None) == "strict" and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


@analyzer.quiet_sqlglot()
def main(argv: list[str] | None = None) -> int:
    _never_fail_to_print()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        print("\nTry: truequery detect <file.sql>  (start here)  |  "
              "truequery init  (new project)")
        return EXIT_ERROR
    try:
        return args.func(args)
    except P.ContextError as exc:
        # Unreadable DATA.md / user config: say so, never fall back to
        # defaults silently.
        print(f"truequery: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("truequery: stopped", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
