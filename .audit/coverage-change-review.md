# Coverage change review

The review covers `989da46..63ec636` and the working-tree corrections. The 18-commit range changed 447 files. The review followed each failure through its connector or finder, queue disposition, coverage evidence and operator recovery. The fixture probes use synthetic responses. The queue and exit tests use local PostgreSQL and MinIO.

## Reproduced findings

| Finding | Behavior before the fix | Regression or evidence |
|---|---|---|
| A large Socrata snapshot ran in one task | Five rows with a two-row cap returned `DONE` with every ID retained by the root. The root now splits before export. | `tests/connectors/socrata/test_socrata.py::test_large_snapshot_splits_before_export` |
| A null-date slice failure cancelled independent dated work | The real queue marked a Socrata or ArcGIS source broken and cancelled its pending window. The planner and recovery now give the undated slice item scope. Migration 0023 corrects open tasks and leaves terminal history intact. | `tests/test_counted_scope.py` covers new claims, legacy retry/reopen, upgrade and downgrade. |
| The public staging smoke harness could no longer run a dated plan | Its single-root unpack raised `ValueError` for dated Socrata and ArcGIS plans. A Socrata export also lost its expected count and task scope. The harness now selects the sample download and propagates each child's metadata. | `tests/connectors/test_public_smoke_harness.py` exercises real dated and snapshot plans against synthetic portal responses. |
| Listing filters lost their exclusion counts | The directory and PDF connectors returned no reconciliation data. Tier 1 could not distinguish the reasons links were skipped. Version 4 persists and aggregates these counts. | `test_skipped_directory_links_are_counted_by_reason`, `test_skipped_pdf_links_are_counted_by_reason`, `test_listing_completion_persists_link_exclusions` |
| One malformed PDF link prevented valid reports from being queued | A blank report href or unusable next-page link raised a page-level shape error. The connector now schedules the valid files and records the gap as a failed item. | `test_malformed_report_preserves_valid_sibling_and_missing_item`, `test_malformed_next_link_preserves_valid_reports`, `test_malformed_pdf_item_keeps_cell_partial` |
| A bad CKAN descriptor rejected an otherwise usable package | An unsupported format, malformed URL or repeated ID stopped unrelated downloads. A mixed package now schedules the unambiguous resources and records each bad descriptor as an item with a position in the archive. | `tests/connectors/ckan/test_connector.py::test_malformed_resource_retains_usable_siblings` |
| One malformed F2 catalog entry prevented valid candidates and pagination | Each of the four adapters dropped valid rows on a mixed page. Data.gov also lost distributions surrounding a malformed one. Valid candidates and continuations now proceed. A separate failed item holds the positions and reason for review against the archived parent. | `test_malformed_catalog_row_preserves_valid_rows_and_pagination`, `test_data_gov_preserves_valid_distributions_around_malformed_entry`, `test_all_malformed_final_page_requires_review` |
| Source loss closed a blocked cell's search at F1 | A real loss episode admitted the cell, then closed it before F2. It can now seek an alternative through F5 while retaining its access finding and records request. Ordinary discovery still closes when a cell becomes blocked. | `tests/test_discovery_queue.py::test_source_loss_searches_blocked_cell_and_preserves_its_request`, `test_absence_finalization_rejects_a_new_blocked_cell`, `test_ordinary_discovery_closes_when_cell_becomes_blocked` |
| F4 URL deduplication hid new permit types | A second page evidenced electrical permits on a portal already verified for building permits. Its report recorded the evidence but emitted zero candidates. F4 now submits the new cell for verification with the later page's evidence. | `test_later_portal_observation_retains_types_without_delaying_first_candidate`, `test_legacy_crawl_state_records_only_its_first_new_type`, `test_ladder_reverifies_new_cell_for_an_existing_candidate_url` |
| Robots downloads omitted the body throughput floor | A trickling robots response lasted 120 simulated seconds and the page request proceeded. It now retries before sending the page request. | `tests/test_fetcher.py::test_trickling_robots_fails_throughput_floor` |
| Unreadable HTTP 403 bodies lost their status | Unsupported encoding produced a shape error and incomplete gzip produced a generic retry. Both now carry the plain-403 observation to the task policy. | `tests/test_fetcher.py::test_unreadable_403_preserves_forbidden_observation` |
| Finder startup built three national issuer indexes | The worker factory built three populated indexes of 79,091 issuer identities each. The same factory now creates one for all six adapters that match issuers. | `tests/test_publication_ladder.py::test_searching_cells_reach_persisted_candidates_in_fixture_ladder_order` |
| Five unused discovery protocols described a second implementation | The only reference outside their module was a string in an import-rule test. The runtime uses the queue, ladder, review and recall repositories. Removed the unused protocols and design-only types. Production still uses the budget and evidence helpers. | `tests/test_import_rules.py`, mypy |

To rerun the Fetcher regressions and verify the connector boundary from the repository root:

```sh
uv run --locked pytest -q tests/test_fetcher.py -k 'trickling_robots or unreadable_403'
uv run --locked pytest -q tests/test_import_rules.py
```

## Full-diff blast radius

