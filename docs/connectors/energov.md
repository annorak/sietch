# EnerGov CSS

Version 4 drives the anonymous CSS JSON API advertised by
`globals.webApiBaseUrl`. The probe starts with HTTP. An EnerGov shell with
a script on the portal host and missing API configuration can request browser hydration.
The probe accepts a configured public shell that also displays a staff sign-in widget.
Unknown layouts remain unverified. No API endpoint is inferred from a hostname.
An explicit authentication-required flag blocks access before API discovery or browser fallback.

The observed export action creates CSV in the browser from JSON search results, so the connector archives the paged JSON responses.

The probe selects the active public tenant matching the shell's advertised
`globals.tenantUrl`. When the shell omits that route, the list must contain
exactly one active tenant. Tenant ID, name, route, and culture
become request-specific search headers. Nonempty password or secret fields cause
validation to fail before the response can be archived. The public tenant's
friendly name supplies issuer evidence.

The recorded public client's request interceptor attaches tenant headers to every
API request. Once a tenant is verified, the adapter sends those public headers on
criteria, secondary-metadata, detail GETs, and search POSTs. The Fetcher validates
and archives the headers used, and replay matches the same tenant context.
Richmond's criteria endpoint also worked without headers, but other deployments
can require explicit tenancy. Detail response identity and dates must still match
the requested record and window.

`SearchFilters` and `CaseTypes` from public secondary metadata establish enabled
modules and permit-type evidence. Supported modules are `permit`, using issue
dates, and `plan`, using application dates. Each advertised module must pass a
public search. The oldest-first query uses one row, the module's date sort, no
lower date bound, and the configured `BACKFILL_AS_OF` as the upper bound. The probe
records `module_earliest` and `module_reported_total` independently for each module.
`module_counts_as_of` records the cutoff used for those counts.
These are the oldest published records, not proof of complete issuer history.

A source contains `api_url`, `tenant_headers`, `modules`, `max_results`, and
`page_size`. `modules` accepts a dictionary keyed by module name or a list of
names. Optional `module_earliest` values override `source.date_from` for planning.
Missing history evidence prevents planning. Monthly task windows carry `module`
and end at `BACKFILL_AS_OF`, clipped to `source.date_to`. All modules keep the same
source host and its global request budget.

A module proven to contain zero records through the current cutoff creates no
historical windows and needs no invented earliest date. Planning requires a fresh
probe when the zero-total evidence has a missing or different cutoff. Tier 1
waives empty-module windows only for matching current-cutoff evidence. Missing or
stale evidence remains unresolved, and saved records that contradict a zero total
fail the check. Monthly anomaly checks evaluate each module independently.

The default task result cap is 10,000, and page size is 1–100. Every task reads
current public criteria defaults. Advanced permit search uses module 2 and plan
search uses module 3. Both top-level and module criteria carry paging and sort
fields. Unused type and status filters use the UI's `none` values. Dates use
`MM/DD/YYYY`. Global search mode 1 ignores advanced date filters and is unsupported.

The shared helper splits windows above the configured cap. The first page supplies
the count and records. Later pages must retain the same count and page count.
The connector validates integer counts, page arithmetic, unique `CaseId` values,
module identity, dates inside the requested window, and exact saved totals.
Optional descriptions and addresses do not trigger detail requests.

Missing record numbers or dates create separate `detail` tasks. A missing date can
be counted provisionally only inside a single-month window. The detail task must
confirm the ID, record number, and date before source sign-off. Detail tasks do not
emit saved counts or month counts, so coverage does not count records twice.
Public detail routes are `/energov/permits/{id}` and `/energov/plans/{id}`, matching
the recorded application's `getById` methods. Every request uses the Fetcher and
retains original response bytes and task provenance.

## Recorded evidence

On December 2, 2026, the temporary recorder queried Richmond's public CSS API
through the Postgres host budget and robots checks. The June 3–4, 2024 permit
window reported 121 records across two pages. All 121 IDs were unique, and every
issue date fell inside the window. The same plan window reported 204 records
across three pages. All 204 IDs were unique, and every application date fell
inside the window. Module identity matched on every record.

The public metadata advertised both module filters. Permit setup contained 57
permit types. Queries without a lower date bound found April 4, 1920 as the oldest
published permit issue date and January 1, 1901 as the oldest published plan
application date. Counts through the configured cutoff were 511,741 permits and
229,418 plans.

The offline suites contain synthetic fixtures and sanitized response recordings
under `tests/connectors/energov/recordings`. Recorded tests retain page totals,
dates, and row order while replacing identifying record values. Publisher terms
remain pending review. Changes to portal records during pagination prevent
completion when counts disagree.

Run `uv run python tests/verify_connector.py energov` offline.
