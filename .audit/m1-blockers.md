# What still blocks M1

The December 3, 2026 local run evaluated the November 30 cutoff. It covered 34 issuer and permit-type pairs across 18 issuers in Arizona, California and the federal registry. Three signoff criteria passed and four failed. [Generated signoff with all seven criteria](phase8-signoff.md)

## What passed

All 34 pairs have a final status and a written explanation. Twenty-nine are partial. Four Caltrans permit types and the California Film Commission permit are blocked by account requirements. All seven registered permit sources finished. All 28 Tier 1 checks passed, and no ready, running or dead tasks remain. [Coverage counts](m1-coverage.json) · [Tier 1 results](m1-tier1.jsonl)

## Mesa checks

| Check | What the public records establish | What would close the gap |
|---|---|---|
| Permit numbers | The issued-permit extract contains 14,674 serials in a span of 153,936 positions across the checked PMT series. Mesa's full issued and application registers account for 34,301 of the other positions. The remaining 104,961 have no match in either register. Fourteen separate annual-facilities permits fall outside this sequence. | Issuer evidence explaining allocation, voids and other dispositions for the unresolved positions, or a documented waiver tied to the result. |
| Housing units | The extract lacks unit counts for 1,284 distinct flagged permits in 2024 and 1,064 in 2025. Its residential flag also misses multifamily records. Mesa separately reported 2,909 authorized units in calendar 2024, versus 2,735 in the Census data. Census reported 2,015 units in 2025. The available Arizona fiscal-year figure crosses two calendar years. | Comparable city records of authorized housing units, including multifamily, for both full calendar years, or a documented waiver. |

The full Mesa issued register has 157,016 rows, including 8,465 without an issue date. Annual row counts matched the city's published counts. The presence of a vacant sequence position by itself leaves the number of missing issued permits unknown. [Mesa investigation and original sources](m1-mesa-investigation.json) · [Tier 2 results](m1-tier2.jsonl) · [Census seed provenance](phase8-bps-provenance.md)

## Raw ledger

The final Iceberg snapshot `1251620116211712208` has 200 fetch rows referring to 193 distinct objects totaling 1,701,735,658 bytes. Reading each object confirmed its SHA-256, byte length and content-addressed key. Nine of the 103 previously unmatched objects matched independent historical test inputs byte for byte and received new, identified manual QA observations. Their original fetch events remain unknown. [Full-archive integrity result](m1-archive-integrity.json)

The 94 still unmatched are exactly the previous unmatched set less those nine. Ninety-two match randomized test-fixture formats. Two small CSVs lack independent originals. An original manifest or other independent acquisition evidence would allow further recovery. The integration tests that produced these formats now use a separate fixture bucket. [Per-object recovery evidence](m1-recovery.json) · [Final reconciliation](m1-reconciliation.txt)

## Coverage and publication

| Section 5.4 target | Measured in this registry | Reason for the miss |
|---|---:|---|
| Building permits covered online, population weighted | 0 of 511,648 residents | Mesa is the only building cell. Its public records leave historical coverage unresolved. |
| Federal cells covered where published online | 0 of 1 | The FCC weekly snapshot and all daily license releases through cutoff are archived. Retention of older authorizations and versions remains unverified. |
| Federal and state cells covered or requested | 0 of 33 | Historical gaps remain across the 32 California entries and the FCC entry. All associated requests are drafts. |
| Issuer and permit-type attribution correct for at least 98 of 100 sampled sources | Unmeasured | Seven sources are registered locally. The 100-distinct-source human sample and federal online scope review are outstanding. |

The other two targets passed. All cells have a final status and all seven sources passed Tier 1. This report records measured coverage and reasons for misses. Publication and acceptance of those explanations still need a named review record. [Water-board records](m1-california-water.md) · [CEC and DTSC acquisitions](m1-cec-dtsc.json) · [FCC releases and retention limits](m1-fcc-history.md)

## Records requests

The local tracker holds 19 drafts covering all 34 cells. Submission was deferred. There are zero filed requests and zero recorded decisions declining to file. This criterion needs filing evidence or a written decision for each affected pair. [Request IDs and affected cells](phase8-signoff.md#records-requests-or-written-no-file-decisions)
