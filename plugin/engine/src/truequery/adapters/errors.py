"""Driver errors with no data in them.

Databases quote cell values in their errors (`invalid input syntax for type
integer: "alice@example.com"`, `Key (email)=(alice@example.com) already
exists`, MySQL's `Duplicate entry 'alice@example.com' for key …`) and
echo the query (`LINE 1: SELECT …`, MySQL's `near 'SELECT …' at line 1`).
`scrub` keeps what helps fix the query, the error class and the SQLSTATE or
error code, the kind of error and the names the query wrote, and removes
the values the same way on every database, so an error can go to the terminal,
the receipt, MCP output and evidence without carrying data or text an
attacker put in a cell. What is left is kept word by word: a word stays only
when it is one of the databases' own message words (`_MESSAGE_WORDS`), a type
name or a name the query wrote; anything else is `(…)`. A few Postgres
messages print a name with no quotes: it stays only in the forms Postgres's
own errors use. Long messages and queries are cut before any pattern runs,
and `scrub` never raises.
"""

from __future__ import annotations

import re
import unicodedata

MAX_SCRUBBED_CHARS = 300
# A message, and a query, are cut to these lengths before any pattern runs
# on them, so an error stays quick however long the cell it printed.
MAX_MESSAGE_CHARS = 10_000
MAX_QUERY_CHARS = 1_000_000
# What a message says when cleaning it failed: never the raw text.
SCRUB_FAILED = "its text isn't shown (it couldn't be cleaned of data values)"

# Everything after one of these is detail that quotes rows or the query.
_TAIL_MARKERS = re.compile(r"\b(?:DETAIL|HINT|CONTEXT)\s*:", re.IGNORECASE)
# `LINE 3: select …` and the caret line under it: the query, echoed.
_LINE_ECHO = re.compile(r"\bLINE\s+\d+\s*:.*", re.IGNORECASE | re.DOTALL)
# Postgres's `Key (email)=(alice@example.com)`: values in parentheses.
_KEY_FRAGMENT = re.compile(r"\bKey\s*\(.*", re.DOTALL)
# Balanced quoted runs; a doubled quote inside is an escaped quote.
_QUOTED = (
    re.compile(r'"(?:[^"]|"")*"'),
    re.compile(r"'(?:[^']|'')*'"),
    re.compile(r"`(?:[^`]|``)*`"),
    re.compile(r"«[^»]*»"),
)
# Every character that can open or close a quoted value: ASCII quotes, and
# the quotation marks of other languages (`„…“`, `«…»`, `»…«`, `「…」`), as a
# server whose messages are translated prints them.
_QUOTE_CHARS = "\"'`" + "".join(sorted(
    {chr(c) for c in range(0x80, 0x10000)
     if unicodedata.category(chr(c)) in ("Pi", "Pf")}
    | set("„‚「」『』〝〞〟＂＇｢｣﹁﹂﹃﹄′″‴´˝ʹʺ")))
_QUOTE_CLASS = "[" + re.escape(_QUOTE_CHARS) + "]"
# A quote left over (an unterminated value): drop it and everything after.
_STRAY_QUOTE = re.compile(_QUOTE_CLASS + ".*", re.DOTALL)


class AdapterError(Exception):
    """A database could not be opened or a query could not be run. The
    message is always safe to show: no values, no query text."""


class DriverMissing(AdapterError):
    """The database's driver isn't installed (the message says which extra
    installs it). Stops a run: exit 2."""


class RoleRefused(AdapterError):
    """The connection's role can write (or its MySQL user can do more than
    read) and the person's own config doesn't allow it. Stops a run: exit 2. `role` is the
    `RoleCheckResult`."""

    def __init__(self, message: str, *, role=None) -> None:
        super().__init__(message)
        self.role = role


class ServerUnsupported(AdapterError):
    """The server isn't one TrueQuery supports (MariaDB behind a `kind:
    mysql` connection). Stops a run: exit 2."""


class ConfigRefused(AdapterError):
    """The connection's settings stop it before anything connects:
    `allow_write_role: true` in DATA.md (no longer read), or an
    `allow_write_role` in the user's own config that TrueQuery can't read.
    Like a refused role, it stops the run (exit 2)."""


class QueryRefused(AdapterError):
    """The read-only gate refused the query before it reached the database."""


