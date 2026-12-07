# Task scope by connector

Set scope when creating a task. A source task answers for the whole publication. An item task answers for one file, partition, detail record, or discovery query. The queue keeps the first scope assigned to a task, including across retries. Plans default to source scope. Plans that enumerate independent items set item scope explicitly.

| Producer | Source tasks | Item tasks |
|---|---|---|
| `pdf_listing` | First `page` at the configured listing URL | Each `file`, continuation `page`, and `invalid_link` for a malformed report or continuation |
| `html_table` | First `page` | Each continuation `page` |
| `directory_index` | Root `directory` | Each nested `directory` and each `file` |
| `bulk_file` | Directly declared single `file`, or the `files` plan for a multi-file publication | Each `file` child of a multi-file plan |
| `ckan` | Dataset `package` | Each downloadable `resource` and each `invalid_resource` in a mixed package |
| `socrata` | Initial dated `window`, whole `snapshot` and `reconcile` control totals | Undated slice, split date windows, counted exports and row-ID partitions |
| `arcgis` | Initial dated `window`, whole `snapshot` and `reconcile` control totals | Undated slice and its partitions, split date windows and object-ID ranges |
| `accela`, `energov`, `opengov` | None in the collection plan | Each module's monthly `window`, each smaller split `window`, and each `detail` record |
| [`etrakit`](etrakit.md) | None in the collection plan | Each daily issue-date `window`, permit `detail`, and attachment `file` |
| `mock` | Initial `window` over the configured range | Each split `window` |
| `finder-socrata-catalog`, `finder-arcgis-online`, `finder-arcgis-hub`, `finder-data-gov` | None | Each search, cursor continuation and `catalog_page_failure` for malformed catalog records |
| `finder-registry` | None | Each `registry_entry` and `issuer_search` |
| Discovery CLI and pending rediscovery | None | Every finder job for an issuer's loss episode |
| Verification | A probe owned directly by a collection source uses source scope | The CLI and discovery finders schedule each candidate's `verify` under the shared `discovery-verify` source |

Socrata keeps the root count as the expected total. A paginated export can split into two nonoverlapping date windows. For an indivisible day or an exactly full page, one export item retains the count and validates the entire ordered response, including the final short or empty page. ArcGIS splits multi-page layer reads into disjoint object-ID ranges using the layer's validated ID inventory. Tier 1 compares the children's counts with the original count. Each vendor module window validates its pages and count together inside its item task.

A dead item retains its original failure for coverage review. Ten consecutive terminal item failures of the same kind stop the source. See [project §9.3](../../PROJECT.md#93-what-the-framework-does-with-each-outcome) for the queue policy.

## Platforms awaiting a collection path

The platform registry uses `kind: vendor_review` to record access findings for platforms without a runnable connector. These entries have no staging receipts. Agency links can still identify a discovery candidate for review. [iWorQ](iworq.md) · [Citizenserve](citizenserve.md) · [MyGovernmentOnline](mygovernmentonline.md) · [BS&A Online](bsaonline.md)
