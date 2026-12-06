# Matching and candidate identity

## Sub-features

Measure issuer and platform predictions separately, and check which observations survive repeated insertion into PostgreSQL.

## How to get to it (user POV)

Run `uv run --offline --no-sync python tests/verify_finder.py F1` for publisher declarations. Select `F2` or a catalog name to evaluate inferred matches.

## Driving it with pytest

The scoring helper passes each labeled hit through the finder and compares its returned labels with the fixture answers. A wrong nonempty prediction counts as a false positive. A missing expected label counts as a false negative. One wrong substitution counts in both. Check the printed precision and recall for each field and provider.

The persistence check replays observations against the migrated database. Check that identical issuer and URL pairs coalesce, two publishers can share a URL, and two different URLs for the same issuer survive.

## Gotchas

Registry labels identify the publisher even when a different issuer receives service. Catalogs can abstain on ambiguous publishers or unknown platforms. Repeated observations with a null issuer must also coalesce.