class QueryFailed(AdapterError):
    """The database raised an error; the message is `scrub`bed. `unknown`
    is what `unknown_name` found in it."""

    def __init__(self, message: str, *, code: str | None = None,
                 unknown: tuple[str, str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.unknown = unknown


class QueryTimeout(QueryFailed):
    """The query ran past `timeout_ms` and was stopped."""


def _is_mysql(exc: BaseException) -> bool:
    return type(exc).__module__.split(".")[0] == "pymysql"


def error_code(exc: BaseException) -> str | None:
    """The SQLSTATE (Postgres drivers) or engine error code, when the
    exception carries one: for MySQL (PyMySQL), the error number."""
    if _is_mysql(exc):
        args = getattr(exc, "args", ())
        if args and isinstance(args[0], int) and 0 < args[0] < 100_000:
            return str(args[0])
        return None
    for attr in ("sqlstate", "pgcode"):
        val = getattr(exc, attr, None)
        if isinstance(val, str) and re.fullmatch(r"[0-9A-Z]{5}", val):
            return val
    diag = getattr(exc, "diag", None)
    val = getattr(diag, "sqlstate", None)
    if isinstance(val, str) and re.fullmatch(r"[0-9A-Z]{5}", val):
        return val
    name = getattr(exc, "sqlite_errorname", None)
    if isinstance(name, str) and re.fullmatch(r"SQLITE_[A-Z_]+", name):
        return name
    return None


# MySQL's `… near 'SELECT …' at line 1`: the query, echoed.
_MYSQL_NEAR = re.compile(r"\bnear\b.*", re.IGNORECASE | re.DOTALL)
# Databases put values between quotes without escaping the quotes inside
# them (`Duplicate entry 'O'Brien' for key …`, DuckDB's `Could not convert
# string 'a' b 'c' to INT32`), so balanced runs can't find where a value
# ends: everything from the first quote to the last goes.
# The message's own contractions (`Can't`, `doesn't`, `it's`) aren't
# quotes: whole English words only, so a quote around a value is never one.
_CONTRACTION = re.compile(
    r"\b(?:[Cc]an|[Dd]oesn|[Dd]on|[Ii]sn|[Ww]asn|[Ww]on|[Cc]ouldn|[Aa]ren"
    r"|[Dd]idn|[Hh]asn|[Hh]aven|[Hh]adn|[Ss]houldn|[Ww]ouldn|[Ww]eren|[Mm]ustn"
    r"|[Nn]eedn|CAN|DOESN|DON|ISN)'[Tt]\b"
    r"|\b(?:[Ii]t|[Tt]hat|[Tt]here|[Ww]hat|[Ll]et)'s\b")
# Some messages carry a value as a bare number (MySQL's `Longitude
# 1634627136.000000 is out of range`, DuckDB's `Type INT64 with value
# 987654321098 can't be cast`): every number that isn't part of a name goes.
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?!\w|\.\d)"
                     # bytes and code points of a value (`0xc3 0x28`, `U+00E9`)
                     r"|(?<![\w.])(?:0x[0-9A-Fa-f]+|U\+[0-9A-Fa-f]{4,6})\b")
# ... except a type's size, which is the query's or the table's, not a
# value: `VARCHAR(10)`, `character varying(5)`, `DECIMAL(18,3)`, `UTF-8`.
_TYPE_SIZE = re.compile(
    r"\b(?:character\s+varying|bit\s+varying|n?varchar|n?char(?:acter)?|varbit|bit"
    r"|decimal|numeric|dec|float|timestamptz|timestamp|timetz|time|interval"
    r"|varbinary|binary|datetime)\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\)"
    r"|\bUTF-(?:8|16|32)\b", re.IGNORECASE)
# Stands in for a contraction's apostrophe while quotes are found: a
# private-use character, never a quote (U+2019 is one).
_APOSTROPHE = "\ue000"
# Error numbers whose whole message is text someone wrote (SIGNAL in a
# routine or trigger): never shown.
_MYSQL_USER_TEXT = {"1644": "a routine or trigger raised an error (SIGNAL)"}
# The same for Postgres (RAISE EXCEPTION or ASSERT in PL/pgSQL, or an error
# raised by code in another procedural language), SQLite (RAISE() in a
# trigger) and DuckDB (its error() function).
PG_USER_TEXT = ("a function or trigger raised an error (RAISE EXCEPTION); its "
                "text isn't shown because it can hold data values")
SQLITE_USER_TEXT = ("a trigger raised an error (RAISE); its text isn't shown "
                    "because it can hold data values")
DUCKDB_USER_TEXT = ("Invalid Input Error from a function (a regular expression, "
                    "a JSON path, a format string or error()); its text isn't "
                    "shown because it can hold data values")
# Postgres: a RAISE in the error's context, or code in a procedural
# language other than PL/pgSQL (PL/Python's plpy.error, …).
_PG_RAISED = re.compile(r"\bat RAISE\b|\bPL/(?!pgSQL\b)\w+ function\b")
# DuckDB's Invalid Input Errors that TrueQuery recognises, each said in
# fixed words (anything else may be error()'s text).
_DUCKDB_INPUT = (
    ("Division by zero", "Division by zero"),
    ("Could not parse string", "Could not parse a string with the format given"),
    ("Malformed JSON", "Malformed JSON"),
    ("Error when sniffing file", "the CSV file's format couldn't be detected"),
    ("CSV Error", "CSV Error (the file doesn't parse as CSV)"),
)
# The line a CSV error is on: a position in the file, not a value.
_CSV_LINE = re.compile(r"CSV Error on Line\b")

# A name in an error message, as a query can write it (no spaces, no quotes).
_NAME = r"(?P<{}>[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)*)"
# Whole first lines that name what the query wrote: (pattern, said as).
# The quoted parts are kept only when the query itself holds each name.
# `{t}`: a list of DuckDB type names, as its catalog spells them.
_TYPES = r"(?P<t>[A-Z][A-Z0-9_]*(?:\[\])*(?:, [A-Z][A-Z0-9_]*(?:\[\])*)*)"
# Postgres's encoding names, as its messages spell them.
_PG_ENCODINGS = (
    "SQL_ASCII|UTF8|EUC_JP|EUC_CN|EUC_KR|EUC_TW|EUC_JIS_2004|MULE_INTERNAL"
    "|LATIN10|LATIN[1-9]|ISO_8859_[5-8]|WIN125[0-8]|WIN866|WIN874|KOI8R|KOI8U"
    "|SJIS|SHIFT_JIS_2004|BIG5|GBK|UHC|GB18030|JOHAB")
