---
name: verify-connector
description: Verify a US permit connector by platform name. Run its offline fixture suite and the automated checks from PROJECT.md Appendix B.1 before connector review.
---

# Verify a connector

## Launch

From the repository root, run `uv sync --locked` with Python 3.12. The fixture suite starts the mock portal in process. It needs no listening port, credentials, database, or bucket.

## Doctor

For `mock`, run `uv run --locked --no-sync python -m pytest --collect-only -q tests/mockportal/test_connector.py`. Check that pytest lists tests and exits zero. For another platform, use its directory under `tests/connectors/`.

## Drive

Run `uv run --locked python tests/verify_connector.py mock`. Replace `mock` with the requested registry name. Read the [feature map](features/README.md) for expected outcomes. A failed row makes the command exit nonzero.

## Evidence

To retain the command, combined output, and exit code, run the following from the repository root.

```sh
platform=mock
proof=$(mktemp -d "${TMPDIR:-/tmp}/verify-connector.XXXXXX")
printf 'uv run --locked python tests/verify_connector.py %s\n' "$platform" > "$proof/command"
result=0
uv run --locked python tests/verify_connector.py "$platform" > "$proof/report" 2>&1 || result=$?
printf '%s\n' "$result" > "$proof/exit-code"
cat "$proof/report"
printf 'Evidence in %s\n' "$proof"
(exit "$result")
```

Report the platform, exit code, and failing rows. Preserve pytest's failure output alongside the table. Live smoke tests on three staging sources, terms review, and code review remain manual.

## Cleanup

The fixture closes the Fetcher and mock HTTP transport at teardown. Separate runs have their own portal records and fault counters. Keep the evidence directory after the process exits.

## Helpers

`tests/verify_connector.py` runs the selected suite once and reports its checks. The mock suite lives in `tests/mockportal/test_connector.py`. Put another platform's offline fixtures under `tests/connectors/<platform>/`. Drive the registered connector against fixture responses in its platform's wire format. Use the real Fetcher with in-process HTTP and observe raw and staging calls at the storage boundary.

Label each test or parameter case with `pytest.mark.connector_check(key)` for the requirement it proves. The keys are `done`, `rate_limit`, `unavailable`, `split`, `login`, `captcha`, `gone`, `missing_fields`, `fake_success`, `split_coverage`, and `counts`. Keep live tests out of the offline suite.

Key both YAML files by platform. A fingerprint rule supplies a `url_pattern` or `page_marker`. The terms entry supplies a `status`. The import check applies the repository's direct-import rules to the registered implementation.
