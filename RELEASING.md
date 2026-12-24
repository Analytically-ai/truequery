# Releasing TrueQuery

A release is a version bump that every installed copy can see. Claude
Code only delivers a plugin update when `plugin.json`'s `version`
changes. The hook shim runs the checker whose version matches the plugin,
so the engine version has to change in step.

Work lands on `next`; `main` holds released code only (see
[`CONTRIBUTING.md`](CONTRIBUTING.md)). A release is two pull requests: a
release PR into `next`, then `next` into `main`.

1. **Pick the version** ([semver](https://semver.org/)): patch for fixes,
   minor for new checks or commands, major for anything that changes rule
   IDs, output formats or exit codes. A beta uses the PEP 440 form
   (`0.3.0b1`) in both places (step 2); `pip` and `uvx` skip it unless it's
   pinned, so its notes pin it.
2. **Bump it in two places** (`tests/test_plugin.py` fails if they and
   `plugin.json` disagree):
   - `plugin/engine/pyproject.toml` (`version`)
   - `plugin/engine/src/truequery/__init__.py` (`__version__`)

   Never edit `plugin/.claude-plugin/plugin.json` by hand:
   `tools/build_packages.py` writes it, with every agent's package. Don't
   add a `version` to the marketplace entry in
   `.claude-plugin/marketplace.json`: `plugin.json` wins silently.
3. **Regenerate, build the packages, and test, in this order:**
   ```bash
   .venv/bin/python tools/generate_registry.py
   .venv/bin/python tools/generate_skill.py
   .venv/bin/python tools/build_packages.py
   .venv/bin/python tools/build_packages.py --check
   .venv/bin/python -m pytest
   ```
   Commit everything they change (`plugin.json`, the skill, `packages/`).
4. **Write the change** in `CHANGELOG.md`: what users will notice, with
   any new findings called out (a new check makes clean code red). Give
   the heading the release date, never "(unreleased)", before tagging.
5. **Merge the release PR into `next`, then open a PR from `next` into
   `main` and merge it with "Create a merge commit"** (the `main` ruleset
   allows only that, so the two branches never diverge). Then create the
   GitHub Release `vX.Y.Z` on that merge commit (`--prerelease` for a
   beta). CI must pass on all three platforms first. Publishing the GitHub Release publishes
   the checker to PyPI: the `publish` workflow builds the sdist and wheel
   from `plugin/engine`, fails if the release tag doesn't match the package
   version, and uploads with trusted publishing (no tokens). There is
   nothing else to do for PyPI.
6. **Check an update end to end:** in a project with the previous version
   installed, run `claude plugin update truequery@analytically`, then
   `/reload-plugins`, edit a SQL file, and confirm no "checker is …
   but the plugin is …" notice appears.