_NAMED = tuple((re.compile(pattern.format(n=_NAME.format("n"), m=_NAME.format("m"),
                                          t=_TYPES, e=_PG_ENCODINGS) + r"\Z"), said)
               for pattern, said in (
    # Postgres
    (r'column "{n}" does not exist', 'column "{n}" does not exist'),
    (r'column "{n}" of relation "{m}" does not exist',
     'column "{n}" of relation "{m}" does not exist'),
    (r'relation "{n}" does not exist', 'relation "{n}" does not exist'),
    (r'schema "{n}" does not exist', 'schema "{n}" does not exist'),
    (r'type "{n}" does not exist', 'type "{n}" does not exist'),
    (r'column reference "{n}" is ambiguous', 'column reference "{n}" is ambiguous'),
    (r'column "{n}" must appear in the GROUP BY clause or be used in an '
     r"aggregate function", 'column "{n}" must appear in the GROUP BY clause '
     "or be used in an aggregate function"),
    (r'missing FROM-clause entry for table "{n}"',
     'missing FROM-clause entry for table "{n}"'),
    (r'syntax error at or near "{n}"', 'syntax error at or near "{n}"'),
    # DuckDB
    (r'Binder Error: Referenced column "{n}" not found in FROM clause!?',
     'Binder Error: Referenced column "{n}" not found in FROM clause'),
    (r'Binder Error: Referenced table "{n}" not found!?',
     'Binder Error: Referenced table "{n}" not found'),
    (r'Binder Error: Table "{m}" does not have a column named "{n}"',
     'Binder Error: Table "{m}" does not have a column named "{n}"'),
    (r'Binder Error: Ambiguous reference to column name "{n}"(?: \(use: .*\))?',
     'Binder Error: Ambiguous reference to column name "{n}"'),
    (r'Binder Error: column "{n}" must appear in the GROUP BY clause or must '
     r"be part of an aggregate function\.?", 'Binder Error: column "{n}" must '
     "appear in the GROUP BY clause or must be part of an aggregate function"),
    (r"Binder Error: No function matches the given name and argument types "
     r"'{n}\({t}\)'\. You might need to add explicit type casts\.",
     "Binder Error: No function matches the given name and argument types "
     "'{n}({t})'. You might need to add explicit type casts"),
    (r'Parser Error: syntax error at or near "{n}"',
     'Parser Error: syntax error at or near "{n}"'),
    (r"Catalog Error: (?P<k>Table|View|Scalar Function|Table Function|Aggregate "
     r"Function|Macro Function|Table Macro Function|Function|Type|Schema|Sequence"
     r"|Collation|Index) with name {n} does not exist!?",
     "Catalog Error: {k} with name {n} does not exist"),
    # The argument is the function's own parameter name.
    (r'Binder Error: The "(?P<k>[a-z_]+)" argument in function "{n}" must be a '
     r"constant expression", 'Binder Error: The "{k}" argument in function "{n}" '
     "must be a constant expression"),
    # SQLite
    (r'near "{n}": syntax error', 'near "{n}": syntax error'),
    # Postgres: the server's encoding names (only Postgres's own), and bytes
    # (wiped).
    (r'invalid byte sequence for encoding "(?P<k>{e})": '
     r"0x[0-9a-f]{{2}}(?: 0x[0-9a-f]{{2}})*",
     'invalid byte sequence for encoding "{k}": …'),
    (r"character with byte sequence 0x[0-9a-f]{{2}}(?: 0x[0-9a-f]{{2}})* in encoding "
     r'"(?P<k>{e})" has no equivalent in encoding "(?P<k2>{e})"',
     'character with byte sequence … in encoding "{k}" has no equivalent in '
     'encoding "{k2}"'),
))
# Whole first lines whose numbers count parts of the query, kept as they are.
_COUNTS = re.compile(
    r"(?:sub-select returns \d+ columns? - expected \d+"
    r"|\d+ values for \d+ columns"
    r"|(?:\d+(?:st|nd|rd|th) )?(?:ORDER|GROUP) BY term out of range - should be "
    r"between 1 and \d+"
    r"|second argument to likelihood\(\) must be a constant between 0\.0 and 1\.0"
    r"|ORDER BY position \d+ is not in select list"
    r"|Binder Error: ORDER term out of range - should be between 1 and \d+"
    # a position in the file being read, not a value (DuckDB's CSV reader;
    # an Invalid Input Error can be error()'s text, so it isn't kept)
    r"|Conversion Error: CSV Error on Line: \d+)\Z")
# DuckDB's second line after a binder or catalog error: names from the
# catalog (tables, columns, functions), before any data is read.
_QNAME = r'"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)*"'
_SUGGESTION = re.compile(r"(?:Did you mean (?P<a>{q})\?|Candidate (?P<w>bindings|"
                         r"tables): (?:: )?(?P<b>{q}(?:, {q}){{0,9}}))\Z".format(q=_QNAME))

# Postgres messages that print a name or an input with no quotes around it.
_PG_BARE = re.compile(
    r"(?P<head>operator does not exist: |operator is not unique: "
    r"|more than one operator named |cross-database references are not "
    r"implemented: |improper (?:qualified|relation|type) name \(too many dotted "
    r"names\): |improper %TYPE reference \(too many dotted names\): )(?P<rest>.*)\Z",
    re.DOTALL)
# The characters of a Postgres operator (`=`, `@>`, `||`), maybe qualified.
_PG_OP = re.compile(r"(?:[a-z_][a-z0-9_$]*\.)?[-+*/<>=~!@#%^&|?]{1,10}\Z")
# Type names as Postgres prints them in its own operator errors.
_PG_TYPES = frozenset("""
    bigint bit boolean bytea character cidr circle date inet integer interval
    json jsonb jsonpath line lseg macaddr macaddr8 money name numeric oid path
    pg_lsn pg_snapshot point polygon real smallint text tsquery tsvector
    txid_snapshot uuid xml unknown record void regclass regtype regproc
    regprocedure regoper regoperator regnamespace regrole regconfig
    regdictionary regcollation int2vector oidvector xid xid8 cid tid aclitem
    refcursor int4range int8range numrange tsrange tstzrange daterange
    int4multirange int8multirange nummultirange tsmultirange tstzmultirange
    datemultirange anyelement anyarray anynonarray anyenum anyrange
    anymultirange anycompatible anycompatiblearray
""".split()) | {"bit varying", "character varying", "double precision",
                "time without time zone", "time with time zone",
                "timestamp without time zone", "timestamp with time zone"}


