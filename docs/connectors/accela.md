# Accela Citizen Access

The connector uses the public WebForms search, CSV export and result grid.
It opens a task-scoped anonymous form session so cookies and postback state stay
with one source task. All requests, including browser rendering, go through the
Fetcher and the actual portal hostname's shared budget. No agency-specific
budget is created for hosted Accela sites.

Probe enters the public `Cap/CapHome.aspx` path rather than a potentially private
landing page. It recognizes hosted portals and self-hosted pages with Accela
markers, extracts module search URLs from links and navigation scripts, and
checks each module's search controls. Publisher hints come from observed page
headings. A public page explicitly requiring JavaScript may request browser
hydration. Version `2026.12.5.1` accepts public search controls, results and
record details alongside staff sign-in widgets. Postbacks use the public
WebForms action and fields. A login or CAPTCHA that prevents access still
blocks the request.

## Earliest history and planning

Probe submits a blank lower date bound through BACKFILL_AS_OF, sorts the result
by the observed Date control, and tests the range ending one day before the
candidate oldest record. It accepts an earliest date only if the preceding
range is explicitly empty and both searches preserve the submitted bounds.
When sorting is absent or still shows newer records, including saturated counts,
probe searches
backward exponentially for an empty prefix, then bisects the empty/nonempty
upper-bound interval. Every query keeps the lower bound blank, reuses the latest
form state, and checks both echoed bounds. Once a prefix reports an exact count
of at most 100, probe reads its complete grid with stable counts and unique
records, then proves that the range before its oldest record is empty. This
avoids narrowing a multi-record grid into a singleton detail redirect. Otherwise,
the final query validates record dates on the first nonempty day. The search is
bounded by the supported date domain. A singleton redirect that loses the search
controls cannot prove the submitted bounds and requires a reviewed earliest date.
A portal that substitutes a default lower bound or cannot establish the search schema leaves earliest
history unknown. Probe stores those reasons in `coverage_notes`.

Successful module bounds are stored in `module_earliest`. The source-wide
`earliest_date` is populated when every discovered module either has a verified
bound or is proven empty. Empty modules get `module_reported_total` value zero
and a `module_counts_as_of` cutoff, only after the blank lower bound and cutoff
are echoed unchanged. Planning skips those modules at that cutoff; stale empty
counts cannot suppress later work. All-empty portals remain unverified as record
sources and plan no downloads. Unknown module history still requires a reviewed
`date_from`. Search-form
default dates never become coverage evidence. The portal's Date field must be
reviewed for its meaning, since some agencies show application dates instead
of issuance dates. Server-side restrictions that are not reflected in the
response still require publisher confirmation.

Planning creates inclusive monthly windows for each module, starting at the
later of the reviewed source bound and the module's proven bound, ending at the
configured cutoff. A conservative result cap of 1,000 is the default;
`max_results` can be set from source evidence. A `100+` label is a truncated
count, never an exact 100. Conflicting labels fail validation. The shared helper
splits every truncated or oversized window without claiming an exact parent
count; a saturated single day fails for review instead of completing.

## Export, pagination and details

The connector counts first, then prefers Download results. The observed ACA
export handshake posts the advertised export control, validates the returned
form's ViewState and `iframeExport`, then follows a same-origin CSV frame URL, preserving its query. If the frame has no URL, it fetches the observed relative `../Export2CSV.ashx?flag=0` endpoint. Path resolution does not depend on the case of the Cap directory. Unexpected
HTML does not trigger a guessed download. Without export, the connector follows
the grid's next-page controls with the latest form state. It validates record
numbers, dates, duplicates, window membership and final count reconciliation.

Set `required_fields` to `Record Type`, `Status`, or both when those fields are
required for the source. Populated search/export fields cause no detail work.
Missing fields produce durable `detail` child tasks after the window count
matches. If a full CSV includes records beyond the visible grid page, the
connector pages the grid only as needed to find their detail URLs. The pre-export grid links remain available when export confirmation contains only an iframe and ViewState; subsequent grid postbacks use the updated state. Unresolvable
or conflicting identities fail the window rather than dropping detail work.

Each detail task fetches and checks the record identity and required fields.
Detail completion does not increment the window record count or month counts.
Validators never send another request. Retrying a window produces the same
child parameters for the queue's existing deduplication contract.

## Verification

Offline tests cover the recorded Manteca search/export handshake and Santa
Barbara controls, plus exact splitting, count mismatch, duplicate and date
validation, blocked and temporary outcomes, export fake success, earliest-bound
rejection, browser escalation, durable detail scheduling and monthly coverage.
The monthly-range test uses Hypothesis. Fixtures contain fake records and
placeholder form state; raw production recordings remain outside the repository.

There is no general JavaScript automation for arbitrary custom ACA controls.
Unknown postbacks or missing required detail fields fail visibly. No production
coverage claim follows merely from these fixture tests; source onboarding and
the staging smoke remain separate checks.
