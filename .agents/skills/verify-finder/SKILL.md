---
name: verify-finder
description: Verify a US permit discovery finder by name, or check F1 or every F2 catalog. Run offline fixture, spending, matching, robots and candidate persistence checks before finder review.
---

# Verify a finder

## Launch

Run from the repository root with the locked Python 3.12 development environment. If the environment is missing, provision it with `uv sync --locked`. Start the local PostgreSQL test service with `docker compose up -d --wait postgres` if needed. Each database test creates its own temporary database on the repository's loopback PostgreSQL instance.

## Doctor

Run `docker compose exec -T postgres pg_isready -U permits -d postgres`, then `uv run --offline --no-sync python tests/verify_finder.py --help`. PostgreSQL must accept connections on 127.0.0.1:5432 and the local permits role must be able to create databases.

## Drive

```sh
uv run --offline --no-sync python tests/verify_finder.py F1
uv run --offline --no-sync python tests/verify_finder.py F2
uv run --offline --no-sync python tests/verify_finder.py finder-data-gov
```

F1 selects `finder-registry`. F2 checks `finder-socrata-catalog`, `finder-arcgis-online`, `finder-arcgis-hub` and `finder-data-gov` individually. A failure in any selected finder makes the command exit nonzero. See the [feature map](features/README.md) for what each check exercises.

## Evidence

Keep the command, combined output and exit code together. This example runs F2 in a fresh process and preserves its exit status.

```sh
finder=F2
proof=$(mktemp -d "${TMPDIR:-/tmp}/verify-finder.XXXXXX")
printf '%s\n' "uv run --offline --no-sync python tests/verify_finder.py $finder" > "$proof/command"
verify_exit=0
uv run --offline --no-sync python tests/verify_finder.py "$finder" > "$proof/report" 2>&1 || verify_exit=$?
printf '%s\n' "$verify_exit" > "$proof/exit-code"
cat "$proof/report"
printf 'Evidence in %s\n' "$proof"
(exit "$verify_exit")
```

Record the failing row and its pytest diagnostic. Matching reports issuer and platform precision, recall and counts on labeled synthetic metadata. Each precision must reach 0.90. Recall is reported without a cutoff. These measurements describe the fixture corpus.

## Cleanup

The process closes the fixture transports. Each database fixture drops only its own database. Keep the evidence directory. Stop the PostgreSQL Compose service only if you started it for this verification and no other work uses it.

## Helpers

`tests/verify_finder.py` selects and runs the checks. `tests/finder_checks.py` drives finder plans and inspects Fetcher and database effects. `tests/finder_matching.py` scores each catalog's public response shape or the registry's declarations against `tests/fixtures/discovery/matching.psv`. To extend coverage, add independent labels and keep at least 50 distinct hit IDs per finder.