# The words of the databases' own messages (Postgres, DuckDB, SQLite,
# MySQL), with SQL keywords and type names: what is left of a message keeps
# only these, the names the query wrote and the placeholders (`_known_words`).
# A word missing here costs a message some of its words, never a value.
_MESSAGE_WORDS = frozenset("""
    a about above accepting access according across add added addition
    address after again against aggregate aggregates aggregation alias
    aliases all allowed allows already also alter ambiguous an analyze and
    another any appear appears apply are aren't argument arguments
    arithmetic array arrays arrow as asc ascii at attempt attempted
    attempting authentication authorization authorized automatic available
    avoid away bad base base64 based be because been before begin being
    between big bigint bignum binary binder bindings bit bits blob body bool
    boolean both bound bounds brackets broken buffer but by byte bytea bytes
    call called calls can can't canceling candidate candidates cannot case
    cast casting casts catalog cause certificate chain change changed char
    character characters check checked choose clause clauses closed code
    codec codes collation collations collator column columns combine command
    commands comparable compare compared comparison compatible compound
    condition conditions conflict conflicting connect connected connecting
    connection constant constraint construct contain contained containing
    contains content context continuation conversion convert converted
    coordinate coordinates copy corresponds could couldn't count create
    created cross current currently data database databases datatype date
    dates datetime day days dd deadlock decimal declare declared decode
    deduce default defined definition delete delimited denied dependent
    deprecated derived desc destination detected determine did didn't
    different digit digits dimension dimensions directly directory
    disallowed disk distinct divide division do document does doesn't domain
    don't double drop duckdb due duplicate duplicated during each either
    element elements else empty enable encoded encoding encountered end
    ending entries entry enum equal equality equivalent errno error errors
    escape escaped estimate evaluate evaluated even every exact exactly
    exceeded exceeds except exception exclusive execute execution exist
    existing exists expected expired explicit explicitly expression
    expressions extract extracted failed feature fetch field fields file
    files filter final find first fit float float4 float8 following for
    foreign form format formats found fraction from full fully function
    functionally functions further generated geometry get given glob gone
    got grant group grouping groups hadn't handle handshake has hash
    hashable hashed hasn't have haven't having here hex hh hint hold holds
    host hostname hour hours hugeint identifier identifiers identify ilike
    illegal implemented implicit implicitly impossible in include included
    incompatible incomplete incorrect index indexes infinite information
    initial inner input inputs insert inside instead int int1 int128 int16
    int2 int32 int4 int64 int8 integer interrupted intersect interval into
    invalid io is isn't issuer it it's its itself join joinable joins json
    key keys keyword lambda last lateral latitude leading least left length
    less let's level like limit line lines list literal literals local lock
    locked login long longitude longtext lookup loop lost lower make
    malformed manual many map match matches matching max maximum may mean
    mediumint mediumtext member members merge message might minimum minute
    minutes mismatch misuse misused mixed mm mode modifying modulo month
    months more most ms multiple multiplication must mustn't mysql name
    named names native natural nchar near need needed needn't negation
    negative nested network new next no non nonaggregated none nonnumeric
    not nothing ns null nulls number numbers numeric numerical nvarchar
    object objects occurred of offset on one only only_full_group_by open
    operand operation operations operator operators option options or order
    ordered ordinal other out outer output outside over overflow parameter
    parameters parse parser parsing part partition passed password path
    pattern peer per permission pipe place please port position positions
    possible postgres postgresql power preceding precision prefix present
    primary privilege privileges procedure provided qualified qualify query
    quoted range rather read readonly reads real recognized record records
    recursive reference referenced references refused regular rejected
    relation relations remove repeated replace required requires reset
    resolve resolved respective restarting result results return returned
    returning returns right role roles routine row rows run running same
    scalar schema scope second seconds see select selected self sequence
    server session set setting should shouldn't shutdown side signed similar
    single size skip smallint some sort source spatial specified specifier
    sql sql_mode sqlite srid ss ssl stack statement statements step strict
    string strings struct structure subqueries subquery subtraction such sum
    supplied supported syntax system table tables target template term
    terminated terms text than that that's the their them then there there's
    these they this those ties time timed timeout timestamp timestamp_ms
    timestamp_ns timestamp_s timestamp_tz timestamptz timezone tinyint
    tinytext tls to token too total transaction transition trigger truncate
    truncated try type typed types ubigint uhugeint uint128 uint16 uint32
    uint64 uint8 uinteger unable unbounded under unexpected unicode union
    unique unit units unknown unnamed unnest unreachable unrecognized
    unsigned unsupported unterminated until up update upper us usage use
    used user uses using usmallint utf utf16 utf8 utinyint uuid valid value
    values varbinary varbit varchar variable variables varint varying
    verification verify version view violates was wasn't were weren't what
    what's when where which while window with within without won't word work
    would wouldn't wrong year years you your yyyy zero zone
""".split()) | {part for t in _PG_TYPES for part in t.split()} | set(
    "abcdefghijklmnopqrstuvwxyz")


