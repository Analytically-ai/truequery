"""Make the fixtures' target/manifest.json again with a real `dbt parse`.

Not run by the tests (they need no dbt). Run it by hand when a fixture's
project changes, with dbt-core and dbt-duckdb in another venv:

    python tests/fixtures/dbt_manifest/make_manifests.py --dbt /path/to/venv/bin/dbt

Last made with dbt-core 1.12.8 and dbt-duckdb 1.12.0. The older manifests
in `old/` (`planted` parsed by older dbt, its YAML in the pre-1.8 spelling)
come from `--legacy v9=<dbt 1.5> --legacy v10=<dbt 1.6> --legacy v11=<dbt
1.7>`: last made with dbt-core 1.5.12, 1.6.19 and 1.7.20 (dbt-duckdb 1.5.2,
1.6.2, 1.7.5).

Each project is copied to a temporary folder and parsed there with a
throwaway DuckDB profile, so nothing is written next to the fixture but
its manifest. `planted`'s schema YAML lives here, not in the fixture: the
manifest is the only place its tests exist, so a test that passes on the
fixture passes because of the manifest. The manifest is trimmed to what
the reader uses (metadata, nodes, sources, disabled, unit_tests), and the
temporary folder's path is replaced by `<project>`.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
KEEP = ("metadata", "nodes", "sources", "disabled", "unit_tests")

PLANTED_YAML = """\
version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
      - name: status
        data_tests:
          - accepted_values:
              arguments:
                values: ['placed', 'completed', 'returned']
  - name: order_items
    columns:
      - name: item_id
        data_tests: [unique, not_null]
      - name: order_id
        data_tests:
          - relationships:
              arguments:
                to: ref('orders')
                field: order_id
"""

# The same tests as dbt before 1.8 spells them.
LEGACY_YAML = """\
version: 2
seeds:
  - name: orders
    columns:
      - name: order_id
        tests: [unique, not_null]
      - name: status
        tests:
          - accepted_values:
              values: ['placed', 'completed', 'returned']
  - name: order_items
    columns:
      - name: item_id
        tests: [unique, not_null]
      - name: order_id
        tests:
          - relationships:
              to: ref('orders')
              field: order_id
"""

PROFILE = """\
{name}:
  target: dev
  outputs:
    dev: {{type: duckdb, path: "{path}", threads: 1}}
"""


def make(name: str, dbt: str, out: str | None = None, legacy: bool = False) -> None:
    src = os.path.join(HERE, name)
    with tempfile.TemporaryDirectory() as tmp:
        project = os.path.join(tmp, "project")
        shutil.copytree(src, project, ignore=shutil.ignore_patterns(
            "target", "dbt_packages", "data", "DATA.md"))
        if name == "planted":
            with open(os.path.join(project, "models", "schema.yml"), "w",
                      encoding="utf-8") as fh:
                fh.write(LEGACY_YAML if legacy else PLANTED_YAML)
        with open(os.path.join(tmp, "profiles.yml"), "w", encoding="utf-8") as fh:
            fh.write(PROFILE.format(name=name, path=os.path.join(
                tmp, f"{name}.duckdb")))
        env = {**os.environ, "DBT_PROFILES_DIR": tmp,
               "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
        if os.path.exists(os.path.join(project, "packages.yml")):
            subprocess.run([dbt, "deps"], cwd=project, env=env, check=True)
        subprocess.run([dbt, "parse"], cwd=project, env=env, check=True)
        with open(os.path.join(project, "target", "manifest.json"),
                  encoding="utf-8") as fh:
            doc = json.load(fh)
    doc = {k: doc[k] for k in KEEP if k in doc}
    for k in ("invocation_id", "generated_at", "invocation_started_at",
              "run_started_at", "project_id"):
        doc["metadata"].pop(k, None)
    text = json.dumps(doc, indent=1, sort_keys=True)
    for path in (os.path.realpath(project), project):
        text = text.replace(json.dumps(path)[1:-1], "<project>")
    out = out or os.path.join(src, "target", "manifest.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print(f"{os.path.relpath(out, HERE)}: {len(text):,} characters")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dbt", required=True, help="the dbt executable")
    ap.add_argument("--legacy", action="append", default=[], metavar="vN=DBT",
                    help="also parse `planted` with an older dbt into old/vN.json")
    ap.add_argument("names", nargs="*", default=["planted", "kinds"])
    args = ap.parse_args()
    for name in args.names:
        make(name, os.path.abspath(args.dbt))
    for spec in args.legacy:
        version, _, dbt = spec.partition("=")
        make("planted", os.path.abspath(dbt),
             os.path.join(HERE, "old", f"{version}.json"), legacy=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
