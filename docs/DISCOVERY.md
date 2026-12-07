# Discovering permit sources

The unit of discovery is a **cell**, identified by `(issuer_id, permit_type)`. Tulsa's building permits and Tulsa County's building permits have separate histories. One registry entry, catalog page or verified source can serve several cells. Each cell advances on its own evidence.

`permits discover issuer ISSUER_ID` starts the issuer's unresolved cells at F1. The discovery worker advances them through the four catalogs, two indexes, issuer website, paid search and human review. Each cell keeps its own observations, claims and final decision. Use `permits discover run --finder NAME` to run a single finder independently.

## Run F5

Supply `SEARCH__BRAVE_API_KEY` and `SEARCH__ANTHROPIC_API_KEY` to the discovery worker. F5 queries Brave for the issuer name, state and permit type. It visits the public result URLs under the crawl policy. Anthropic Claude Haiku 4.5 classifies independently fetched page text. Each result records the URL, model, prompt version and classification. A model score below 0.8 or uncertain attribution goes to review. Verification still checks the publisher and permit type.

`SEARCH__STORAGE_RIGHTS=false` is the default. Brave responses are transient and every search goes to Brave. Enable this setting only after obtaining storage rights. When enabled, the Fetcher archives Brave responses and can reuse them within `SEARCH__CACHE_DAYS`, which defaults to seven. Independently fetched pages and classifier evidence retain their own provenance. Set a distinct `SEARCH__ACCOUNT_SCOPE` for each provider account pair.

Set decimal USD limits on the scheduler and workers. For example, this configuration permits up to 100 physical requests and USD 0.50 per run, with USD 2 across runs per UTC day.

```sh
export FINDER_BUDGETS='{"finder-search-llm":{"request_limit":100,"dollar_limit":"0.50","daily_dollar_limit":"2.00"}}'
```

Run `uv run --offline --no-sync python tests/verify_finder.py F5` for the offline gate.

## Review pending work

1. Run `permits review export reviews.csv`. The file includes pending candidates, sources on planning hold, failed item tasks and cells awaiting F6.
2. Read the evidence and select an allowed action. Enter your name, rationale and a JSON array of evidence URLs. When submitting a lead, put the publisher, public URL and supported cells in the correction. Leave an untouched row blank to keep it pending.
3. For an absence decision, independently search for 15 minutes and record the time in seconds. A deferral keeps the cell open. Submit a lead to run the ordinary verifier.
4. Run `permits review import reviews.csv`. A stale revision or invalid decision identifies the CSV line and rolls back the import. Replaying a successful import returns the original receipts. A confirmed absence writes `no_online_source` and a linked draft through the episode's cutoff. Filing is a separate records-request operation.

## Check recall for signoff

Run `permits recall draw AUDIT_UUID --seed SEED > recall.csv` with a new UUID. The CSV contains up to 50 distinct active `no_online_source` cells and their evidence at draw time. Check each independently for 15 minutes. Record the searches, evidence URLs, duration and finding. Use `found_source` and a public URL for a missed lead.

Run `permits recall import recall.csv` to record findings. Use `permits recall export AUDIT_UUID` to read the frozen sample again. The coverage section of `permits report signoff` uses the latest draw for the configured cutoff. The target is at least 45 confirmed absences in a draw of 50. It reports unfinished cases and any sample shortfall.

### Running F3 and F4

| Finder | Input and result |
| --- | --- |
| `finder-certificate-transparency` (F3a) | Queries crt.sh for the exact hostname of a reviewed OpenGov, EnerGov or eTRAKiT publication. It retains matching certificate IDs and the raw fetch. A certificate corroborates the host only. Verification checks the permit search on that host. Wildcard certificates can hide a tenant. Shared Accela hosts cannot corroborate an agency path. |
| `finder-common-crawl` (F3b) | Searches the two latest eligible Common Crawl collections under a reviewed publication URL. It freezes collection IDs in queued tasks and validates captured URLs against the reviewed tenant and path. Archive timestamps date the capture. Current access and permit coverage still require verification. |
| `finder-website-crawl` (F4) | Starts at each registered issuer website and follows relevant links through depth two, with 50 pages per issuer crawl including the homepage. Each task saves its page evidence and the remaining frontier. External portal links, PDF listings and HTML permit tables enter ordinary verification. |

