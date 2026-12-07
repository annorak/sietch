# Bulk files

The `published_data` policy covers direct downloads that the publisher documents. Each reviewed source links its own download documentation in `bulk_review.evidence_url`. For example, the EPA documents the files, selection criteria, and columns in its NPDES distribution. [EPA ICIS-NPDES download guide](https://echo.epa.gov/tools/data-downloads/icis-npdes-download-summary)

Version 3 of `bulk_file` adds reviewed direct PDF downloads to the CSV, ZIP, XLS
and XLSX formats supported by version 2. Configure
`{"url": "https://files.example.gov/permits.zip"}`. Set `format` for an
extensionless URL. A source with several files can supply `urls` in place of
`url`. The planner freezes this list and the worker creates one task per URL.

For a signed permit or certification at a fixed PDF URL, use `format: pdf` with
the same reviewed publisher, scope and evidence fields described below. The
existing PDF signature and Fetcher access checks reject HTML error pages,
logins and CAPTCHA responses before storage. The whole PDF is archived; its
permit counts and historical completeness remain unknown. PDF URLs are not
added to the bulk discovery fingerprint. Use `pdf_listing` when collection
must follow links from an HTML publication page.

The Fetcher checks the file envelope, streams large bodies to disk, and stores
the decoded HTTP body unchanged. The connector keeps permit counts unknown.
Issue dates inside files and archives require separate coverage evidence.
Select a publisher's dated release when the cutoff requires a historical snapshot.
Discovery leaves direct files for publisher and record-schema review.

Apply `uv run alembic upgrade head` before running the worker. Migration
`0006_bulk_file_validators` keeps the last ETag and Last-Modified with the
original and final URLs. The validator write commits with the staging row after
the raw upload. On replay the worker sends the validators only to the same final
URL for the same source, format, and connector version. A conditional `304`
reuses the archived representation. A fresh `200` replaces the validators.
Older workers ignore the table. Dropping it makes the next fetch unconditional.

Run `uv run --locked python tests/verify_connector.py bulk_file` offline.

Reviewed declarations use the same `config` for F1 registry entries and
`permits sources add --platform bulk_file`. For example:

```yaml
format: zip
urls:
  - https://files.example.gov/permits-archive.zip
  - https://files.example.gov/permits-supplement.zip
bulk_review:
  publisher: Example Department of Permits
  evidence_url: https://files.example.gov/archive-documentation
  scope: Permit records with permit IDs, issue dates and permit types.
  date_coverage: Complete issued permit register for the documented range.
  date_from: '2000-01-01'
  date_to: '2026-11-30'
```

The candidate URL must equal the first configured URL. Verification checks that
representative file through the Fetcher. Workers validate every remaining file
when they download it. The reviewed publisher must match the seeded issuer name.
The evidence URL documents the publisher and record schema or scope. An operator
can supply this metadata with `--publisher`, `--evidence-url` and `--record-scope`.
Each flag overrides its corresponding field in `config.bulk_review`. Supply
reviewed date bounds in the JSON config.
An unreviewed discovered URL or a legacy registry entry without this metadata
stays `needs_review` without downloading the body.

`date_coverage` is descriptive text. It does not establish machine-readable years.
Only supply `date_from` and `date_to` together when the evidence supports complete
record coverage for that interval. The range must include configured
`BACKFILL_AS_OF`. Choose the publisher's appropriate dated release for the cutoff.
Verification returns the reviewed start as `earliest_date`; persistence uses
`BACKFILL_AS_OF` as the source end. Envelope validation establishes a readable
file format, not historical completeness. The checked-in federal and California
examples leave these bounds unset because their earliest complete years remain
unverified. They can be archived, but cannot pass date-based completion checks
until reviewed bounds establish coverage.

The registry includes EPA ICIS-NPDES and all 14 FCC ULS complete license archives
listed on review. Application archives and daily deltas are separate products.
The California entry names a dated construction stormwater CSV from the state
catalog. Refresh its declaration if the published resource URL changes. State
and regional issuer cells require separate reviewed attribution.

To stop new downloads for an active source, run `permits sources pause <id>`.
Removing its YAML entry affects future discovery. Existing source rows, task
snapshots, and raw files persist. For an operator declaration marked
`needs_review` or `rejected`, repeat `sources add` with the corrected evidence
and run the discovery worker. Use `sources show <id>` to inspect the decision.
