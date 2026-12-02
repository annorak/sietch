# Connector checklist

Run the offline checks for one registered permit connector and identify the scenarios that need attention.

## Sub-features

- Fixture tests exercise the selected connector. Successful exports must agree with the portal's reported count. A truncated export must produce a retry.
- Portal cases cover DONE, RETRY on 429 and 503, SPLIT above the result cap, BLOCKED for a login page and a CAPTCHA, GONE on 404, and BROKEN for missing fields. The mock's HTML error page returns HTTP 200 and must produce RETRY.
- Generated slices check that SPLIT returns smaller, nonempty children covering the full parent exactly once.
- Static checks cover the registered interface, connector imports, platform fingerprint rule, and platform terms entry.

## How to get to it (user POV)

Invoke `$verify-connector mock` in Codex or run `uv run --locked python tests/verify_connector.py mock` from the repository root. Supply the requested platform name in place of `mock`.

## Driving it with pytest

Run the doctor command in [the skill](../SKILL.md) to confirm fixture collection. Run the verifier and retain its output and status. A green run has a PASS for every row and exits zero. For a red proof, use a disposable checkout, deliberately make the connector accept the HTTP 200 error page, and rerun the same command. Check that the fake-success row fails and the process exits nonzero.

## Gotchas

A skipped test or missing scenario leaves a gap in the proof. A terms entry records where a reviewer can find the platform's status. A person still has to review the terms.