def _query_words(sql: str | None) -> frozenset[str]:
    """The words of `sql` outside its string literals and comments, in
    lower case: the names the query itself wrote."""
    if not sql:
        return frozenset()
    s = str(sql)[:MAX_QUERY_CHARS]
    n, i, start, kept = len(s), 0, 0, []

    def skip_to(end: int) -> None:
        nonlocal i, start
        kept.append(s[start:i])
        i = start = n if end < 0 else end

    first = _QUERY_SPECIAL.search(s)
    i = first.start() if first else n
    while i < n:   # one pass: each comment or literal skipped once
        c = s[i]
        if c == "-" and s.startswith("--", i):
            skip_to(s.find("\n", i))
        elif c == "/" and s.startswith("/*", i):
            j = s.find("*/", i + 2)
            skip_to(j + 2 if j >= 0 else -1)
        elif c == "'":
            j = i + 1
            while True:
                k = s.find("'", j)
                if k < 0 or not s.startswith("''", k):
                    j = k + 1 if k >= 0 else -1
                    break
                j = k + 2
            skip_to(j)
        elif c == "$" and (i == 0 or not (s[i - 1].isalnum() or s[i - 1] == "_")) \
                and (m := _DOLLAR_TAG.match(s, i)):
            j = s.find(m.group(0), m.end())
            skip_to(j + len(m.group(0)) if j >= 0 else -1)
        else:
            nxt = _QUERY_SPECIAL.search(s, i + 1)
            i = nxt.start() if nxt else n
    kept.append(s[start:])
    return frozenset(w.lower() for w in re.findall(r"[A-Za-z_][\w$]*", " ".join(kept)))


_DOLLAR_TAG = re.compile(r"\$[A-Za-z_]*\$")
_QUERY_SPECIAL = re.compile(r"--|/\*|'|\$")


def _pg_type(text: str, words: frozenset[str]) -> bool:
    """`text` is a type name as Postgres prints it: a built-in one, or one
    whose every part the query wrote; arrays as `[]`."""
    base = re.sub(r"(?:\[\])+\Z", "", text)
    if base in _PG_TYPES:
        return True
    return bool(re.fullmatch(r"[a-z_][a-z0-9_$]*(?:\.[a-z_][a-z0-9_$]*)?", base)) \
        and all(part in words for part in base.split("."))


def _pg_bare(line: str, words: frozenset[str]) -> str | None:
    """A Postgres message that prints its input with no quotes: the input
    stays only in the forms Postgres's own errors use (`text = integer`, a
    name the query wrote), else it's `(…)`. None for any other message."""
    m = _PG_BARE.match(line)
    if not m:
        return None
    head, rest = m.group("head"), m.group("rest")
    if len(rest) > MAX_SCRUBBED_CHARS:   # longer than any name or type pair
        return head + "(…)"
    if head.startswith("operator"):
        parts = rest.split(" ")
        # `<type> <op> <type>` or `<op> <type>`; a type may hold spaces.
        for i, op in enumerate(parts):
            if _PG_OP.match(op) and i < len(parts) - 1 \
                    and (i == 0 or _pg_type(" ".join(parts[:i]), words)) \
                    and _pg_type(" ".join(parts[i + 1:]), words):
                return head + rest
    elif head.startswith("more than one operator"):
        if _PG_OP.match(rest):
            return head + rest
    elif re.fullmatch(r"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)+", rest) \
            and all(part.lower() in words for part in rest.split(".")):
        return head + rest
    return head + "(…)"


# Postgres messages that print a function's signature with no quotes:
# `function f(integer) does not exist` and the like.
_PG_SIG = tuple(re.compile(p + r"\Z", re.DOTALL) for p in (
    r"(?P<head>(?:function|aggregate|procedure|routine) )(?P<sig>.*)"
    r"(?P<tail> does not exist| is not unique| is not an aggregate)",
    r"(?P<head>)(?P<sig>.*)(?P<tail> is not a procedure| is not an aggregate "
    r"function| is an aggregate function| is not a function)",
    r"(?P<head>cast from type )(?P<sig>.*)(?P<tail> does not exist)",
))


def _pg_signature(sig: str, words: frozenset[str]) -> bool:
    """`name(type, …)`, `name(*)` or `name`, its name written by the query
    and its arguments type names (`_pg_type`)."""
    m = re.fullmatch(r"(?P<name>[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)*)"
                     r"(?:\((?P<args>[^()]*)\))?", sig)
    if not m or not all(p.lower() in words for p in m.group("name").split(".")):
        return False
    args = m.group("args")
    return not args or args == "*" or all(
        _pg_type(a.strip(), words) for a in args.split(","))


def _pg_sig(line: str, words: frozenset[str]) -> str | None:
    if len(line) > MAX_SCRUBBED_CHARS:
        line = line[:MAX_SCRUBBED_CHARS + 1]   # too long for a signature
    for pattern in _PG_SIG:
        m = pattern.match(line)
        if not m:
            continue
        sig = m.group("sig")
        if pattern is _PG_SIG[2]:   # cast from type <type> to type <type>
            a, sep, b = sig.partition(" to type ")
            ok = sep and _pg_type(a, words) and _pg_type(b, words)
        else:
            ok = _pg_signature(sig, words)
        return m.group("head") + (sig if ok else "(…)") + m.group("tail")
    return None


# DuckDB's JSON messages print their input: only their fixed start stays.
_DUCKDB_JSON = (
    (re.compile(r"(?:Conversion Error: )?Failed to cast value to [a-z]+: "),
     None),
    (re.compile(r"(?:Conversion Error: )?Expected [A-Z]+, but got [A-Z]+: "),
     None),
    (re.compile(r"(?:Conversion Error: )?Object .* has unknown key ", re.DOTALL),
     "Conversion Error: Object (…) has unknown key (…)"),
    (re.compile(r"(?:Conversion Error: )?Malformed JSON at byte \d+ of input: "
                r"[a-z ]+\.\s+Input: "), None),
)


