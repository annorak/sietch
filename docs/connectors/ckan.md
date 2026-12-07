# CKAN

The `published_data` policy covers the Action API, DataStore queries, and downloads advertised in a package’s resource list. [CKAN API guide](https://docs.ckan.org/en/latest/api/index.html) and [DataStore API](https://docs.ckan.org/en/latest/maintaining/datastore.html)

Set `base_url` to the CKAN installation and `dataset_id` to the package name or
UUID. The probe accepts a dataset URL or a `package_show` URL. It can confirm
record-level access from a public sample when the package identifies one active
DataStore resource. File-only packages require review of the published records.

Version 2026.12.7.1 reads `package_show`, checks package identity, and creates one
download task per resource. Each task carries the resource ID, URL, format,
DataStore availability, and declared size. A retry uses those saved values.
In a mixed package, missing URLs, duplicate IDs and unsupported formats create
failed items that identify the package task, resource position and reason.
Resources with valid, unique descriptors still download. A package with no usable
resources, a mismatched identity or a contradictory resource count fails at the
package level. The Fetcher budgets each request against the destination host,
including redirects.

Supported files are CSV, ZIP, XLS, XLSX, PDF, and JSON arrays of record objects.
For a DataStore-backed CSV or JSON resource, the worker requests a fresh total
with `datastore_search(resource_id=..., limit=0)` and compares it to the rows in
the downloaded file. The worker requires an exact total and rejects estimates.
Counted CSVs require a UTF-8 header and consistent widths. JSON validation streams the record array and counts its objects. Each resource task has a six-hour claim budget.
A mismatch returns `RETRY` with both counts. Permit counts remain unknown for
opaque resources. A declared byte-size mismatch also prevents completion.

Downloads preserve complete files. Use a dated release or other publisher
evidence to establish coverage through `BACKFILL_AS_OF`.

Run `uv run --locked python tests/verify_connector.py ckan` offline.
