# Conformance tooling

`validate.py` checks the repository's schemas, registry, fixture index, recipes,
ingredient-line expectations, unit-conversion vectors, and package archives. It
also performs semantic checks that JSON Schema cannot express.

`build_archive_fixtures.py` creates deterministic valid and hostile `.sref`
archives from readable staging material under `tests/packages/`, and the
`.srefbundle` archives under `tests/bundles/` from the packages it just built.

## Commands

From the repository root:

```sh
python3 -m pip install -r requirements-dev.txt
python3 conformance/validate.py
python3 conformance/build_archive_fixtures.py --check
```

### Pinned recipe-corpus loss audit

`validate_recipe_corpus.py` reads the generated coverage report and derived SREF
targets named in an external consumer manifest. See the
[conformance guide](../docs/conformance.md#external-corpus-loss-audit) for the
audit rules and invocation. `just check` tests the validator with synthetic
reports and temporary Git repositories.

Use `python3 conformance/build_archive_fixtures.py` only when intentionally
rebuilding committed package and bundle fixtures.

## Scope

The bundled validator verifies this repository and serves as readable reference
code. It does not grant conformance to another implementation. External readers
and writers MUST run applicable fixtures through their own public interfaces as
described in [`../docs/conformance.md`](../docs/conformance.md).