The two index finders use reviewed `config/sources/` entries that match an existing fingerprint. They require a known public permit URL. A new issuer without one can acquire its first lead through F4. A successful index report is evidence about the requested publication only.

For iWorQ, Citizenserve, MyGovernmentOnline and BS&A Online, F4 can record a recognized portal link from an issuer's website. F3b checks the exact reviewed URL in the Common Crawl index. Verification routes these candidates to review before contacting the vendor. Their access reviews describe the terms or technical restrictions that prevent collection. [Platform access reviews](connectors/README.md#platforms-awaiting-a-collection-path)

Use `permits discover run --finder finder-website-crawl` for a national website plan, or substitute either index finder. Inspect `tasks.finder_report` by `finder_run_id` and source for per-page results, exclusions and raw fetch IDs. `tasks.last_error` retains failure or cap reasons. A candidate has a row in `candidates` and a verification task with proposed cells. The cell's coverage status stays `searching`.

F3a and F4 use the crawl policy, including robots checks on redirects. crt.sh has a five-second minimum send interval shared by workers, and the Fetcher and queue supply bounded retries. F3b uses Common Crawl's published index API. `COMMON_CRAWL_CACHE_DAYS` defaults to 7. Set it to 0 to disable reuse. Hits revalidate immutable bytes and record their original fetch ID and timestamp in `finder_cache_uses`. [Common Crawl index](https://index.commoncrawl.org/)

Apply migrations through `0021_recall_audits` before deploying the CLI or workers. Drain older workers before admitting cells to the ladder. Existing finder jobs can finish under their original payloads. On rollback, stop new admissions and retain the episode, review, budget and audit tables for compatible workers to resume. A schema downgrade removes this evidence.

A missing cache object triggers a fresh request. If an existing object fails its SHA-256 check, the task records a failure with the immutable key. Inspect that object and its original manifest row before retrying.

An F4 failure belongs to the issuer website named in its task. The queue saves the failed crawl and its evidence. Other issuers continue under their own host limits.

F4 checks the resolved addresses before opening each connection, including connections for robots files and redirects. It connects to a vetted public IP and retains the original hostname for HTTP and TLS. If HTTPX selects a proxy, the crawl records the affected URL as blocked because the proxy controls the final connection. HTTPX's `NO_PROXY` selection still applies.

When two links on the same page lead to one portal, its verification task includes the permit types supported by both links. A later page that links to the same portal retains its own permit-type evidence and fetch ID in its task report.

## Follow one cell

```mermaid
flowchart TD
    admit["New cell or pending rediscovery"] --> f1["F1 · Reviewed registry"]
    f1 -->|no verified match| f2["F2 · Four public catalogs"]
    f2 -->|no verified match| f3["F3 · Certificate and archive indexes"]
    f3 -->|no verified match| f4["F4 · Issuer website"]
    f4 -->|no match or no website| f5["F5 · Search and LLM"]
    f5 -->|unresolved| f6["F6 · Human review"]
    f1 & f2 & f3 & f4 & f5 -->|candidate| gate{"Confidence and identity"}
    gate -->|below 0.8 or uncertain| review["Candidate review"]
    gate -->|eligible| verify["Verify publisher, access and permit type"]
    review -->|reviewed attribution| verify
    f6 -->|new lead| verify
    verify -->|public link for this cell| collect["Plan collection · cell searching"]
    collect -->|checked downloads and dates| dates["covered or partial"]
    verify -->|confirmed access barrier only| blocked["blocked + request draft"]
    review -->|reject| resume["Resume originating stage"]
    verify -->|dead or wrong issuer| resume
    verify -->|inconclusive| review
    f6 -->|documented absence| gap["no_online_source + request draft"]
```

