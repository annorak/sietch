# US permit coverage readiness

On 2026-12-07, the reviewed source registry contained **65 publications naming 97 of 20,226 expected issuer and permit-type pairs**. The remaining **20,129** cells need another publication, discovery, or a documented disposition. A declaration identifies where to look. Years covered, missing items and completed collection require evidence from the operational database and raw manifest. [Counting script](../.audit/coverage-readiness.py) · [Query output](../.audit/coverage-readiness.json) · [Decision log](../.audit/coverage-readiness.tsv)

## Sources and expected cells

| Issuer level | Seeded issuers | Registered sources by publisher | Expected cells | Cells named by a declaration | Cells without a declaration |
|---|---:|---:|---:|---:|---:|
| Federal | 22 | 25 | 39 | 23 | 16 |
| State, including DC | 149 | 40 | 343 | 69 | 274 |
| Territory | 17 | 0 | 36 | 0 | 36 |
| Local | 78,903 | 0 | 19,808 | 5 | 19,803 |
| Tribal | 0 | 0 | 0 | 0 | 0 |
| **Total** | **79,091** | **65** | **20,226** | **97** | **20,129** |

Count each validated `(publisher issuer_id, URL)` in `config/sources` once. Count each active `(issuer_id, permit_type)` once, even when multiple publications serve it. State publishers name five local cells, which explains how local cells can have declarations with zero local publishers. Each declaration resolved to a seeded publisher and an active cell. The table measures the checked-in registry against a freshly generated checklist. Operational sources discovered outside that registry can add coverage.

Two retained local verification runs also have persisted `sources` rows. The jurisdiction snapshot registered 36 active state sources linked to 50 distinct cells. The federal release snapshot registered 25 active federal sources linked to 23 distinct cells. Each snapshot had zero issuer-owned source rows at its other levels. These are separate local runs. Production source counts and completed collection require a production inventory.

```sql
SELECT i.level, s.status, count(DISTINCT s.source_id) AS registered_sources,
       count(DISTINCT (sc.issuer_id, sc.permit_type))
           FILTER (WHERE sc.issuer_id IS NOT NULL) AS linked_cells
FROM sources s JOIN issuers i USING (issuer_id)
LEFT JOIN source_cells sc ON sc.source_id = s.source_id
GROUP BY i.level, s.status ORDER BY i.level, s.status;
```

**All 56 jurisdictions have rules.** Each of the 50 states, DC and the five inhabited territories has a validated file with at least one rule or exclusion. Zero jurisdictions are unruled. The national BPS rule is a separate file. Research depth varies within each jurisdiction. Tribal authority remains unmeasured in this inventory. [Rules](../config/rules) · [Issuer seed definitions](phase1-notes.md)

## Finder availability

| Stage | Implemented path | Constraint on results |
|---|---|---|
| F1 | `finder-registry` | Reads reviewed declarations and their service areas locally. |
| F2 | `finder-socrata-catalog`, `finder-arcgis-online`, `finder-arcgis-hub`, `finder-data-gov` | Dataset metadata must support issuer and permit-type matching. Data.gov needs its configured API key. |
| F3 | `finder-certificate-transparency`, `finder-common-crawl` | Corroborate a reviewed hostname or publication URL. These checks need a known lead. |
| F4 | `finder-website-crawl` | Starts at a seeded issuer homepage. Stops at depth two or 50 pages per issuer crawl. |
| F5 | `finder-search-llm` | Needs configured search and classifier credentials plus spending allowance. Fetched pages provide the classification evidence. |
| F6 | Human review through `permits review export/import` | A reviewer can submit a lead, defer, or document an independent absence check. |

There are nine automated adapters. Credential or budget failures leave evidence of an incomplete search. They cannot establish that an issuer has no online records. [Ladder and review procedure](DISCOVERY.md)

## Collection platforms by environment

| Collection capability | Local | Staging | Production |
|---|---|---|---|
| `arcgis`, `bulk_file`, `ckan`, `directory_index`, `html_table`, `pdf_listing`, `socrata` | Enabled | Enabled | Enabled |
| `accela`, `energov`, `etrakit`, `opengov` | Enabled | Enabled | Held |
| `bsaonline`, `citizenserve`, `iworq`, `mygovernmentonline` | Review only | Review only | Review only |
| `mock` | Enabled | Enabled | Enabled |

The shipped registry enables 11 real collection platforms locally and in staging, and seven in production. The synthetic mock adds one in each environment. These are code and configuration results, independent of which workloads are deployed. All four implemented vendors lack the three accepted staging receipts for the running connector version. Four additional platforms have discovery fingerprints and access reviews only. [Acceptance registry](../config/platforms.yaml) · [Vendor reviews](connectors/README.md)

## Remaining gaps in priority order

1. **Local discovery.** Of 19,808 expected local cells, 19,803 lack a registry declaration. Start with reviewed statewide aggregations and verify their service areas. Use the ladder for the unresolved cells. The national BPS rule contributes 19,623 matched issuers. Match exceptions and permit types outside building still need local-authority research.
2. **Tribal inventory.** Neither input snapshot contains tribal identities. A read-only check across all ten retained local project databases with an `issuers` table also found zero tribal rows. The generated count therefore gives no estimate of tribal permitting activity. Load the BIA seed and research permit authority and publications. The earlier seed check identified 575 nations and two jointly authorized organizations. [Seed reconciliation](phase1-notes.md#source-reconciliation)
3. **State and territory publications.** Find records for 274 state and 36 territory cells without declared publications. Separate the permit issuer from the agency that publishes a shared register. Review the open authority and history questions in each jurisdiction's YAML before treating its checklist as exhaustive.
4. **Vendor access.** Collect version-matched staging receipts where anonymous access and reviewed terms support collection. For review-only platforms, retain the access finding and pursue authorized agency exports. The checked-in BS&A review records an express scraping prohibition. [Platform evidence](../config/platforms.yaml)
5. **Federal history and sign-off.** Sixteen federal cells lack a declaration. The 25 declared publications can still have gaps in years, decision types, or geographic scope. Reconcile files and counts, handle dead items, and review the existing records-request drafts. National sign-off also requires the precision and recall evidence and a reconciled manifest. [Federal findings](federal-permits.md) · [Sign-off procedure](RUNBOOK.md#generate-the-m1-sign-off-report)

## Reproduce the counts

The audit used a fresh local database at migration `0022_issuer_inventory`. It combined the 78,903 Census issuers and 19,623 BPS memberships in `permits_jurisdictions_20261206_final`, the 13 federal-inventory assignments in `permits_federal_release_20261206`, and the 188 agencies in the current YAML. It imported no previous cells, test issuers, source statuses, or sample records. The query output records the Census and four BPS input hashes. The first production generation added 20,226 cells. The second added, reactivated, and retired zero.

### Generation output

The two calls to `permits.cli.cells.generate_cells` returned the following results in the same database, `permits_readiness_63ec636`. After upgrading that database to `0023_undated_task_scope`, `permits cells generate` again added, reactivated and retired zero cells.

```text
first generation {'added': 20226, 'reactivated': 0, 'retired': 0}
second generation {'added': 0, 'reactivated': 0, 'retired': 0}
```

Point `DATABASE_URL` at the assembled audit database, or at a database rebuilt with the same seeds and rules. Run the following from the repository root. The Python command opens a read-only, repeatable-read transaction. An unresolved declared cell fails the run.

```sh
uv run --locked python .audit/coverage-readiness.py
uv run --locked permits report cells --by level
```

For a database that has already run discovery, sum all active statuses for the expected-cell denominator. Filtering to rows still named `expected` would omit cells that have advanced through collection or review.
