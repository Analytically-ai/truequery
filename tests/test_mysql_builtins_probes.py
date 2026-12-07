"""MySQL's built-in function list, checked against real servers.

tools/data/mysql-builtins/probe-<version>.tsv holds what MySQL 8.0.46,
8.4.13, 9.1.0 and 9.7.4 answered to `SELECT <NAME>()` for each name: 1582
(wrong argument count), 0 or 3566 means the server has the native
function, 1305 means it has no such function and 1123 that the name is a
loadable function. The gate must let every native name
through on that version (side-effect functions aside) and refuse every
name the server doesn't have, apart from the functions MySQL moved into
its own components (COMPONENT_FUNCTIONS: MD5, SHA and SHA1, allowed on
every version)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from truequery.adapters import mysql_builtins as B
from truequery.adapters.sql_gate import (_mysql_call_refusal, check_readonly,
                                         mysql_builtins_for)

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "tools" / "data" / "mysql-builtins"
SERVERS = ("8.0.46", "8.4.13", "9.1.0", "9.7.4")
# The gate's own list of functions with side effects or outside reads
# (sql_gate._FUNCS_MYSQL): native, but refused everywhere.
SIDE_EFFECTS = ("SLEEP", "BENCHMARK", "GET_LOCK", "RELEASE_LOCK",
                "RELEASE_ALL_LOCKS", "LOAD_FILE",
                "LAST_INSERT_ID", "MASTER_POS_WAIT", "SOURCE_POS_WAIT",
                "WAIT_FOR_EXECUTED_GTID_SET",
                "WAIT_UNTIL_SQL_THREAD_AFTER_GTIDS",
                "ASYNCHRONOUS_CONNECTION_FAILOVER_ADD_SOURCE",
                "ASYNCHRONOUS_CONNECTION_FAILOVER_RESET",
                "GROUP_REPLICATION_SET_AS_PRIMARY")
# Native on the server but refused on purpose: the 9.7 manual says
# VERSION_WITH_UPDATE came in 9.7.4, and the gate refuses it below that
# release on every series (8.4.13 has it; which 8.4 release added it isn't
# documented).
KNOWN_REFUSED = {("8.4.13", "VERSION_WITH_UPDATE")}


def _probe(version: str) -> dict[str, str]:
    out = {}
    for line in (DATA / f"probe-{version}.tsv").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, code = line.split("\t")
            out[name] = code
    return out


def _gate(name: str, version: str | None) -> str | None:
    """The gate's function-name check alone (the whole gate also parses
    the query, which needs each function's own arguments): None when it
    lets the call through, else the reason."""
    return _mysql_call_refusal(f"SELECT {name}() FROM t", version)


@pytest.mark.parametrize("version", ["8.0.46", "8.4.13", "9.1.0"])
@pytest.mark.parametrize("call", ["MD5('a')", "SHA1('a')", "SHA2('a', 256)",
                                  "INET6_ATON('::1')"])
def test_hashes_and_inet6_pass_on_8x_and_91(version, call):
    res = check_readonly(f"SELECT {call} FROM t", "mysql", server_version=version)
    assert res.ok, (version, call, res.reason)


HASHING = ("MD5", "SHA", "SHA1")


@pytest.mark.parametrize("version", ["8.0.46", "8.4.13", "9.1.0", "9.4.0",
                                     "9.6.0", "9.7.0", "9.7.4", "9.7.9",
                                     "10.0.0", "", "garbled", None])
@pytest.mark.parametrize("name", HASHING)
def test_legacy_hashing_functions_pass_everywhere(version, name):
    """MySQL 9.4.0 deprecated MD5() and SHA1(); 9.6.0 moved them (and SHA,
    SHA1's synonym) out of the server into the classic_hashing component
    ("Legacy Hashing Component"). The owner allowed them on every
    version, as component functions rather than probe results (the 9.7.4
    server answers 1305 without the component). From 9.6 a loadable
    function an administrator installs under the name would answer
    instead: an accepted trade-off, documented in docs/databases.md."""
    assert B.COMPONENT_FUNCTIONS[name] == "classic_hashing"
    assert name in mysql_builtins_for(version)
    res = check_readonly(f"SELECT {name}('a') AS h FROM t", "mysql",
                         server_version=version)
    assert res.ok, (version, name, res.reason)
    # any case passes; in backticks it is a stored or loadable function's
    # name, refused as for every other built-in
    assert check_readonly(f"SELECT {name.lower()}(c) FROM t", "mysql",
                          server_version=version).ok
    assert not check_readonly(f"SELECT `{name}`(c) FROM t", "mysql",
                              server_version=version).ok


@pytest.mark.parametrize("version", ["9.7.0", "9.7.4", "9.7.9"])
def test_97_keeps_sha2_and_inet6(version):
    """SHA2 and the INET6 functions are still native on 9.7 (the 9.7
    reference table leaves INET6_ATON out; its own page and the server
    have it)."""
    for call in ("SHA2('a', 256)", "INET6_ATON('::1')", "INET6_NTOA(x)",
                 "IS_IPV6(x)", "GTID_SUBTRACT('a', 'b')"):
        res = check_readonly(f"SELECT {call} FROM t", "mysql", server_version=version)
        assert res.ok, (version, call, res.reason)


@pytest.mark.parametrize("version", ["9.4.0", "9.7.4", None])
def test_side_effect_wrappers_around_hashes_still_refused(version):
    res = check_readonly("SELECT BENCHMARK(1, MD5('a')) FROM t", "mysql",
                         server_version=version)
    assert not res.ok and "has side effects" in res.reason, res.reason


def test_component_functions_are_only_the_legacy_hashes():
    """The component list is a decision, kept short: nothing else the
    9.7.4 server answered 1305 rides along with it."""
    assert set(B.COMPONENT_FUNCTIONS) == set(HASHING)
    assert set(B.COMPONENT_FUNCTIONS.values()) == {"classic_hashing"}


@pytest.mark.parametrize("version", SERVERS)
def test_every_native_name_passes_on_its_server(version):
    """Regression: every name the server answered as native (1582 or a
    result) passes the gate on that version, unless it has side effects."""
    codes = _probe(version)
    native = sorted(n for n, c in codes.items() if c in ("0", "1582", "3566"))
    assert len(native) > 250
    refused = []
    for name in native:
        if (version, name) in KNOWN_REFUSED:
            assert name not in mysql_builtins_for(version)
            continue
        assert name in mysql_builtins_for(version), (version, name)
        why = _gate(name, version)
        if why is not None and "has side effects" not in why:
            refused.append((name, why))
    assert not refused, refused


@pytest.mark.parametrize("version", SERVERS)
def test_names_the_server_lacks_are_refused(version):
    """A name the server says doesn't exist (1305), or answers as a
    loadable function (1123), is no built-in there, whatever a manual
    says: on that server it could only be a stored or loadable function.
    The component functions (MD5, SHA, SHA1, 1305 on 9.7.4) are the one
    exception, by decision."""
    codes = _probe(version)
    absent = sorted(n for n, c in codes.items() if c in ("1305", "1123")
                    and n not in B.COMPONENT_FUNCTIONS)
    assert absent
    builtins = mysql_builtins_for(version)
    for name in absent:
        assert name not in builtins, (version, name)
        assert _gate(name, version) is not None, (version, name)


@pytest.mark.parametrize("version", ["8.0.46", "8.0.0", "8.4.0", "8.4.13", "8.2.0"])
def test_vector_functions_refused_on_8x(version):
    for name in ("VECTOR_DIM", "STRING_TO_VECTOR", "VECTOR_TO_STRING"):
        assert name not in mysql_builtins_for(version)
        assert _gate(name, version) is not None, (version, name)


def test_heatwave_and_plugin_names_are_no_builtins():
    """DISTANCE is only in MySQL HeatWave on OCI and MySQL AI (the 9.7
    manual's vector functions page; not in Community or Commercial); the
    group_replication_* functions come with the group replication plugin.
    None of the probed servers has them, so they're refused everywhere,
    even before connecting."""
    assert "DISTANCE" not in B.BUILTIN_FUNCTIONS
    for version in (None, "", *SERVERS, "9.4.0", "10.0.0"):
        res = check_readonly("SELECT DISTANCE(a, b) FROM t", "mysql",
                             server_version=version)
        assert not res.ok, version
    assert not any(n.startswith("GROUP_REPLICATION_") for n in B.BUILTIN_FUNCTIONS)


@pytest.mark.parametrize("version", [None, "", "8.0.46", "8.4.13", "9.0.1", "9.1.0",
                                     "9.4.0", "9.7.4", "10.0.0", "garbled"])
@pytest.mark.parametrize("name", SIDE_EFFECTS)
def test_side_effect_functions_refused_everywhere(version, name):
    res = check_readonly(f"SELECT {name}(1) FROM t", "mysql", server_version=version)
    assert not res.ok, (version, name)
    assert "has side effects" in res.reason, (version, name, res.reason)


def test_series_cover_the_servers():
    """9.1 is its own series now, so 9.0 to 9.6 servers aren't limited to
    the overlap of 8.4 and 9.7."""
    assert set(B.NOT_BUILTIN_IN) == {"8.0", "8.4", "9.1", "9.7"}
    nine_one = mysql_builtins_for("9.1.0")
    assert {"MD5", "SHA1", "INET6_ATON", "VECTOR_DIM"} <= nine_one
    # 9.2 to 9.6: what 9.1 and 9.7 both have, the legacy hashes included
    assert mysql_builtins_for("9.5.0") == nine_one & mysql_builtins_for("9.7.0")
    assert {"MD5", "SHA", "SHA1"} <= mysql_builtins_for("9.5.0")


def test_generated_list_matches_its_inputs():
    """tools/mysql_builtins.py --check: the module is what the committed
    manual name lists and server probes give (offline)."""
    proc = subprocess.run(
        [sys.executable, "-I", "tools/mysql_builtins.py", "--check"],
        capture_output=True, text=True, cwd=REPO,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