After a rejection, the coordinator resumes the recorded stage, processes its other candidates and pages, then advances. A verified source stops the search only for the cells its verified service area covers. Verification hands those cells to collection. Tier 1 evaluates downloaded date ranges and gaps.

On a malformed F2 catalog row, the finder retains the valid candidates and queues the continuation. A separate item records the parent task and the positions of the malformed records in its archived response. It keeps the search incomplete even when the affected page was the last page. F4 can propose a previously seen portal again when a later issuer page supplies evidence for another permit type. The additional cell goes through verification.

If a lost source served a cell already marked `blocked`, its loss episode can still search F1 through F5 for a public alternative. Exhausting that search preserves the known block and its records request. A blocked cell cannot be signed off as having no online source.

| Stage | Work and evidence | When an unresolved cell passes on |
| --- | --- | --- |
| F1 | Read reviewed `config/sources/` entries. Preserve their publisher, service-area cells, source configuration and cited evidence. A state agency can publish for towns. | All applicable entries and their probes have settled. |
| F2 | Search Socrata, ArcGIS Online, ArcGIS Hub and data.gov. Each adapter validates pages and retains its own cursor and host. Match the publisher and named permit types for each result. | All four searches and their continuations have settled. A broad query at a catalog cap can narrow by issuer. A capped issuer query remains incomplete. |
| F3 | Look up known vendor patterns in public certificate-transparency and Common Crawl indexes. Keep the index response and the matching tenant URL. A wildcard certificate can hide a tenant. Verification checks the current public portal. | The configured index queries complete and yield no verified source for this cell. |
| F4 | Start at the official issuer site. Follow permit-related links through depth two, up to 50 pages per issuer across its cells. Persist the frontier, visited URLs, referring pages and counts of skipped links by reason. A link to another publisher becomes a candidate. The Fetcher applies host budgets and robots policy at each hop. | A completed crawl yields no verified source. Record a missing homepage as an applicable skip with a reason and try F5. A truncated frontier is incomplete. |
| F5 | Search for the issuer, state and permit type through an approved search API. Archive the results and classifier response. Validate the fixed fields `is_permit_source`, `issuer_match`, `platform`, `confidence` and `reason`. Keep the cited result URLs, model and prompt version. | Search results without record-level leads go to F6. An unknown identity or confidence below 0.8 goes to candidate review. Model confidence cannot establish issuer identity or raise weaker matching evidence above the bar. |
| F6 | A reviewer uses the same queue as candidate and operational review. Allow 15 minutes per unresolved cell. Record who searched, when, what they checked and the outcome. | Submit a lead for ordinary verification, defer with a reason, or explicitly confirm that no online record-level source could be found. Only the last decision authorizes exhaustion. |

A failed API, missing credentials, exhausted spending allowance or a crawl limit with pages outstanding leaves a reason and incomplete work. Retry within the existing bounds. If the task dies, its dead-item review can authorize a retry or accept the limitation and pass the cell on with the missing search recorded. If no task can run, the coordinator records the incomplete attempt and passes the unresolved cell on with the same limitation. F6 must cover those gaps using independent evidence or defer the decision. A login or CAPTCHA on a finder endpoint is a finder failure. A confirmed access barrier on a permit source can establish `blocked` for the affected cells after checking public alternatives.

## Finder and verification

The worker calls `Finder.run(task: Task, fetch: Fetcher) -> Result` for every automated finder. The Template Method calls `extract(task, fetch) -> FinderBatch`. The hook supplies observations, continuations and the page outcome. F1 supplies reviewed declarations. F2 supplies records to the common candidate path. For inferred observations, `finders.matching.IssuerIndex.match` checks publisher domains or unambiguous names and government kind. `evidenced_types` requires the permit type to appear in context. The issuer in a query is a search hint. It cannot turn an ambiguous result into a match.

A `Candidate` carries the target URL, finder, publisher if known, proposed cells, platform guess, confidence and public evidence URLs. An official page linking to a vendor helps establish publisher identity. A shared catalog or vendor host alone cannot do that. Raw fetch IDs identify the exact responses behind an observation. For local registry evidence, retain the reviewed entry and reference its revision. Registry work performs zero network requests. All remote work, including F5's classifier call, uses the supplied Fetcher.

