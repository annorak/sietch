# Bulk files

Version 1 of `bulk_file` archives a fixed CSV, ZIP, XLS or XLSX download as published. Configure
`{"url": "https://files.example.gov/permits.zip"}`. Set `format` for an
extensionless URL. A source with several files can supply `urls` in place of
`url`. The planner freezes this list and the worker creates one task per URL.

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