def _duckdb_json(first: str) -> str | None:
    for pattern, said in _DUCKDB_JSON:
        m = pattern.match(first)
        if m:
            return said or m.group(0) + "(…)"
    return None


def _named(line: str, words: frozenset[str]) -> str | None:
    for pattern, said in _NAMED:
        m = pattern.match(line)
        if not m:
            continue
        names = m.groupdict()
        if all(part.lower() in words for key, name in names.items()
               if key != "t" and not key.startswith("k")
               for part in name.split(".")):
            return said.format(**names)
        return None
    return None


# DuckDB prints a catalog name with no quotes: one the query didn't write
# is `(…)`.
_CATALOG_HEAD = (r"Catalog Error: (?:Table|View|Scalar Function|Table Function"
                 r"|Aggregate Function|Macro Function|Table Macro Function|Function"
                 r"|Type|Schema|Sequence|Collation|Index) with name ")
_CATALOG_BARE = re.compile(r"(?P<head>" + _CATALOG_HEAD + r").*?"
                           r"(?P<tail> does not exist)?!?\Z", re.DOTALL)
# The starts of messages that print their input with no quotes: on a first
# line too long to read whole, that start and `(…)`.
_BARE_HEAD = re.compile(_PG_BARE.pattern.replace(r"(?P<rest>.*)\Z", "")
                        + "|" + _CATALOG_HEAD)


# DuckDB's echo of the query, at the very end of its message: a blank
# line, `LINE 1: <the query's line>` and the caret line under it.
_DUCKDB_ECHO = re.compile(r"LINE \d+: [^\n]*\n *\^+ *\Z")


def _strip_duckdb_echo(text: str) -> str:
    at = text.rfind("\nLINE ")
    if at < 0 or not _DUCKDB_ECHO.match(text, at + 1):
        return text
    before = text[:at]
    kept = before.rstrip()
    gap = before[len(kept):]
    if "\n" not in gap:   # the echo comes after a blank line
        return text
    return kept + gap[:gap.index("\n")]
# Where a message's useful part ends: its first line break, a detail
# section, a query echo, a `Key (…)=(…)` fragment, MySQL's `near '…'`.
_CUTS = (re.compile(r"[\r\n]"), _TAIL_MARKERS, _LINE_ECHO, _KEY_FRAGMENT)
_QUOTE = re.compile(_QUOTE_CLASS)


def _balanced(text: str, quotes: list[int]) -> bool:
    """Whether every quote has a partner: an even count of each ASCII quote
    (one after an odd run of backslashes, `\\"`, is escaped and not
    counted), and of the other quote characters together."""
    counts: dict[str, int] = {}
    for at in quotes:
        q = text[at]
        if q in "\"'`":
            run, i = 0, at - 1
            while i >= 0 and text[i] == "\\":   # each backslash read once
                run, i = run + 1, i - 1
            if run % 2:
                continue
        else:
            q = "other"
        counts[q] = counts.get(q, 0) + 1
    return all(n % 2 == 0 for n in counts.values())


# A word in what is left of a message (a contraction's apostrophe stands in
# as the placeholder).
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$\ue000]*")
_SIZE_IN_PIECE = re.compile(r"(?<=[A-Za-z])\(\d+(?:,\d+)?\)|(?<=UTF)-(?:8|16|32)\b")
# What else a kept piece may hold: punctuation and the placeholders.
_PUNCT = set("()[]{}<>:;,.!?*=+-/|&^%~#@\\…±")


def _known_words(text: str, words: frozenset[str]) -> str:
    """`text` with every piece (a run without spaces) that holds a word the
    databases' messages don't use, the query didn't write and isn't a type
    name, or a character that isn't plain punctuation, as `(…)`; a run of
    them is one `(…)`."""
    out: list[str] = []
    for piece in text.split():
        # A type's size, which `_wipe_numbers` kept: `varying(5)`,
        # `DECIMAL(18,3)`, `UTF-8`.
        rest = _SIZE_IN_PIECE.sub("", piece.replace("(…)", "").replace("…", ""))
        known = True
        for m in _WORD_RE.finditer(rest):
            w = m.group(0).replace(_APOSTROPHE, "'").lower()
            if w not in _MESSAGE_WORDS and w not in words:
                known = False
                break
        if known:
            left = _WORD_RE.sub("", rest)
            known = all(c in _PUNCT for c in left)
        if not known:
            piece = "(…)"
        if out and out[-1] == "(…)" and piece.startswith("(…)"):
            out[-1] = piece
        else:
            out.append(piece)
    return " ".join(out)


def _wipe_numbers(text: str) -> str:
    out, at = [], 0
    for m in _TYPE_SIZE.finditer(text):   # a type's size stays
        out += [_NUMBER.sub("…", text[at:m.start()]), m.group(0)]
        at = m.end()
    out.append(_NUMBER.sub("…", text[at:]))
    return "".join(out)


def _finish(text: str) -> str:
    # Control characters (a terminal's escape sequences) never reach output.
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" :;,.-!")
    text = text.replace(_APOSTROPHE, "'")
    if len(text) > MAX_SCRUBBED_CHARS:
        text = text[:MAX_SCRUBBED_CHARS].rstrip() + " …"
    return text