The ladder checks confidence before scheduling verification. The verifier owns the platform probe and independent publisher, access and scope checks. If a reviewer approves a listing selector, attach a versioned declaration to the original observation. The verifier can then use the reviewed configuration and retain both the finder attribution and the human decision. A public probe creates a source and links the confirmed cells in `source_cells`. A rejected probe releases only its own observation. Deferred probes and ambiguous candidates remain visible to the coordinator. [Existing verification contract](../PROJECT.md#106-step-4-verify)

## Progress, ownership and recovery

The Chain of Responsibility lives in the coordinator. Finders never call the next finder. The database records which cell a task serves, including issuer-wide searches shared across permit types. Register all expected providers and initial work for a stage in one transaction. Share expensive catalog pages and index results across eligible cells and charge a shared request once.

| Durable record | Identity and contents |
| --- | --- |
| Discovery episode and cell membership | Run ID, episode ID, cutoff from `BACKFILL_AS_OF`, triggering task when present, target cell, current stage and disposition. Allow one current episode per cell. Keep earlier episodes and their evidence. |
| Per-cell attempt | Episode, cell, unique execution ID, stage, concrete finder, UTC `ran_at`, task or human decision, outcome, reason, candidate count and evidence references. Log zero-result, skipped, retry, lost-lease and human attempts as well as successful ones. Count distinct candidates observed for this cell in this attempt, including existing candidate IDs. |
| Work and observations | Associate stage work with its queued pages, continuations and proposed candidates. Store each observation's proposed scope, evidence URLs, raw fetch references and verification or review decision. An unresolved identity stays associated with the search that produced it without granting a source-to-cell link. |

1. Admit an expected cell at F1 and set it to `searching`. Allocate an execution ID at claim time and write its start. Complete that attempt under the task's lease. A reaper records an abandoned claim as incomplete. A retry gets a fresh execution ID. Redelivering a completion for the same execution has no second effect.
2. Extend the queue's owned-finish transaction to commit the result, next pages, candidate associations, attempt outcome and decision about advancement together. Preserve candidates even when the last page hits a cap. The current candidate key is `(issuer_id, url)`. On conflict, attach the existing ID to the new observation. New proposed cells require corroboration before they can join an existing source. Keep the evidence for both observations.
3. Check the stage after a task finishes, a lease expires, a verifier settles or a reviewer acts. Hold it open for outstanding pages, retryable work, pending verifier tasks, saved `pending_verification` payloads or undecided reviews. Carry terminal search limitations forward for F6. Once the work settles, lock affected cell rows in key order, re-read their current episode and source links, and either hand verified cells to collection or schedule the next stage once per episode and cell. A stale episode can retain its history but cannot advance its successor.
4. When F6 confirms absence, lock the cell and recheck its evidence. A verified public alternative, including a source paused for a planning failure, prevents exhaustion. A pending lead for the same cell also holds the decision open, including leads from another discovery run, a reviewer or a recall audit. For an eligible cell, commit the F6 decision, `no_online_source`, the reason, and a linked `records_requests` draft through the configured cutoff in one transaction. Key the draft link by episode and cell so a replay returns the existing draft. Filing belongs to the records-request workflow. Preserve retired cells, prior collected ranges and stronger final dispositions.

**Rediscovery.** Prompt 2 already stores `pending_rediscovery(episode_id, issuer_id, trigger_task_id)` after a source loss when no route is available. Both immediate loss and pending recovery enter **F1** through the same admission operation. Reuse the original episode ID. Resolve affected active cells from the triggering source's service-area links, including other issuers, or use eligible issuer cells when no links exist. Preserve historical coverage while looking for a replacement. A former source or a candidate verified against that lost source is not a live alternative. Reverify new evidence for a recovered URL. Acknowledge the pending row only in the transaction that durably admits its target cells and F1 work. If admission cannot proceed, keep the row. A later duplicate trigger for the same episode reuses that work.

The queue admits source-loss episodes through the same F1 entry point. The discovery worker periodically reconciles pending rediscovery, verifier dispatch and stage advancement. A worker restart resumes from PostgreSQL.

## Request limits, spend and raw response reuse

Set `FINDER_BUDGETS` to a JSON object keyed by finder name in the scheduler and workers. Each F2 adapter defaults to 1,000 physical requests, a USD 0 limit and USD 0 per request. F1 reads local YAML with a zero allowance. For example, `{"finder-data-gov":{"request_limit":80,"dollar_limit":"0","dollars_per_request":"0"}}` limits a data.gov run to 80 sends. Use decimal strings for USD amounts. The queue snapshots the limits when it inserts root tasks. Pagination, issuer fallback and retries share the original allowance. Replaying an existing global plan preserves it. A new issuer episode gets a fresh allowance.

The Fetcher reserves one request and its fixed cost in PostgreSQL before each physical send. Retries, redirects and robots requests each consume a reservation. A crash after a committed reservation retains the charge. If the next send would exceed either cap, the task finishes with status `blocked`, outcome `capped`, and the limiting cap and remaining amounts in `tasks.last_error`. Other finder runs can continue. Inspect spend by joining `tasks.finder_run_id` and the source platform to `finder_budgets(run_id, finder)`.

Reopening a capped task keeps its original allowance. To continue discovery for a particular issuer with new limits, set the policy and run `permits discover issuer <issuer_id>`. The one-time global sweep has no automatic budget refill.

Apply migration `0016_finder_budgets` before deploying the scheduler and workers. Drain old workers before relying on send limits. On their first claim by an upgraded worker, legacy tasks recover a shared run ID from their same-source ancestry. Accounting starts with sends made by upgraded workers. For rollback, drain upgraded processes and keep the budget tables and run IDs for resume.

F5 shares a budget across search, page checks and model calls. The paid adapters reserve their maximum charge before each send. Inspect `finder_daily_spend` for daily totals.

The Fetcher first looks for an identical successful request. Include the provider, effective HTTP method, normalized public URL and parameters, response-varying public headers and body digest in the key. Keep distinct tenant contexts and account scopes separate without storing secrets. For classifications include the model, prompt/schema version and input evidence digest. The cache stores a reference to the original committed raw bytes and fetch metadata. An entry is fresh when its age is nonnegative and strictly less than N days. N = 0 disables reuse.

On a hit, read by SHA-256, check the digest and rerun today's response validator. Attach the original fetch ID and timestamp to this attempt. No new send, manifest row or spending charge occurs. Missing or invalid bytes never count as a successful hit. On a miss, reserve one request and its maximum dollar cost against the run and finder in Postgres **before each outbound send**, including retries and redirects. A cache miss still obeys the global host budget, applicable robots policy and access checks. Upload validated bytes before staging provenance. Publish a cache reference only after durable fetch metadata exists, and keep it valid when staging drains to Iceberg.

A unique reservation identifies each physical send. Replaying the accounting operation reuses the reservation. A fresh wire retry needs another reservation. Settle known costs once and retain the conservative maximum for an uncertain charge after a timeout or crash. If either limit would be exceeded, pause that work with the remaining allowance and reason. Budget exhaustion is visible in the attempt ledger and never counts as a completed negative search.

## One queue for human decisions

Prompt 11's CLI reads one pending-review projection. The underlying candidate, source, task or cell episode remains authoritative. Each row carries its kind, stable identity and revision, reason, affected cells and evidence. Applying a decision checks that revision, records reviewer, timestamp, rationale and evidence, and updates the owning record in the same transaction. Repeat submissions return the prior decision. A conflicting or stale decision requires a fresh read.

| Review subject | Why it appears | What closes it |
| --- | --- | --- |
| Candidate | Confidence below 0.8 or unknown, ambiguous issuer or permit type, unclear record scope or inconclusive probe. | Correct or confirm the evidence and queue verification, or reject with a reason and resume the stage. |
| Source | Prompt 6 places a source in needs-review. Today's planning-failure pause is one concrete producer. | Correct the configuration or decide its disposition with the source owner. A paused plan continues to protect the cell from an absence finding. |
| Dead item task | An item has reached a terminal failure that needs an operator decision. Link the failed item, error and any stop that cancelled it. | Retry the item or record explicit acceptance of the gap. Retain the missing item in completeness evidence. |
| Exhausted cell | F1 through F5 have produced no verified source for the cell. F6 sees the attempt history and any documented limitations. | Submit a new lead, record a deferral or sign the exhausted decision. Deferral leaves the case open. |

## Draw and record the audits

Freeze both sampling frames at a recorded database snapshot and cutoff. Draw **without replacement**. For example, rank the distinct eligible IDs by a stable hash of the recorded random seed and canonical ID, break ties on ID, and take the first N. Persist the audit ID, draw time, seed, algorithm version, eligible count and selected IDs with their attribution or absence evidence as it stood at the draw. Exporting the same audit returns those rows even if the database has changed.

| Audit | Population and draw | What a reviewer records | Phase 3 bar |
| --- | --- | --- | --- |
| Precision | 100 distinct verified public permit sources. Exclude synthetic finder and verifier sources. | Compare publisher, platform and linked permit types to public evidence. Record the expected and observed attribution and any error for each source. | At least 98 of 100 fully correct. |
| Recall | 50 distinct active cells in `no_online_source`. | Search independently for 15 minutes per cell. Record queries, URLs, reviewer, time spent and whether a record-level public source was missed. Send a found lead through verification. | At least 45 of 50 absences confirmed. This estimates missed sources among declared gaps. |

Keep inconclusive and unfinished reviews visible in the denominator. If a population is smaller than the requested draw, inspect all of it and report the shortfall separately. Preserve failed samples and their corrections. A later audit gets its own draw. The existing M1 precision evidence can use the saved source sample. [Phase 3 exit criteria](../PROJECT.md#phase-3-discovery)

## Three cells through a final status

These are worked examples of the design. The counts and outcomes below are illustrative.

| Cell | Attempts and evidence | Final cell status |
| --- | --- | --- |
| **City of Tulsa, OK · building** | F1 has no reviewed entry for this cell. Each F2 provider completes with zero candidates. F3 finds no attributable tenant. F4 follows the city's building-permits link to `tulsaok-energovweb.tylerhost.net` and records the referring page and portal as evidence for one candidate. The EnerGov probe confirms the City of Tulsa tenant, anonymous search and the building permit type. Only the city cell gets the source link. | The cell stays `searching` while collection runs. In this example, the published history is confirmed, the dated windows through `BACKFILL_AS_OF` reconcile and Tier 1 finds no missing items or ranges. The cell becomes **`covered`**. |
| **County with only a PDF page · building** | F1, all four F2 providers and F3 return zero. F4 finds one county page with weekly “Permits Issued” PDFs. The candidate cites the page and reports. The generic PDF probe sends it to review. A reviewer confirms the county and building permits, checks permit numbers and issue dates, and supplies a reviewed link selection. The configured probe checks the listing and a sample PDF before collection archives the reports whole. | In this example a report for one advertised period is missing after retries. The reviewer accepts that dead item as a documented gap. Tier 1 keeps the missing-item evidence and the reviewed available dates. The cell becomes **`partial`** with a draft request for the missing report. A PDF signature alone cannot establish date coverage. |
| **Town with no website · building** | F1, each F2 provider and F3 finish with zero. F4 records a skip because the town has no known homepage. F5 checks the town, county and state publication routes and finds no record-level lead. The exhausted-cell item takes F6 to those attempts. The reviewer spends 15 minutes checking alternate publisher names and county service, records the searches and explicitly confirms absence. | The finalizer rechecks for pending work and public alternatives. It commits **`no_online_source`**, the signed reason and one draft request for the town's building permits together. Replaying that decision returns the same draft. |
