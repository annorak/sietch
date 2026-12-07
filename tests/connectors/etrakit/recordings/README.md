# eTRAKiT fixture provenance

Recorded December 7, 2026 with the project Fetcher in crawl mode using the default Postgres host budget. Each search started on the issuer's landing page, followed its public search link, and posted the issue date with fresh Web Forms state. The native Excel action returned UTF-8 CSV.

| Public search | Issue date | Portal count | Exported rows | SHA-256 of the original export |
| --- | --- | ---: | ---: | --- |
| [Bal Harbour Village](https://balh-trk.aspgov.com/eTRAKiT/Search/permit.aspx) | 2025-11-17 | 3 | 3 | `e3bda5947771c055c402ff34cad8f70db1825c1578536f27dacb34bac9924361` |
| [Village of Pinecrest](https://pine-trk.aspgov.com/eTRAKiT/Search/permit.aspx) | 2025-11-17 | 19 | 19 | `934557660d30d681e21f18bec8e80b2219cbeea8362be4c233f2d9ef7e3217ed` |

The HTML retains the native form action, control names, selected values, count label, grid headers and visible rows. The CSV retains the full column order, row count, issue dates and permit categories. Each row uses a fictitious permit number, record ID, parcel, address and contractor. Recorded excerpts omit unrelated scripts, accounts and personal details. Hidden state values and attachment keys are synthetic. The fixture hashes differ from the original downloads.

Bal Harbour's November 16 empty result is in `balharbour/zero.html`. The detail excerpts retain only the permit identity, issue date and attachment structure used for validation. Other structural excerpts cover Morgan Hill's lookup-only search and the Modesto and El Dorado login pages. The error tests inject their HTTP failures. Staging receipts come from a separate run.