def english_messages(lc_messages: str | None) -> bool:
    """Whether a Postgres server's `lc_messages` setting gives its messages
    in English (`C`, `POSIX`, empty, an `en` locale): only those are read
    for names; another language's message shapes aren't known."""
    if lc_messages is None:
        return False
    v = str(lc_messages).strip()
    return v in ("", "C", "POSIX") or v.startswith("C.") \
        or bool(re.match(r"(?:en|English)(?:[_.\-@]|\Z)", v))


# What a Postgres error says when the server's messages are in another
# language: its class and SQLSTATE, then this.
OTHER_LANGUAGE_TEXT = ("the server's messages aren't in English, so only the "
                       "error code is shown (the text can hold data values)")


def scrub_text(message: str, *, mysql: bool = False, sql: str | None = None,
               connecting: bool = False) -> str:
    """See `_scrub_text`; never raises (`SCRUB_FAILED` if cleaning fails)."""
    try:
        return _scrub_text(message, mysql=mysql, sql=sql, connecting=connecting)
    except Exception:  # noqa: BLE001 - never the raw text
        return SCRUB_FAILED


def _suggestion(text: str, first: str, sql: str | None) -> str:
    """DuckDB's `Did you mean "orders"?` or `Candidate bindings: …` line
    after a catalog or binder error, or "". Not after a query with PIVOT."""
    if not first.startswith(("Catalog Error:", "Binder Error:")):
        return ""
    if "pivot" in str(sql or "")[:MAX_QUERY_CHARS].lower():
        return ""
    lines = [line.strip() for line in text.split("\n")[1:4] if line.strip()]
    m = _SUGGESTION.match(lines[0]) if lines else None
    if not m:
        return ""
    if m.group("a"):
        return f"Did you mean {m.group('a')}?"
    return f"Candidate {m.group('w')}: {m.group('b')}"


# DuckDB's `Could not convert string 'x' to ENUM('ok', 'sad') when casting
# …`, once wiped: `(…)) when casting`. Tidied only after the wipe, so
# nothing a value holds can move where the wipe starts or ends.
_ENUM_TAIL = re.compile(r"\A((?:Conversion Error: )?Could not convert string "
                        r"\(…\))\) when casting")


def _enum_target(text: str) -> str:
    return _ENUM_TAIL.sub(r"\1 to ENUM when casting", text)


def _scrub_text(message: str, *, mysql: bool = False, sql: str | None = None,
                connecting: bool = False) -> str:
    """`message` without values, detail sections, query echoes and
    `Key (…)=(…)` fragments, on one line.

    A database doesn't escape the quotes inside a value it prints, so
    everything from the message's first quote to its last goes, and every
    bare number (a type's size such as `VARCHAR(10)` stays). The message is
    cut at its first line break or detail section only where that can't be
    inside a value: a cut between the first and the last quote drops
    everything from the first quote on. A first line that only names what
    the query `sql` wrote (`column "custid" does not exist`, when the query
    holds `custid`) is kept as it is. `mysql=True` also cuts MySQL's
    `near '…'` echo. `connecting=True` (an error from opening a Postgres
    connection, before any query runs) removes balanced quoted runs only,
    so host and user names go but the reason stays."""
    text = str(message or "")
    cut_short = len(text) > MAX_MESSAGE_CHARS
    text = text[:MAX_MESSAGE_CHARS]
    if connecting and not mysql:
        m = _TAIL_MARKERS.search(text)
        if m:
            text = text[:m.start()]
        text = _KEY_FRAGMENT.sub("", _LINE_ECHO.sub("", text))
        for pattern in _QUOTED:
            text = pattern.sub("(…)", text)
        return _finish(_STRAY_QUOTE.sub("", text))
    words = _query_words(sql)
    if not mysql:
        whole_line = not cut_short or bool(re.search(r"[\r\n]", text))
        first = re.split(r"[\r\n]", text, maxsplit=1)[0].strip()
        if not whole_line:
            # Too long to read whole: never kept more fully than the same
            # message would be if it were short.
            head = _BARE_HEAD.match(first)
            if head:
                return _finish(head.group(0) + "(…)")
            sig = re.match(r"(?:function|aggregate|procedure|routine|cast from type) ",
                           first)
            if sig:
                return _finish(sig.group(0) + "(…)")
        else:
            kept = _named(first, words)
            if kept is not None:
                more = _suggestion(text, first, sql)
                return _finish(f"{kept}. {more}" if more else kept)
            if _COUNTS.match(first):
                return _finish(first)
            bare = _pg_bare(first, words)
            if bare is not None:
                return _finish(bare)
            cat = _CATALOG_BARE.match(first)
            if cat:
                return _finish(cat.group("head") + "(…)" + (cat.group("tail") or ""))
            sig = _pg_sig(first, words)
            if sig is not None:
                return _finish(sig)
        json_start = _duckdb_json(first)
        if json_start is not None:
            return _finish(_wipe_numbers(json_start))
        text = _strip_duckdb_echo(text)
    text = text.replace(_APOSTROPHE, "")
    text = _CONTRACTION.sub(lambda c: c.group(0).replace("'", _APOSTROPHE), text)
    quotes = [m.start() for m in _QUOTE.finditer(text)]
    cuts = list(_CUTS) + ([_MYSQL_NEAR] if mysql else [])
    cut = min((m.start() for p in cuts for m in [p.search(text)] if m),
              default=len(text))
    if not quotes or cut < quotes[0]:
        text = text[:cut]
    elif cut > quotes[-1] and len(quotes) > 1 and not cut_short \
            and _balanced(text, quotes) and "..." not in text[quotes[-1]:cut]:
        text = text[:quotes[0]] + "(…)" + text[quotes[-1] + 1:cut]
    else:
        # The cut may be inside a value, a quote has no partner (a value
        # the database cut short ends in `...` with no closing quote), or
        # the message was too long to see its last quote: nothing from the
        # first quote on.
        text = text[:quotes[0]] + "(…)"
    return _finish(_known_words(_enum_target(_wipe_numbers(text)), words))