The collection guarantee depends on two durable boundaries. Only the current owner can finish a claim and publish its task result. A manifest row refers to bytes that have already been uploaded. Item failures must remain visible to Tier 1 when good siblings finish. A completed source, a registered source and a source with proven coverage are three separate facts.

The owned finish transaction checks the worker, attempt and claim deadline before writing the result, children and coverage side effects. The Fetcher uploads bytes before inserting the staging row. The committer publishes the manifest batch before removing its staging rows. The expired-claim and rollback tests execute the real transaction, and the chaos gate kills workers and committers between these operations. [Owned finish](../src/permits/db/queue.py#L500) · [Raw upload](../src/permits/fetch/fetcher.py#L805) · [Manifest publication](../src/permits/iceberg/committer.py#L42)

```sh
uv run --locked pytest -q \
  tests/test_queue.py::test_expired_claim_cannot_publish_or_refund_before_reap \
  tests/test_queue.py::test_finish_rolls_back_on_candidate_failure \
  tests/test_discovery_queue.py::test_root_insert_failure_rolls_back_verification_and_can_retry \
  tests/test_tier1.py::test_malformed_pdf_item_keeps_cell_partial
```

All 11 parameter cases in that command passed. Repeating it with the four public smoke-harness regressions gave 15 passes on the final diff. A wider run of the queue, source planning, production registry, Tier 1, discovery, website, catalog and import-boundary checks passed 239 tests.

| Boundary checked | Evidence and disposition |
|---|---|
| Failure policy and recovery | The queue tests exercise the tenth consecutive failure, resetting the streak on success, lease expiry, and isolation between issuer websites. A queue/Postgres test completes a valid PDF, records the malformed item and checks that the cell remains partial. |
| Access chain, robots and transport | The fetch tests cover body validation, classification and redirect policy. The import-boundary test scans production modules. The direct HTTP calls outside the Fetcher are the operator's egress diagnostic and the explicit MuckRock records-request client. Neither collects or discovers permit data. S3, Iceberg and PostgreSQL traffic has its own storage or database client. |
| Verification and planning | The production-gate and planning tests exercise held vendors, staging eligibility, repeated planning, completed tasks and recovery of active sources with no task history. Registry changes require a worker restart. No live portal receipt was created in this review. |
| Completeness and compatibility | Dated, undated and snapshot evidence is reconciled independently. Rows between an earlier source end and the configured cutoff intentionally cause a reconciliation failure. Tests also exercise an old ArcGIS snapshot, partial bulk history, and gaps after item escalation. Keep earlier listing counters unknown where tasks predate version 4. |
| Scale and storage | The chaos gate checks the task census, fetch IDs in Iceberg and content hashes after worker and committer kills. The politeness gate measures actual mock-portal arrivals across concurrent processes, redirects, transport retries and clock changes. These runs use the CI load specified for this review. |
| Size and ownership | The queue and HTTP Fetcher remain large modules. Splitting the queue's claim/finish transaction or the Fetcher's shared send, validation and persistence path would affect recovery or policy enforcement. This review shared the repeated body-progress and indexing logic and removed the unused design interfaces. A broader decomposition would need its own transaction and compatibility review. |

The vendor receipt's `pending_detail_specs` can be positive. The acceptance contract tests a freshly claimed, nonempty, reconciled window. Child-task completion belongs to the collection and coverage checks. A review-only platform remains held even when its URL can be recognized. See the [production-gate tests](../tests/test_platforms.py) and the [coverage inventory](../docs/COVERAGE_READINESS.md).

### Independent review dispositions

Three reviewers tested separate checkouts of the same commit. The integration review repeated the failures against the shared checkout with the new regression tests, then ran those tests with the fixes.

| Reviewer | Accepted findings | Hypotheses dropped after checking |
|---|---|---|
| `gpt-6-astra` | Socrata snapshot size, listing exclusion counts, malformed PDF siblings, malformed F2 records or URLs and the public staging smoke harness. | Two. Rows between an earlier source end and the cutoff intentionally fail reconciliation. No supported producer reproduced the suspected recursive pagination overlap. |
| `gpt-6.1-sol` | Robots throughput, unreadable 403 classification and the source-scoped undated slice. Independently checked the readiness numbers against SQL, the counter output and the decision trail. | One. Pending detail tasks are allowed in a vendor receipt for a reconciled staging window. |
| `gpt-6-luna` | Premature closure of source-loss searches for blocked cells, and suppression of new permit types at an existing F4 portal. | Zero. Both failures reproduced. |

The integration review also reproduced the CKAN mixed-resource failure, measured repeated national-index construction and removed the unused discovery interfaces.

### Release and operating risks

| Condition | Consequence and disposition |
|---|---|
| Mixed connector images or legacy planners | A v3 Socrata worker can export a whole snapshot for a v4 bounded task. Older listing, CKAN and catalog workers lack the new failed-item handling, and older website workers lack the per-URL permit-type history. A legacy producer can enqueue a source-scoped undated slice. Drain old producers and workers before rollout. Test upgrade, recovery and downgrade with the [scope migration cases](../tests/test_counted_scope.py). |
| Historical tasks without evidence | Version 4's link counters cannot reconstruct earlier exclusions. Original failed-item markers describe an immutable archived parent. An operator must reconcile subsequent evidence with the historical gap. The [runbook](../docs/RUNBOOK.md) describes recovery and sign-off. |
| An invalid publication envelope | A wrong CKAN package identity, contradictory control count or invalid table schema leaves no reliable basis for interpreting that publication response. Root validation remains source-scoped. Mixed lists of independently identifiable resources retain their valid children. See the [CKAN fixtures](../tests/connectors/ckan/test_connector.py) and [HTML table connector](../src/permits/connectors/html_table.py). |
| A one-time broad catalog search hits its provider cap | Its documented fallback can enqueue one query for every indexed issuer. The audited index contains 79,091 issuers. The ordinary per-cell ladder already operates on a named issuer. Limiting the explicit global sweep to current cells would change the search population, so its fan-out is retained. The [cap regression](../tests/test_catalog_finders.py) exercises that distinction. |
| Production access or capacity differs from the local gates | The local chaos run proves recovery against PostgreSQL, MinIO and Iceberg. It cannot certify an agency's access terms, the deployed AWS identity or available production database connections. Use the staging receipts and connection preflight in the [deployment procedure](../docs/RUNBOOK.md#deploy-the-collection-workers). |

## Exit gates

| Check | Invocation from the repository root | Observed result |
|---|---|---|
| Full default suite | `.venv/bin/python -m pytest -q -ra` with the repository's default marker selection. The final run covered four disjoint file groups plus the four newly added smoke regressions. | 2,256 passed and 12 opt-in exit tests skipped. The combined 2,268 selected test IDs matched final default collection exactly. The 12 exit tests passed separately. The default selection excludes 24 live staging smoke cases. |
| Static checks | `.venv/bin/ruff check . .audit/coverage-readiness.py`, `.venv/bin/ruff format --check . .audit/coverage-readiness.py`, and `.venv/bin/mypy src/permits .audit/coverage-readiness.py` | Ruff passed, all 310 files met its formatting rules and mypy found no issues in 146 source files. The base-to-working-tree diff also passed `git diff --check`. |
| Worker and committer crashes | `PHASE2_EXIT=1 PHASE2_CHAOS_TASKS=1000 PHASE2_CHAOS_WORKERS=10 PHASE2_CHAOS_POSTGRES=postgresql://permits:permits@127.0.0.1:5432 PYTHONPATH=src:tests .venv/bin/python -m pytest -q -s tests/chaos` | Four cases passed. The worker case reaped the killed claim and finished 1,000 tasks. Iceberg contained 1,000 manifest rows referencing 256 distinct content objects. Three other cases killed the committer at durable boundaries. |
| Host politeness | `PHASE2_EXIT=1 PHASE2_POLITE_WORKERS=3 PHASE2_POLITE_REQUESTS=3 PYTHONPATH=src:tests .venv/bin/python -m pytest -q -s tests/politeness` | Eight cases passed. Minimum observed inter-request spacing on the mock portal was 305.396 ms in the ordinary run, 398.155 ms with redirects, 542.624 ms with transport resets and 318.660 ms with a stalled worker. |
| Connector contracts | Run `python tests/verify_connector.py` with each connector name in the locked environment. | All checklist rows passed for `ckan` (68 tests), `directory_index` (52), `pdf_listing` (39) and `socrata` (45). |
| Finder contracts | Run `python tests/verify_finder.py F2` and `python tests/verify_finder.py F4` in the locked environment. | F2 passed 100 tests across four catalogs. F4 passed 75. These runs use synthetic labeled hits and exercise the Fetcher, budgets, robots policy and candidate persistence. |
| Deployment scale | Render `deploy/k8s/overlays/staging` and `deploy/k8s/overlays/prod` with `kubectl kustomize`, then count the worker deployments. | Staging rendered one worker per lane. Production rendered 40 HTTP, eight discovery and four browser workers. At four sessions each, the peaks are 12 and 208 worker sessions. Adding six operational sessions and the example allowance of 20 gives 38 and 234. The preflight requires headroom above those totals. |

The politeness gate also passed all eight cases on migration 0023. The minimum observed arrival gaps in milliseconds were 403.495 for ordinary requests, 373.390 for redirects, 384.483 for transport resets and 488.765 for a stalled sender.

The final 0023 chaos run passed all four tests in 105.04 seconds. Its worker-recovery result was `CHAOS PASS tasks=1000 workers=10 killed=1 manifest_rows=1000 objects=256 elapsed=74.3s`.

The four suite groups passed 492, 557, 610 and 593 tests respectively. The four offline smoke regressions bring the total to 2,256. FastAPI's test client emitted one upstream Starlette deprecation warning about its HTTP transport. It also appeared in the initial suite. A dependency migration falls outside these collection and discovery fixes.

The independent `gpt-6.1-sol` review matched the [readiness decision log](coverage-readiness.tsv) to the recorded commands, SQL results and test logs. It confirmed that the final test selection had no duplicate or missing IDs and reported no outstanding evidence flags.
