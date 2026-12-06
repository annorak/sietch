# Fetches and spending

## Sub-features

Check offline fixtures, imports, raw response bytes, staged provenance, request and dollar caps, and robots policy.

## How to get to it (user POV)

Run `uv run --offline --no-sync python tests/verify_finder.py F2` from the repository root. Substitute a registered provider name for a single catalog, or `F1` for the reviewed registry.

## Driving it with pytest

The catalog fixtures drive the registered finder's plan and run methods against in-process HTTP. The Fetcher must write the exact response bytes under their SHA-256 key before staging the matching fetch record. A second catalog page exercises each budget. Check the number of requests sent, the stored spending, the capped outcome and its reason. PostgreSQL owns the allowance across tasks.

## Gotchas

F1 reads reviewed declarations locally. Its zero-budget run must finish with zero sends and zero staged records. Its crawl policy is exercised separately with a disallowed URL. F2 catalogs use the published-data policy and cost zero dollars by default. The dollar-cap check prices a fixture send so the next request exceeds the remaining allowance.