# MySQL's ER_BAD_FIELD_ERROR (`Unknown column 'o.custid' in 'field list'`)
# and ER_NO_SUCH_TABLE (`Table 'shop.odrers' doesn't exist`).
_MYSQL_UNKNOWN = {"1054": ("column", re.compile(r"\AUnknown column '(.+?)' in '")),
                  "1146": ("table", re.compile(r"\ATable '(.+)' doesn't exist"))}
_SQLITE_UNKNOWN = re.compile(r"\Ano such (table|column): (.+)\Z")


def unknown_name(exc: BaseException, sql: str) -> tuple[str, str] | None:
    """("table" or "column", the name) when the database says the query
    names something that doesn't exist. Only a name the query itself
    holds: whatever else an error quotes stays out."""
    if _is_mysql(exc):
        kind, pattern = _MYSQL_UNKNOWN.get(error_code(exc) or "", ("", None))
        args = getattr(exc, "args", ())
        m = pattern.search(str(args[1])) if pattern and len(args) > 1 else None
        name = m.group(1) if m else ""
    else:
        m = _SQLITE_UNKNOWN.search(str(exc))
        kind, name = m.groups() if m else ("", "")
    last = name.rpartition(".")[2]
    return (kind, name) if last and last.lower() in sql.lower() else None


def _user_raised(exc: BaseException, code: str | None,
                 connecting: bool = False) -> str | None:
    """The fixed words for an error whose text someone wrote (a RAISE, a
    SIGNAL, DuckDB's error()), or None."""
    if (code or "").startswith("P0"):
        return PG_USER_TEXT
    diag = getattr(exc, "diag", None)
    context = getattr(diag, "context", None)
    if isinstance(context, str) and _PG_RAISED.search(context):
        return PG_USER_TEXT
    whole = str(exc)[:MAX_MESSAGE_CHARS]
    m = re.search(r"\bCONTEXT\s*:", whole)
    if m and _PG_RAISED.search(whole, m.end()):
        return PG_USER_TEXT
    if connecting and re.search(r"\bRAISE\b|\bPL/(?!pgSQL\b)\w+\b", whole):
        # A login trigger, before the server's language is known: its
        # context line may be translated, the keyword isn't.
        return PG_USER_TEXT
    if code == "SQLITE_CONSTRAINT_TRIGGER":
        return SQLITE_USER_TEXT
    module = type(exc).__module__.split(".")[0]
    if module in ("duckdb", "_duckdb") and type(exc).__name__ == "InvalidInputException":
        first = re.split(r"[\r\n]", whole, maxsplit=1)[0]
        first = first.removeprefix("Invalid Input Error:").strip()
        if _CSV_LINE.match(first):
            return ("Invalid Input Error: CSV Error (the file doesn't parse as "
                    "CSV)")
        for start, said in _DUCKDB_INPUT:
            if first.startswith(start):
                return f"Invalid Input Error: {said}"
        return DUCKDB_USER_TEXT
    return None


def scrub(exc: BaseException, *, sql: str | None = None,
          connecting: bool = False, english: bool = True) -> str:
    """See `_scrub`; never raises, and never gives the raw text."""
    try:
        return _scrub(exc, sql=sql, connecting=connecting, english=english)
    except Exception:  # noqa: BLE001
        try:
            head = type(exc).__name__
            code = error_code(exc)
            head += f" [{code}]" if code else ""
        except Exception:  # noqa: BLE001
            head = "Error"
        return f"{head}: {SCRUB_FAILED}"


def _scrub(exc: BaseException, *, sql: str | None = None,
           connecting: bool = False, english: bool = True) -> str:
    """`<ErrorClass> [<SQLSTATE or code>]: <message without values>`.
    `sql`, the query that failed, lets a name it wrote stay in the message.
    `connecting`: the error came from opening a Postgres connection (see
    `scrub_text`). An error whose text someone wrote (RAISE EXCEPTION,
    SIGNAL, a trigger's RAISE(), DuckDB's error(), a login trigger's RAISE
    while connecting) is said in fixed words. `english=False` (a Postgres
    server whose `lc_messages` isn't English, see `english_messages`): the
    class and code, then `OTHER_LANGUAGE_TEXT`."""
    head = type(exc).__name__
    code = error_code(exc)
    if code:
        head += f" [{code}]"
    if not english and not _is_mysql(exc):
        return f"{head}: {OTHER_LANGUAGE_TEXT}"
    if _is_mysql(exc):
        # PyMySQL's str() is the (number, message) tuple: use the message.
        args = getattr(exc, "args", ())
        msg = args[1] if len(args) > 1 and isinstance(args[1], str) else (
            args[0] if len(args) == 1 and isinstance(args[0], str) else "")
        body = _MYSQL_USER_TEXT.get(code or "") or _scrub_text(msg, mysql=True,
                                                               sql=sql)
        return f"{head}: {body}" if body else head
    # psycopg's primary message has no DETAIL, HINT, CONTEXT or LINE parts.
    primary = getattr(getattr(exc, "diag", None), "message_primary", None)
    message = primary if isinstance(primary, str) and not connecting else str(exc)
    body = _user_raised(exc, code, connecting) or _scrub_text(
        message, sql=sql, connecting=connecting)
    return f"{head}: {body}" if body else head
