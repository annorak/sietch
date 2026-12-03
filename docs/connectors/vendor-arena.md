# Vendor connector implementation choices

Each of the three implementations per platform started from the same repository
revision. The selection criteria were public access detection, the evidence for
the first date, and whether a completed window could be reconciled with the
publisher's count. Fixture collection used the default hostname budget.

| Platform | Base | Contributions from the other attempts |
| --- | --- | --- |
| Accela | Attempt 1 parsed the nested WebForms result grid and retained postback state across pages. | Attempt 2 contributed form-control handling and the two-request CSV handshake. Attempt 3 contributed hosted public search entry points that work when the landing page offers a login. |
| EnerGov | Attempt 2 followed the anonymous CSS tenant bootstrap and used the module-specific advanced search payload. | Attempt 1 contributed pagination, identity and date consistency checks. Attempt 3 contributed oldest-first searches and matching an explicitly advertised tenant route when several tenants are active. |
| OpenGov | Attempt 3 drove date controls, exports and pagination advertised in public HTML. | Attempt 1's robots exclusion takes effect before fetching or rendering a tenant page. Attempt 2's CSV checks validate record identifiers and dates against an independent result count. |

On Accela, Manteca's broad query returned `100+`. The shared window helper
keeps an unknown parent count out of the reconciliation total. The Manteca
recording also exercises an exact 37-row export and an empty prefix before
the earliest Building record. On EnerGov, Richmond's global keyword search
ignored the advanced date filters. The module-specific permit query returned
121 records across two pages for the same two-day interval.

Bourne, Cambridge, Newton and Lexington disallowed crawling their
ViewPoint portals. Lake County, Warrenton and Coventry published the same exclusion
on their newer native OpenGov hosts. Only policy files were fetched. The OpenGov positive
window tests use synthetic HTML and CSV. The native portal still needs a
permitted positive recording and three successful staging smoke tests.
Cambridge separately publishes ViewPoint-derived data on its municipal
open-data platform. That publication has its own source and platform
identity. [Cambridge dataset](https://data.cambridgema.gov/d/qu2z-8suj/visualization)

An independent judge compared all nine candidates and recommended the same
base for each platform. A separate runner review of OpenGov identified
missing publisher evidence and an unbounded pagination case. The integrated
connector checks both. The access-only OpenGov attempt and the generic CSV
snapshot attempt could not drive a native permit search.

## Local live results, December 2, 2026

The registered connectors queried public portals at the default rate and
stored responses in local MinIO and Postgres. Replaying each window from
its stored response bytes reproduced the portal's count. The dates below
are inclusive.

| Platform | Agency | Window | Saved / reported |
| --- | --- | --- | ---: |
| Accela, Building | Manteca | Nov 2–4, 2026 | 37 / 37 |
| Accela, Building | Stockton | Nov 2–3, 2026 | 78 / 78 |
| Accela, Building | Stockton | Nov 4, 2026 | 34 / 34 |
| Accela, Building | Sacramento | Nov 7, 2026 | 8 / 8 |
| EnerGov, permit | Richmond | Jun 3–4, 2024 | 121 / 121 |
| EnerGov, permit | Charleston County | Jun 3–4, 2024 | 231 / 231 |
| EnerGov, permit | Cape Coral | Jun 3–4, 2024 | 273 / 273 |

Stockton's parent window reported `100+` and split into the two adjacent
windows shown above. Sacramento also reported `100+` on a single weekday.
That window remained unresolved. Santa Barbara and Contra Costa lacked
date controls on the tested searches. San Mateo's grid exposed a submission
date, so the connector could not validate the issue-date window there.

OpenGov discovery persisted blocked outcomes for Lake County, Warrenton
and Coventry. Each yielded one archived policy and no permit search or
window count. The [OpenGov connector notes](opengov.md) describe the
remaining positive-recording requirement.

## Staging acceptance

All three platforms passed the offline Appendix B checks. Run
`uv run --locked python tests/verify_connector.py PLATFORM` to reproduce
them. Staging acceptance is pending for all three. Each platform needs a
persisted nonempty window on three distinct portals, with the saved count
equal to the publisher's count. [Staging smoke tests](../../tests/README.md)

Production holds Accela, EnerGov, and OpenGov behind the application’s
release policy. Production workers leave queued vendor windows and detail
tasks available for a later release. Local and staging workers can run the
same connector versions now. Keep all three on the production hold until
the nine fresh staging receipts are available, then remove the hold in a
reviewed change.
