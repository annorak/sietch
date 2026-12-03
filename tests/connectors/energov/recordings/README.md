Richmond's anonymous Citizen Self Service permit search reported 121 permits issued June 3 through June 4, 2024. The two response excerpts retain all 121 issue dates, page totals, and row order. Record IDs, numbers, addresses, types, and statuses have fixture values. The shell and tenant excerpts contain the public search settings. The issuing portal uses month/day/year in its advanced search request.

The secondary metadata excerpt retains the seven public filter choices and one permit and plan type. Separate oldest-first responses retain the oldest permit issue date (April 4, 1920), the oldest plan application date (January 1, 1901) and the reported totals through the November 30, 2026 cutoff. Each query left its lower date bound open.

Miami-Dade returned HTTP 403 with a challenge page. The excerpt retains the title. Collection stopped at that response. Both portals were sampled on December 2, 2026 with the Postgres host gate at one request per second.

- [Richmond Citizen Self Service](https://energov.richmondgov.com/EnerGov_Prod/selfservice/)
- [Miami-Dade Citizen Self Service](https://energov.miamidade.gov/EnerGov_Prod/SelfService/)

Charleston County's anonymous permit search reported 231 permits issued June 3
through June 4, 2024, across pages of 100, 100 and 31 records. The recording was
extracted from local live smoke task 4 on December 2, 2026 (December 3 UTC), using
the registered connector, normal Fetcher, Postgres host gate at one request per
second, and local immutable RawStore plus fetch_staging. Stored-byte replay
matched 231 saved records to the independent portal count. This was local live
validation, not staging acceptance.

`charleston-window.json` retains the observed API URL, a minimal search-criteria
excerpt, success flags, all page totals, row order, module IDs and issue dates. Record IDs and
numbers are invented. A strict field allowlist excludes addresses, contacts,
other record fields, tenant identifiers, headers, cookies and session values.
The offline test supplies invented tenant header values; tenant bootstrap is
covered by the Richmond probe recording. The three-page response uses the same envelope as
Richmond and exercises continuation beyond the second page.

- [Charleston County Citizen Self Service](https://eplweb.charlestoncounty.gov/energov_prod/selfservice)
- [County guide documenting anonymous permit search](https://www.charlestoncounty.gov/departments/building-inspection-services/files/CSS-QRG.pdf)
