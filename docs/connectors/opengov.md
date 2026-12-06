# OpenGov

The connector looks for a public search page that visibly exposes native
start and end date controls, a permit module or type label, an authoritative
result count, and a record table with one record identifier and issue date.
It submits the observed form and preserves either a linked CSV response or
all pages reachable through an explicit next-page link. CSV columns are matched
by their observed names, so order and unrelated publisher columns may vary.

Version 4 checks the public date form, result table or requested record before
classifying staff sign-in notices and CAPTCHA widgets. It omits password inputs
from public form submissions.

Every search window is checked against its reported count and issue-date range.
Inexact totals, login or CAPTCHA screens, changed schemas, repeated IDs,
cross-origin form or pagination links, and incomplete exports cannot complete.
Robots policy is enforced by the shared Fetcher for every request. This
connector does not automate login or CAPTCHA challenges and does not call an
undocumented OpenGov API. A public page that explicitly requires JavaScript
for its controls can be rendered in the browser lane. Form submissions,
pagination and exports still use the host budget and ordinary raw store.

For each published module, the probe submits a search through the configured
cutoff with an open lower bound. It checks the returned date controls and
results, then looks for an empty prefix ending just before the oldest record.
When rows arrive out of order it narrows the transition between empty and
nonempty prefixes. A confirmed module start goes into `module_earliest`.
A source with inconclusive history needs a reviewed `date_from` before
planning. Current-cutoff zero totals let the planner skip empty modules.

For reviewed deployments, `required_fields` lists field labels whose public
meaning and availability have been confirmed. Complete exports need no detail
reads. When an export lacks a configured value, the worker pages the verified
grid only until it finds links for the affected record IDs. Each link must remain
on the portal origin and have the exact stable record ID as its label. The worker
never constructs detail URLs from an assumed vendor route.

Missing configured values create durable `detail` tasks. Each detail response
must confirm the record ID and nonempty required values in an identity-labeled
HTML table. A date shown in that table must match the archived record. Missing
hard IDs or issue dates still fail the record window. Values outside
`required_fields` do not trigger enrichment. Detail tasks archive their original
responses without adding saved counts or month counts, so each record is counted
only by its window. A source cannot finish while a required detail task is
unresolved. Both execution paths retain anonymous form cookies only within the
Fetcher session.

Discovery recognizes both `<tenant>.viewpointcloud.com` and
`<tenant>.portal.opengov.com`. Lake County documents anonymous public
search on the latter hostname. Lake County, Warrenton and Coventry returned
`Disallow: /` for crawlers. The Fetcher stopped after reading their policies.
[Lake County public search guide](https://bos.lakecountyca.gov/1806/New-Online-Permitting-Software-Guide-for)

The seven native portals checked exclude crawling. The positive search and
export fixtures are synthetic. Staging still needs a crawler-permitted
native search with a reported window count. OpenGov's documented
Permitting & Licensing API requires an integration key and Record Read
permission. [OpenGov API overview](https://developer.opengov.com/docs/plc/overview)
[Record endpoint permissions](https://developer.opengov.com/catalog/plc-api/record)

Run `uv run --locked python tests/verify_connector.py opengov` offline.
