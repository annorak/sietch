# US Permit Data Backfill: Project Plan and Runbook

| | |
|---|---|
| Status | Draft v1 |
| Owner | Varun |
| Backfill as-of date | 2026-11-30 |
| Last updated | 2026-11-30 |
| Audience | Every engineer and operator on the project, including people new to data engineering |

> **In one sentence:** we find every government body in the United States that issues permits, download every permit record they publish up to 2026-11-30 into our S3 bucket exactly as we found it, log every download in an Iceberg table, and prove, issuer by issuer and permit type by permit type, what we have, what we don't, and why.

---

## Table of contents

1. [Summary](#1-summary)
2. [Glossary](#2-glossary)
3. [Scope: what we are and are not building](#3-scope-what-we-are-and-are-not-building)
4. [Why this is useful](#4-why-this-is-useful)
5. [What "done" means](#5-what-done-means)
6. [How it works: the life of a permit](#6-how-it-works-the-life-of-a-permit)
7. [Architecture](#7-architecture)
8. [Data model](#8-data-model)
9. [Connectors, the Fetcher and the worker](#9-connectors-the-fetcher-and-the-worker)
10. [Discovery in detail](#10-discovery-in-detail)
11. [Phases: steps, deliverables and exit criteria](#11-phases-steps-deliverables-and-exit-criteria)
12. [Operations runbook](#12-operations-runbook)
13. [Records requests and FOIA](#13-records-requests-and-foia)
14. [Manual downloads](#14-manual-downloads)
15. [Rules we never break](#15-rules-we-never-break)
16. [Security](#16-security)
17. [Testing strategy](#17-testing-strategy)
18. [Capacity, cost and timeline estimates](#18-capacity-cost-and-timeline-estimates)
19. [Risks and mitigations](#19-risks-and-mitigations)
20. [Decision log](#20-decision-log)
21. [Future: what this data will be used for (not built here)](#21-future-what-this-data-will-be-used-for-not-built-here)
22. [Future: keeping it fresh (not built here)](#22-future-keeping-it-fresh-not-built-here)
23. [Appendix A: letter templates](#appendix-a-letter-templates)
24. [Appendix B: checklists](#appendix-b-checklists)
25. [Appendix C: references](#appendix-c-references)

---

## 1. Summary

Permits are public records, but the United States has no national permit database. Permits are issued by federal agencies, by many agencies in each of the 50 states, and by tens of thousands of cities, counties, townships and special districts. Each one publishes (or doesn't publish) its permits differently: an open-data API, a vendor permitting portal with a search box, PDF reports on a town website, or paper in a filing cabinet.

This project builds a **backfill pipeline**. "Backfill" means: get all the history, once, up to a fixed date. The pipeline does six things:

1. **Lists every permit issuer** in the US and the permit types each one should have.
2. **Finds where each issuer publishes permits** (we call this *discovery*).
3. **Downloads everything available** up to the as-of date, politely, using one *connector* per software platform.
4. **Stores every downloaded file unchanged** in S3, named by its SHA-256 hash, and records each download as a row in an Iceberg table we call the *manifest*.
5. **Files public records requests and FOIA requests** for whatever is not online, and stores the responses the same way.
6. **Measures completeness** and produces a sign-off report that shows, for every (issuer, permit type) pair, what we have, what is missing, and why.

This project does **not** parse files into clean records, keep the data fresh after the as-of date, or serve the data to users. Those are future projects (sections 21 and 22), and this design leaves room for them.

**Key numbers**

| Fact | Value | Source |
|---|---|---|
| Local governments in the US (2025) | 91,438 | Census Bureau |
| Jurisdictions that issue building permits | about 20,000 | Census Building Permits Survey |
| Share of new private homes built in permit-issuing places | over 98% | Census Building Permits Survey |
| Our estimate: issuers in scope | 25,000 to 30,000 | Our estimate, refine in Phase 1 |
| Our estimate: sources to crawl | 30,000 to 50,000 | Our estimate, refine in Phase 3 |
| Our estimate: raw data, excluding plan sets | 10 to 30 TB | Our estimate, refine in Phase 4 |

---

## 2. Glossary

Read this first. Every other section uses these words.

| Term | Meaning | Example |
|---|---|---|
| **Issuer** | A government body that issues permits | City of Tulsa, OK; US EPA; a county health department |
| **Permit type** | A category from our taxonomy (section 8.4) | `building`, `septic_onsite`, `npdes_discharge` |
| **Cell** | One (issuer, permit type) pair we expect to exist | (Tulsa, `building`) |
| **Source** | One place we can download permits from | Tulsa's Tyler EnerGov portal; EPA's ECHO download page |
| **Platform** | The software a source runs on | Socrata, ArcGIS, Accela, Tyler EnerGov, OpenGov, "a page listing PDFs" |
| **Connector** | Code that knows how to download from one platform | `connectors/arcgis.py` serves every ArcGIS source |
| **Task** | One small unit of download work, stored as a row in Postgres | "Tulsa, permits issued 2019-03-01 to 2019-03-31" |
| **Slice** | The part of a source a task covers | a date window, a page number, one file |
| **Raw object** | One downloaded file, stored unchanged in S3 and named by its hash | `raw/sha256/9f/9f86d081...` |
| **Manifest** | The Iceberg table with one row per download | `raw.fetches` |
| **Host** | A web server we send requests to | `aca-prod.accela.com` (shared by many agencies) |
| **Records request** | A formal request for records under a state public records law | asking a town clerk for a CSV of all permits |
| **FOIA request** | A records request to a federal agency under the Freedom of Information Act | asking the Army Corps of Engineers for permit decisions |
| **As-of date** | The cutoff for this backfill: **2026-11-30** | anything issued later belongs to the freshness project |

---

## 3. Scope: what we are and are not building

### 3.1 In scope

- **All levels of government:** federal agencies, the 50 states, DC, the five inhabited US territories, local governments (counties, cities, towns, townships, special districts) and federally recognized tribal nations.
- **All permit types in our taxonomy** (section 8.4), not just building permits.
- **All history each source has online,** from its earliest record up to the as-of date.
- **Permit-level documents:** permit cards, certificates of occupancy, inspection results, monthly permit reports.
- **Raw files, the manifest, and completeness evidence** for every cell.

### 3.2 Out of scope

| Out of scope | Why | Where it goes |
|---|---|---|
| Parsing PDFs and HTML into structured records | Separate, large problem | Future parsing project (section 21) |
| Cleaning, normalizing, deduplicating permits across sources | Needs parsed records first | Future project |
| Keeping data fresh after 2026-11-30 | Separate system with different needs | Future freshness project (section 22) |
| Serving data through an API or UI | Not needed to finish the backfill | Future project |
| Records the law makes confidential (for example, concealed-carry permits in most states) | We must not try to get them | Cell marked `not_public` |
| Architectural plan sets and drawings, by default | Huge, and often copyright restricted (California requires consent from the designer and the owner to copy plans) | Only where explicitly approved |
| Professional and occupational licenses, business licenses, hunting and fishing licenses | They license people or businesses, not activity at a place | Possible later dataset |

### 3.3 What counts as a "permit"

A **permit** is a government authorization to do something at a place or with a facility: build, demolish, discharge water, emit air pollution, drill a well, occupy a street, hold an event, operate a food establishment, put up an antenna. If you are unsure whether something is a permit, add it to the taxonomy review list (section 8.4) instead of guessing.

### 3.4 What "as of 2026-11-30" means

- **Windowed sources** (we request records by date range): we only request windows that end on or before 2026-11-30.
- **Snapshot sources** (a bulk file or a whole table): we take the whole snapshot. It may contain a few records dated after the as-of date. That is fine. The manifest records exactly when we fetched it (`fetched_at`), and the future parser filters by date.
- The as-of date is **one config value** (`BACKFILL_AS_OF`). Never hard-code it anywhere else.

---

## 4. Why this is useful

- **Nobody has all of it.** Commercial permit aggregators cover a minority of jurisdictions. In mid-2025 the CEO of one of them said the best coverage money could buy was about 15% of permit jurisdictions.
- **Permits are leading indicators.** A permit shows construction, energy, industrial and environmental activity months before it shows up anywhere else.
- **Many products need it:**
  - construction and housing market analytics
  - insurance underwriting (roof replacements, renovations, solar installs)
  - site selection and screening for data centers, solar farms and factories
  - contractor intelligence and lead generation
  - infrastructure and energy project tracking
  - environmental compliance monitoring
  - policy research on housing supply and permitting delays
- **Raw files with provenance are the durable asset.** Because we keep every file exactly as received, plus where and when we got it, any future parser, model or product can be rebuilt from the archive without crawling again, and every value can be traced back to the exact file it came from.

---

## 5. What "done" means

### 5.1 The honest version of "100%"

Public records laws give people the right to **request** records. They do not require agencies to publish them online or offer a bulk download. Some places keep permits on paper. Some records are exempt by law. Some states only answer records requests from their own residents. So we cannot promise "every permit downloaded."

We **can** promise this: **every expected cell is accounted for, with evidence.** For each (issuer, permit type) pair we know whether we have the data, for which years, and if not, exactly why and what we did about it.

### 5.2 Milestone M1: crawl complete (the main deliverable)

M1 is reached when **all** of these are true:

1. **Every cell has a final status** (see the table below) and every status other than `covered` has a written reason.
2. **Every source is finished:** zero tasks in `ready` or `running`; every `dead` task is either fixed and re-run or accepted with a written reason; every Tier 1 completeness check (section 11, Phase 8) passed or was waived in writing.
3. **The ledger balances:** the reconciliation job finds zero raw objects without a manifest row and zero manifest rows without a raw object.
4. **The coverage report is published** and meets the targets in 5.4, or explains each miss.
5. **Every `blocked`, `no_online_source` or `partial` cell has a records request filed** (or a written decision not to file one).

**Cell statuses**

| Status | Meaning | Final? |
|---|---|---|
| `expected` | Created, not searched yet | No |
| `searching` | Discovery is working on it | No |
| `covered` | We downloaded the full available history up to the as-of date | Yes |
| `partial` | We downloaded some years; the missing range is recorded and requested | Yes |
| `blocked` | A source exists but needs a login or CAPTCHA; request filed | Yes |
| `no_online_source` | Nothing online; request filed | Yes |
| `requested` | A records request is filed and open | Yes, for M1 |
| `received` | Records request answered and files ingested | Yes |
| `not_public` | Confidential by law | Yes |
| `not_applicable` | This issuer doesn't issue this permit type | Yes |

### 5.3 Milestone M2: requests resolved

M2 is reached when every records request is fulfilled and ingested, denied (and appealed where worth it), or closed with a reason. Expect M2 to land weeks to months after M1, because agencies set the pace.

### 5.4 Targets

Review these targets at the end of Phase 3, once discovery tells us what is realistic.

| Metric | Target |
|---|---|
| Cells with a final status | 100% (hard requirement) |
| Building-permit cells covered online, weighted by population | 90% or more |
| Federal cells covered, where the agency publishes data online | 100% |
| Federal and state cells covered or requested | 100% |
| Sources passing Tier 1 completeness checks | 99% or more (the rest waived with reasons) |
| Precision audit: sampled sources correctly attributed to issuer and permit type | 98% or more |

---

## 6. How it works: the life of a permit

Three short stories show the whole system. Numbers marked "say" are made up to illustrate the flow.

### 6.1 A city on a vendor portal (Tulsa, OK)

1. **Issuer list.** Tulsa appears in the Census government list and in the Census Building Permits Survey list. We create the issuer `us-ok-city-tulsa`. Our rules say every Building Permits Survey place issues building permits, so we create the cell (Tulsa, `building`) with status `expected`.
2. **Discovery.** The website-crawl finder sees Tulsa's site link to `tulsaok-energovweb.tylerhost.net`. The verify step loads it, confirms it is Tulsa's Tyler EnerGov portal, checks that permits can be searched without an account, and finds the oldest record (say 2009). We create the source `tulsa-ok-energov` with platform `energov`.
3. **Planning.** The EnerGov connector's `plan()` creates one task per month from 2009-01 to 2026-11 (215 tasks).
4. **Downloading.** A worker claims the task "2019-03". The connector searches March 2019. Say the portal reports more results than it will return in one search. The connector answers `SPLIT`, and two smaller tasks (March 1 to 15, March 16 to 31) replace it. Each half fits, so each returns a results file.
5. **Storing.** The Fetcher hashes each response body (say `9f86d0...`), uploads it to `s3://<bucket>/raw/sha256/9f/9f86d0...` with a "write only if this key doesn't exist" header, and writes a manifest row to a staging table. Every 5 minutes the committer moves staged rows into the Iceberg manifest.
6. **Checking.** For each slice, the number of records saved matches the number the portal reported. No month is missing.
7. **Status.** The cell (Tulsa, `building`) becomes `covered` from 2009-01 to 2026-11. If records before 2009 exist only on paper, the cell is `partial` instead, and we file a records request for the missing years.

### 6.2 A county that posts PDFs (Fayette County, GA)

Fayette County publishes "Permits Issued" PDFs, updated weekly, listing the issue date, permit number, address and structure type. Discovery finds the page. The `pdf_listing` connector saves the page, then creates one task per linked PDF, and each PDF is saved to S3. We do not read the PDFs in this project. The future parser will.

### 6.3 A federal bulk download (EPA water discharge permits)

EPA's ECHO site offers bulk downloads of water discharge (NPDES) permit data, refreshed weekly, including permits that states enter into EPA's national system. One `bulk_file` source covers the EPA cell and many state cells at once (this is what the `source_cells` table is for). The connector downloads the zip, the Fetcher hashes and stores it, and those cells become `covered`.

---

## 7. Architecture

### 7.1 The big picture

```mermaid
flowchart TD
    seeds["Seed lists<br/>Census, federal inventory, state handbooks"]
    reg["Issuer registry<br/>and permit taxonomy"]
    cells["Expected cells<br/>(issuer x permit type)"]
    disc["Discovery finders"]
    ver["Verify"]
    src[("sources")]
    gap["Gap queue"]
    rr["Records requests<br/>and manual ingest"]
    plan["Planner"]
    tasks[("tasks")]
    work["Workers and connectors"]
    s3[("S3 raw/sha256")]
    stg[("manifest staging")]
    com["Committer"]
    ice[("Iceberg raw.fetches")]
    chk["Completeness checks<br/>and coverage report"]

    seeds --> reg --> cells --> disc --> ver
    ver -- verified --> src
    ver -- not found or blocked --> gap
    gap -- try next finder --> disc
    gap -- offline or blocked --> rr
    src --> plan --> tasks
    tasks -- claim --> work
    work -- new tasks --> tasks
    work --> s3
    work --> stg
    work -- gone or blocked --> gap
    rr --> s3
    rr --> stg
    stg --> com --> ice
    ice --> chk
    chk -- update statuses --> cells
```

Read it top to bottom:

1. **Seed lists** tell us who issues permits. We load them into the **issuer registry**.
2. **Rules** turn issuers into **expected cells**: the checklist of (issuer, permit type) pairs that should exist.
3. **Discovery** looks for a source for every cell, and **verify** confirms each one.
4. Verified sources go into the **`sources`** table. Anything not found or blocked goes to the **gap queue**, which either tries the next finder or files a **records request**.
5. The **planner** turns each source into its first **tasks**.
6. **Workers** claim tasks and run the right **connector**. Connectors can create more tasks (next page, smaller date window, one task per PDF).
7. Every response goes to **S3** (unchanged, named by its hash) and gets a row in **manifest staging**.
8. The **committer** moves staged rows into the **Iceberg manifest** in batches.
9. **Completeness checks** read the manifest and task counts, and update cell statuses.

### 7.2 Components

| Component | What it does | How it runs |
|---|---|---|
| **Postgres** (AWS RDS) | Holds everything that changes: issuers, cells, sources, tasks, host limits, manifest staging, records requests | Managed database |
| **Discovery** | Finds candidate sources and verifies them | Tasks in the `discovery` lane, run by the same workers |
| **Planner** | Turns a verified source into its first tasks | In the verification transaction. Use `permits sources plan --all` to recover active sources without tasks. |
| **Workers** | Claim tasks, run connectors, record outcomes | Kubernetes Deployments, one per lane: `http`, `browser`, `discovery` |
| **Connectors** | Platform knowledge: how to search, page and split | Python modules, one per platform |
| **Fetcher** | Shared HTTP client: politeness, retries, validation, saving to S3 and staging | Python library used by every connector |
| **S3 raw prefix** | Immutable downloaded files, named by SHA-256 | `s3://<bucket>/raw/` |
| **Committer** | Moves staged manifest rows into Iceberg every 5 minutes | Kubernetes CronJob |
| **Reaper** | Returns tasks whose worker died (expired lease) to `ready` | Kubernetes CronJob, every minute |
| **Reporter** | Computes progress and coverage metrics | Kubernetes CronJob, hourly |
| **Iceberg catalog** | Keeps track of Iceberg table metadata | AWS Glue Data Catalog (prod); pyiceberg SQL catalog on Postgres (local) |
| **Query engine** | SQL over the manifest | Amazon Athena (prod); DuckDB (local) |
| **CLI `permits`** | Every operator action: load, discover, plan, retry, ingest, report | Runs on a laptop or an admin pod |
| **Dashboards** | Progress, coverage, errors | Grafana reading Postgres and Prometheus |

### 7.3 The ten rules of the design

These are the rules that keep the system correct. Every code review checks them.

1. **Raw is immutable.** Nothing under `raw/` is ever modified or deleted. A bucket policy enforces it.
2. **Files are named by their content.** The key is `raw/sha256/<first 2 hex chars>/<sha256 of the body bytes>`. The same bytes always get the same key, so storing a file twice is impossible.
3. **Bytes first, then the ledger row.** Upload to S3 first. Only after the upload succeeds, write the manifest row. A manifest row must never point at a missing file.
4. **Tasks may run twice, and that's fine.** If a worker dies, its task runs again. Because files are content-addressed and every manifest row has a unique `fetch_id`, running a task twice is harmless. Don't build "exactly once" machinery.
5. **Connectors only know their platform.** They never talk to S3, Postgres or the network directly. They use the Fetcher and return a Result.
6. **Politeness is global.** Every request to a host goes through that host's budget in Postgres, no matter which worker sends it.
7. **Never mark doubtful work as done.** Validate every response. If in doubt, return `RETRY` or `BROKEN`, never `DONE`.
8. **Everything has provenance.** Every raw file traces back to a fetch (URL, time, task, connector version) or to a person (manual or records-request ingest, with their name and a note).
9. **The as-of date is config.** One setting, `BACKFILL_AS_OF`.
10. **Boring technology.** Postgres, S3, Iceberg, Python. No Kafka, no Temporal, no Spark in this project. Add them later only if a measured problem demands it.

### 7.4 Technology choices

| Need | Choice | Why |
|---|---|---|
| Language | Python 3.12 | Best ecosystem for HTTP, scraping, browsers and Iceberg |
| Packaging | uv | Fast, reproducible lock file |
| CLI | Typer | Simple, typed CLIs |
| Config | pydantic-settings | Typed settings from environment variables |
| HTTP | httpx | Timeouts, streaming, HTTP/2, easy to mock |
| Browser (only when needed) | Playwright (Chromium) | Reliable headless browser for JavaScript-heavy portals |
| Database driver | psycopg 3 with psycopg_pool | Mature Postgres driver |
| Migrations | Alembic, writing plain SQL | Versioned schema changes |
| Object storage | boto3 against S3 | Conditional writes and checksums |
| Iceberg | pyiceberg with pyarrow | Native Python appends to Iceberg tables |
| Catalog and SQL | AWS Glue and Athena (prod); pyiceberg SQL catalog and DuckDB (local) | No servers to run in prod; everything runs on a laptop |
| Logging and metrics | structlog (JSON logs), prometheus-client | Searchable logs, standard metrics |
| Tests | pytest, respx (HTTP mocks), hypothesis (property tests) | Fast, deterministic tests |
| Quality | ruff (lint and format), mypy (types) | Catch mistakes early |
| Infrastructure | Terraform, Docker, Kubernetes (EKS) | Repeatable environments |
| Dashboards | Grafana | Reads Postgres and Prometheus directly |

### 7.5 Environments

| Environment | Purpose | Postgres | Object storage | Catalog |
|---|---|---|---|---|
| `local` | Development and tests | Docker Postgres 16 | MinIO in Docker | pyiceberg SQL catalog (on the same Postgres) |
| `staging` | Integration tests against a handful of real, low-traffic sources | Small RDS | Separate S3 bucket | Glue database `permits_staging` |
| `prod` | The backfill | RDS sized in Phase 3 | Production S3 bucket | Glue database `permits` |

From the repository root, run `docker compose up -d && uv run alembic upgrade head && uv run permits doctor`. Compose starts Postgres 16 and MinIO on loopback and creates the local bucket. The SQL catalog uses the same Postgres database. Iceberg stores its table files under `warehouse/` in MinIO. The local defaults work without an environment file. To override them, copy `.env.example` to `.env` or set process environment variables.

In local mode, the default, every command requires a loopback or `minio` host in `S3_ENDPOINT` and `ICEBERG_CATALOG=sql`.

Doctor requires the second conditional upload to return HTTP 412 on every run. If an emulator accepts it, upgrade the emulator. A separate existence check cannot protect concurrent writes.

Set `PERMITS_ENV=staging` or `PERMITS_ENV=prod` for AWS, along with `DATABASE_URL`, `S3_BUCKET`, `ICEBERG_CATALOG=glue`, `CRAWLER_CONTACT_URL`, and a `USER_AGENT` containing that URL. Omit `S3_ENDPOINT` to use AWS S3. Doctor tests the raw bucket policy with the worker's AWS credentials. For the Iceberg check, supply short-lived committer credentials through the `permits` PyIceberg catalog's `client.access-key-id`, `client.secret-access-key`, and `client.session-token` properties. The existing Glue database is `permits_staging` or `permits`. Run doctor from the worker subnet to observe its egress IP.

### 7.6 Team and roles

| Role | Responsibilities |
|---|---|
| Owner / tech lead | Scope, priorities, sign-off, budget approvals |
| Engineers (2 to 3) | Framework, connectors, discovery, operations |
| Records coordinator | Files and tracks records requests, does manual ingests, keeps the request tracker current |
| Counsel (part time) | Reviews crawling rules, terms-of-use questions, records-request strategy, legal notices |
| On-call (rotating engineer) | Daily dashboard check, triage of dead tasks and broken sources |

---

## 8. Data model

### 8.1 Postgres tables

Postgres holds **small things that change**. Below is the schema in plain SQL. Comments explain each column.

```sql
-- Who issues permits.
CREATE TYPE issuer_level AS ENUM ('federal', 'state', 'territory', 'local', 'tribal');

CREATE TABLE issuers (
  issuer_id        text PRIMARY KEY,          -- stable slug, e.g. 'us-ok-city-tulsa'
  level            issuer_level NOT NULL,
  kind             text NOT NULL,             -- county, municipality, township, special_district,
                                              -- state_agency, federal_agency, tribe
  name             text NOT NULL,
  state_code       char(2),                   -- 'OK'; NULL for federal issuers
  census_gov_id    text,                      -- ID from the Census government list, if any
  fips_place       text,
  fips_county      text,
  population       integer,                   -- used to weight coverage metrics
  website          text,
  parent_issuer_id text REFERENCES issuers,   -- e.g. a state agency points to its state
  seed_source      text NOT NULL,             -- which seed list created this row
  created_at       timestamptz NOT NULL DEFAULT now()
);

-- What kinds of permits exist (loaded from config/taxonomy.yaml).
CREATE TABLE permit_types (
  code        text PRIMARY KEY,               -- 'building', 'septic_onsite', 'npdes_discharge'
  family      text NOT NULL,                  -- 'building_trades', 'environmental_water', ...
  name        text NOT NULL,
  description text NOT NULL
);

-- The checklist: one row per (issuer, permit type) we expect to exist.
CREATE TYPE cell_status AS ENUM (
  'expected', 'searching', 'covered', 'partial', 'blocked',
  'no_online_source', 'requested', 'received', 'not_public', 'not_applicable');

CREATE TABLE cells (
  issuer_id    text NOT NULL REFERENCES issuers,
  permit_type  text NOT NULL REFERENCES permit_types,
  status       cell_status NOT NULL DEFAULT 'expected',
  covered_from date,                          -- earliest date we have
  covered_to   date,                          -- latest date we have (normally the as-of date)
  reason       text,                          -- required for every status except expected, searching, covered
  evidence     jsonb NOT NULL DEFAULT '{}',   -- links to sources, checks, requests
  updated_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (issuer_id, permit_type),
  CHECK (status IN ('expected', 'searching', 'covered') OR reason IS NOT NULL)
);

-- Possible sources found by discovery, before verification.
CREATE TABLE candidates (
  candidate_id   bigserial PRIMARY KEY,
  issuer_id      text REFERENCES issuers,      -- NULL if the finder couldn't tell yet
  url            text NOT NULL,
  finder         text NOT NULL,                -- aggregator, catalog, fingerprint, crawl, search, human
  platform_guess text,
  confidence     real,                         -- 0 to 1
  status         text NOT NULL DEFAULT 'new',  -- new, verified, rejected, needs_review
  reject_reason  text,
  found_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (issuer_id, url)   -- one row per URL, even while the issuer is unknown
);

-- Verified places we download from.
CREATE TYPE source_status AS ENUM ('active', 'paused', 'blocked', 'gone', 'broken', 'done');

CREATE TABLE sources (
  source_id       text PRIMARY KEY,           -- 'tulsa-ok-energov'
  issuer_id       text REFERENCES issuers,    -- who publishes it; NULL only for discovery rows (9.1)
  platform        text NOT NULL,              -- must match a connector, e.g. 'energov'
  config          jsonb NOT NULL,             -- platform-specific: base_url, agency_code, dataset_id
  host            text,                       -- main host, e.g. 'aca-prod.accela.com'; NULL for discovery rows
  status          source_status NOT NULL DEFAULT 'active',
  date_from       date,                       -- earliest data the source has
  date_to         date,                       -- normally BACKFILL_AS_OF
  reported_total  bigint,                     -- what the source says it holds, if it says
  last_success_at timestamptz,
  notes           text,
  created_at      timestamptz NOT NULL DEFAULT now()
);

-- Which cells a source covers. One source can cover many cells (e.g. ECHO covers many states).
CREATE TABLE source_cells (
  source_id   text NOT NULL REFERENCES sources,
  issuer_id   text NOT NULL,
  permit_type text NOT NULL,
  PRIMARY KEY (source_id, issuer_id, permit_type),
  FOREIGN KEY (issuer_id, permit_type) REFERENCES cells (issuer_id, permit_type)
);

-- The work queue.
CREATE TYPE task_status AS ENUM ('ready', 'running', 'done', 'dead', 'blocked', 'split');

CREATE TABLE tasks (
  task_id         bigserial PRIMARY KEY,
  source_id       text NOT NULL REFERENCES sources,
  lane            text NOT NULL DEFAULT 'http',  -- http | browser | discovery
  kind            text NOT NULL,                 -- connector-defined: window, page, file, detail, count
  params          jsonb NOT NULL,                -- e.g. {"from": "2019-03-01", "to": "2019-03-31"}
  params_hash     text NOT NULL,                 -- sha256 of canonical JSON params
  parent_task_id  bigint REFERENCES tasks,
  host            text NOT NULL,
  priority        smallint NOT NULL DEFAULT 100, -- lower number runs first
  status          task_status NOT NULL DEFAULT 'ready',
  attempts        smallint NOT NULL DEFAULT 0,
  max_attempts    smallint NOT NULL DEFAULT 8,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  lease_until     timestamptz,                   -- set while running
  claim_deadline  timestamptz,                   -- fixed for the current claim
  worker_id       text,
  outcome         text,                          -- last Outcome name
  last_error      text,
  expected_count  integer,                       -- records the source said this slice holds
  saved_count     integer,                       -- records we saved for this slice
  reconciliation  jsonb,                         -- independent total and exclusion counts
  created_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz,
  UNIQUE (source_id, kind, params_hash)          -- planning twice never creates duplicates
);
CREATE INDEX tasks_claimable ON tasks (lane, priority, next_attempt_at) WHERE status = 'ready';
CREATE INDEX tasks_running ON tasks (lease_until) WHERE status = 'running';

-- Politeness: one row per web server.
CREATE TABLE hosts (
  host                 text PRIMARY KEY,
  min_interval_ms      bigint NOT NULL DEFAULT 1000,   -- default: 1 request per second
  next_slot_at         timestamptz NOT NULL DEFAULT now(),
  request_in_flight    boolean NOT NULL DEFAULT false, -- survives a sender crash
  paused_until         timestamptz,
  consecutive_failures integer NOT NULL DEFAULT 0,
  notes                text
);

-- Manifest rows wait here until the committer moves them to Iceberg.
CREATE TABLE fetch_staging (
  fetch_id          uuid PRIMARY KEY,
  origin            text NOT NULL,              -- crawler | manual | records_request
  task_id           bigint REFERENCES tasks,    -- NULL for manual and records-request ingests
  task_kind         text,
  task_params       jsonb,
  source_id         text,
  issuer_id         text,
  request_id        bigint,                     -- link to records_requests, if any
  url               text,
  final_url         text,                       -- after redirects
  method            text,
  request_params    jsonb,
  status_code       integer,
  response_headers  jsonb,
  content_type      text,
  bytes             bigint NOT NULL,
  sha256            char(64) NOT NULL,
  s3_key            text NOT NULL,
  fetched_at        timestamptz NOT NULL,
  connector         text,
  connector_version text,
  operator          text,                       -- the person, for manual and records-request ingests
  note              text,
  batch_id          uuid                        -- set by the committer when it claims the row
);
CREATE INDEX fetch_staging_unbatched ON fetch_staging (fetched_at) WHERE batch_id IS NULL;

-- Public records and FOIA requests.
CREATE TYPE request_status AS ENUM (
  'draft', 'filed', 'acknowledged', 'fee_requested', 'fee_paid',
  'partially_fulfilled', 'fulfilled', 'denied', 'appealed', 'closed');

CREATE TABLE records_requests (
  request_id       bigserial PRIMARY KEY,
  issuer_id        text NOT NULL REFERENCES issuers,
  permit_types     text[] NOT NULL,
  date_from        date,
  date_to          date,
  law              text,                       -- 'FOIA' or the applicable state law
  channel          text,                       -- agency_portal | email | mail | muckrock | foia_gov
  requester        text,                       -- the person (or in-state agent) filing
  status           request_status NOT NULL DEFAULT 'draft',
  tracking_number  text,
  filed_at         date,
  due_at           date,                       -- statutory or promised response date
  next_followup_at date,
  fee_quoted_usd   numeric(10,2),
  fee_paid_usd     numeric(10,2),
  letter_sha256    char(64),                   -- the exact letter we sent, stored in raw/
  notes            text,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT records_requests_filing_metadata CHECK (
    status = 'draft' OR (law IS NOT NULL AND channel IS NOT NULL AND requester IS NOT NULL))
);

-- Evidence that each source is complete.
CREATE TABLE completeness_checks (
  check_id      bigserial PRIMARY KEY,
  source_id     text NOT NULL REFERENCES sources,
  check_name    text NOT NULL,                 -- slice_counts, window_coverage, empty_months, ...
  passed        boolean NOT NULL,
  waived_by     text,
  waiver_reason text,
  details       jsonb NOT NULL,
  checked_at    timestamptz NOT NULL DEFAULT now()
);
```

### 8.2 S3 layout

```
s3://<bucket>/
  raw/sha256/9f/9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
  raw/sha256/3a/3a1c...
  warehouse/            <- Iceberg data and metadata files, written by pyiceberg
```

**Rules for `raw/`**

- **The key is the hash.** `sha256` is computed over the response body bytes exactly as our HTTP client delivered them (after it undoes gzip compression). Lowercase hex.
- **Folders don't really exist.** Object storage keys are flat strings; the slashes only look like folders. The `9f/` piece is a two-character shard. S3 no longer needs it for speed (it handles at least 3,500 writes and 5,500 reads per second per partitioned prefix), but it is harmless and makes listing and sampling easier.
- **Write only if absent.** Every upload sends `If-None-Match: *`. If the key already exists, S3 answers `412 Precondition Failed`, which for us means "already stored, success."
- **Set the object's `Content-Type`** from the response. Everything else about the file lives in the manifest.
- **Bucket settings:** versioning on; default encryption (SSE-S3); a bucket policy that denies any upload to `raw/*` without the `If-None-Match` header and denies deletes under `raw/*` for every role except a break-glass role.

### 8.3 The Iceberg manifest

**What it is, simply:** the bucket is a warehouse full of identical boxes with serial numbers (the hashes). The manifest is the inventory ledger that says what is in each box. Without it, `9f86d081...` tells you nothing.

**Table `raw.fetches`**: one row per download.

| Column | Type | Meaning |
|---|---|---|
| `fetch_id` | string | Unique ID of this download |
| `batch_id` | string | Committer batch that wrote this row |
| `origin` | string | `crawler`, `manual` or `records_request` |
| `task_id`, `task_kind`, `task_params` | long, string, string (JSON) | The task and slice that produced this file |
| `source_id`, `issuer_id`, `request_id` | string, string, long | What this file belongs to |
| `level`, `state_code` | string | Copied from the issuer, for filtering (`US` for federal) |
| `url`, `final_url`, `method`, `request_params` | string | Exactly what we asked for |
| `status_code`, `response_headers`, `content_type`, `bytes` | int, string (JSON), string, long | What came back |
| `sha256`, `s3_key` | string | Where the bytes are |
| `fetched_at`, `committed_at` | timestamp (UTC) | When we downloaded it, when it reached the manifest |
| `connector`, `connector_version` | string | Which code fetched it |
| `operator`, `note` | string | The person and their note, for manual and records-request ingests |

**Partitioning:** by `state_code` and by month of `fetched_at`. Queries that filter by state or time only read the files they need.

**Why Iceberg and not a CSV file or Postgres?**

- It is just Parquet files in our bucket, plus metadata that makes them behave like **one SQL table** that Athena, DuckDB and Spark can all query.
- **Writes are all-or-nothing.** A crashed write never leaves half a batch behind.
- **It filters fast** by state, month or source without scanning everything, and you can **add columns later** without rewriting old data.
- **It can answer "what's new since last time?"**, which is exactly what the future parser will ask.
- **Rule of thumb:** Postgres holds small state that changes (sources, tasks). Iceberg holds big history that only grows (every download, and later every parsed record). The manifest will plausibly reach hundreds of millions of rows, which is cheap in Iceberg and painful in Postgres.

**Example queries (Athena)**

```sql
-- Every file we downloaded for one source, in order.
SELECT fetched_at, task_params, url, sha256, s3_key
FROM raw.fetches
WHERE source_id = 'tulsa-ok-energov'
ORDER BY fetched_at;

-- Gigabytes downloaded per state per month.
SELECT state_code, date_trunc('month', fetched_at) AS month, sum(bytes) / 1e9 AS gb
FROM raw.fetches
GROUP BY 1, 2
ORDER BY 1, 2;

-- Everything a records coordinator ingested by hand.
SELECT fetched_at, operator, issuer_id, note, s3_key
FROM raw.fetches
WHERE origin IN ('manual', 'records_request');
```

### 8.4 Permit taxonomy v1

After upgrading the database, run `uv run permits load-taxonomy` from the repository root to insert or update codes from `config/taxonomy.yaml` in one transaction. Codes absent from the file retain their existing rows. The taxonomy is reviewed like code. Each family has codes; each code says which kinds of issuers typically issue it.

| Family | Example codes | Typical issuers |
|---|---|---|
| Building and trades | `building`, `electrical`, `plumbing`, `mechanical`, `roofing`, `solar_pv`, `demolition`, `certificate_of_occupancy` | City, county, township |
| Land use and zoning | `zoning_permit`, `variance`, `conditional_use`, `subdivision_plat`, `site_plan` | City, county |
| Right of way and transportation | `row_encroachment`, `driveway`, `street_cut`, `oversize_overweight` | City, county, state DOT |
| Fire and hazardous materials | `fire_operational`, `fire_construction`, `hazmat_storage` | Fire district, city, state fire marshal |
| Environmental: water | `npdes_discharge`, `stormwater_construction`, `wetlands_404`, `water_quality_401` | EPA, state environmental agency, Army Corps of Engineers |
| Environmental: air | `air_construction`, `air_operating_title_v` | State or local air district, EPA |
| Environmental: waste | `hazardous_waste_rcra`, `solid_waste_facility` | State environmental agency, EPA |
| Health | `food_establishment`, `septic_onsite`, `private_well`, `public_pool` | County or state health department |
| Energy and natural resources | `oil_gas_drilling`, `mining`, `water_rights`, `energy_facility_siting`, `hydropower_license`, `offshore_development_plan` | State agencies, BLM, FERC, BOEM |
| Wildlife | `marine_mammal_incidental_take`, `eagle_take_permit` | NOAA Fisheries, U.S. Fish and Wildlife Service |
| Telecom and aviation | `antenna_structure`, `wireless_license`, `faa_obstruction`, `small_cell` | FCC, FAA, city |
| Events and film | `special_event`, `film` | City |
| Alcohol | `liquor_premises`, `alcohol_basic_permit` | State, city, TTB |

Anything that doesn't fit goes on the review list in the same file, with a proposed decision. The owner approves taxonomy changes.

### 8.5 Config files

Hand-written configuration lives in `config/` and changes only through reviewed pull requests, so every change has an author and a reason.

| File | What it holds | Who edits it |
|---|---|---|
| `config/taxonomy.yaml` | Permit families and codes (8.4) | Taxonomy reviewer |
| `config/rules/US.yaml` | Expectations supported by national evidence, evaluated for every issuer (10.3) | Engineers, from national sources |
| `config/rules/<STATE>.yaml` | Additional expectations and cited exceptions for a state, DC or territory (10.3) | Engineers, from jurisdiction research |
| `config/agencies/<CODE>.yaml` | Agencies found by research: one file per state, DC and territory, plus `US.yaml` for federal agencies the inventory misses (10.2) | Researchers |
| `config/sources/federal.yaml` and `config/sources/states/<STATE>.yaml` | Sources we already know about, with the cells each covers. This is the F1 aggregation registry (10.4). | Engineers |
| `config/fingerprints.yaml` | URL patterns and page markers for each platform (10.5) | Connector authors |
| `config/platforms.yaml` | Platform terms reviews and production acceptance evidence (Appendix B.1) | Connector authors and owner, with counsel for terms |
| `config/records_laws.yaml` | Each state's public records law: deadlines, appeals, residency rules, fees (13.4) | Records coordinator |

For F1, copy the [example source entry](config/sources/states/TEMPLATE.yaml.example) into the applicable federal or state file. Each file has a `sources` list. An entry requires a publishing `issuer_id`, a public `url`, a `platform`, a connector `config` mapping, and a nonempty list of `cells`. Each cell names its own `issuer_id` and `permit_type`. Put every reviewed service area for a publisher and URL in the same entry. Generate the referenced cells before scheduling discovery. The loader ignores files ending in `.example`.

---

## 9. Connectors, the Fetcher and the worker

### 9.1 One connector per platform, not per source

A **source** is just a row of config. A **connector** is code for one platform. About ten connectors serve tens of thousands of sources:

| Connector | Platform | Typical sources |
|---|---|---|
| `bulk_file` | Reviewed static files (zip, CSV, Excel, PDF) at fixed URLs | EPA ECHO downloads, FCC license files, signed permit decisions |
| `socrata` | Socrata (Tyler Data & Insights) open-data portals | Big-city permit datasets |
| `arcgis` | ArcGIS Feature Services | County and city GIS permit layers |
| `ckan` | CKAN open-data portals | Some state and city portals |
| `accela` | Accela Citizen Access portals | Hundreds of cities and counties |
| `energov` | Tyler EnerGov self-service portals | Hundreds of cities and counties |
| `opengov` | OpenGov permitting portals (`*.viewpointcloud.com` and `*.portal.opengov.com`) | Hundreds of towns |
| `pdf_listing` | A web page that links to PDF reports | Small towns and counties |
| `html_table` | A web page with a table of permits | Small towns |
| `directory_index` | A plain file listing (Apache-style directory) | Old state and county archives |

A brand-new site gets new code only if it is truly one of a kind. Aim for less than 5% of sources needing custom code.

Discovery finders (section 10) are written as connectors too. They run in the `discovery` lane and produce candidate sources instead of permit files, so they reuse the same queue, politeness rules and storage. Each finder has one `sources` row (for example `finder-socrata-catalog`, with no issuer), and verify tasks (10.6) run under one `discovery-verify` row. These tasks often call many servers, so each one sets its own `host`; politeness always uses the task's host.

### 9.2 The connector interface

```python
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Protocol


class Outcome(str, Enum):
    DONE = "done"  # slice fully saved and validated
    RETRY = "retry"  # temporary problem; try again later
    SPLIT = "split"  # too big; replaced by the smaller tasks in next_tasks
    BLOCKED = "blocked"  # confirmed access barrier or third consecutive plain 403
    GONE = "gone"  # 404/410, dead domain, moved: needs rediscovery
    BROKEN = "broken"  # the page or API changed shape: the connector needs a fix


@dataclass(frozen=True)
class TaskSpec:
    kind: str  # "window", "page", "file", "detail", "count"
    params: dict[str, Any]  # {"from": "2019-03-01", "to": "2019-03-31"}
    lane: str = "http"  # "http", "browser" or "discovery"
    host: str | None = (
        None  # defaults to the source's host; set it when tasks call many servers
    )
    priority: int = 100
    expected_count: int | None = None  # if the source already told us the slice size
    scope: Literal["source", "item"] = "source"


@dataclass
class ProbeResult:
    ok: bool
    platform: str
    config: dict[str, Any]  # normalized config for the sources table
    access: str  # "public", "login_required" or "captcha"
    issuer_hint: str | None  # name the site shows, used to confirm the issuer
    earliest_date: str | None
    reported_total: int | None
    notes: str = ""


@dataclass
class Result:
    outcome: Outcome
    next_tasks: list[TaskSpec] = field(default_factory=list)
    saved_count: int | None = None  # records saved by this task, if countable
    expected_count: int | None = None  # records the source said this slice holds
    note: str = ""  # required for every outcome except DONE
    retry_after_s: int | None = None
    candidates: list["Candidate"] = field(
        default_factory=list
    )  # discovery finders only
    reconciliation: dict[str, int] | None = None


class Connector(Protocol):
    platform: str  # "arcgis"
    version: str  # bump on any behavior change, e.g. "2026.12.1"

    def probe(self, url: str, fetch: "Fetcher") -> ProbeResult: ...
    def plan(self, source: "Source") -> list[TaskSpec]: ...
    def run(self, task: "Task", fetch: "Fetcher") -> Result: ...
```

- `probe()` is used by discovery's verify step: "is this URL one of mine, is it public, how big is it?"
- `plan()` breaks a source into its first tasks.
- `run()` does one task and says what happened.

### 9.3 What the framework does with each outcome

The connector sets the scope when it creates the task. A root listing represents the source. Each PDF linked on that listing represents one item. The queue applies one Strategy table keyed by the persisted scope and resolved outcome. A task keeps its scope across retries, duplicate enqueues, browser transfers and operator recovery. The [connector inventory](docs/connectors/README.md) lists the scope for each producer.

| Outcome | Source-scoped task | Item-scoped task |
|---|---|---|
| `DONE` | Mark done, enqueue any child tasks, record success | Same, and clear the source's item failure streak |
| `SPLIT` | Mark split and enqueue the children that cover the parent | Same, and clear the streak |
| `RETRY` | Schedule another attempt, or mark dead at exhaustion | Same. Only exhaustion counts toward the source streak |
| `BLOCKED` | Mark task and source blocked. Block the linked cells and draft one request per affected issuer | Mark the task dead with outcome blocked |
| `GONE` | Mark the task dead and the source gone. Schedule rediscovery for its publisher | Mark the task dead with outcome gone |
| `BROKEN` | Mark the task dead and the source broken. Notify `permits_source_broken` with the trigger task ID | Mark the task dead with outcome broken |

Each source counts consecutive terminal item failures of the same kind in commit order. A different kind starts a new streak at one. The tenth matching failure applies that source verdict once. Ten exhausted items stop the source as broken. An operator resume retains the streak. Ordinary retries, refunded claims, duplicate finishes and cancelled siblings do not count.

F4 and F5 each share a scheduling source across independent issuers. Their item failures remain visible in task reports and leave other issuers eligible for work.

The source stop closes all ready and running siblings in the same transaction. Each cancelled sibling records `source_stopped` and the triggering task ID. Only a source transition applies its drafts, rediscovery or notification. A blocked source with a known publisher and no linked cells produces a draft with an empty permit-type list. The coordinator supplies the law, channel and requester before filing.

The shared discovery verifier also records each candidate's access decision. A confirmed barrier on a candidate can block the cells named by that probe and draft a request under the discovery rules. A failed PDF download carries no such verification decision.

If verification is on hold, a finder can still finish. Its new candidates retain the verification parameters and the originating task ID. Discovery enqueues that work when the verifier is active again.

Configure a finder's route on its issuerless source, for example `{"issuer_task":{"kind":"issuer_search","host":"catalog.example.org"}}`. A source loss with a known publisher and no usable route creates a pending rediscovery episode. Discovery registration and the discovery worker pick up pending episodes. The jobs for one loss share a stable `rediscovery_id`. A loss without a publisher needs no rediscovery.

The built-in finders accept `issuer_search` for a loss episode. Registration repairs an obsolete built-in task kind and preserves a valid configured route.

Dead items remain visible in `permits tasks list --status dead` and fail Tier 1 `task_states`. When the source drains, its cells show partial coverage and list missing item IDs, parameters and reasons. A source that stops as broken or gone also contributes those gaps. A cell blocked by an access barrier keeps its blocked status. An operator can accept a failure episode at signoff. Acceptance preserves the missing-item evidence.

### 9.4 Example: date windows that split themselves

Many portals only return a limited number of results per search. This is the core logic, written once in a shared helper and reused by every portal connector:

```python
def run_window(task, fetch, connector) -> Result:
    window = Window.from_params(task.params)  # 2019-03-01 .. 2019-03-31
    total = connector.count(fetch, window)  # one request; the response is saved
    if total > connector.max_results and window.days > 1:
        left, right = window.halves()
        return Result(
            Outcome.SPLIT,
            next_tasks=[left.spec(), right.spec()],
            note=f"{total} results > cap {connector.max_results}",
        )
    if total > connector.max_results:  # a single day is still too big
        return Result(
            Outcome.BROKEN,
            note="one day exceeds the cap; needs a second split dimension",
        )
    rows = connector.export(fetch, window)  # e.g. the portal's CSV export; saved
    if rows != total:
        return Result(
            Outcome.RETRY, note=f"exported {rows} rows, portal reported {total}"
        )
    return Result(Outcome.DONE, saved_count=rows, expected_count=total)
```

For example, Accela Citizen Access can export search results as CSV, and the export contains every matching record, not just the pages shown on screen (where the agency has the export turned on). For ArcGIS layers, the connector pages through results; a response flag called `exceededTransferLimit` says whether more records remain, and ArcGIS Server returns 1,000 results per query by default.

Socrata and ArcGIS also plan one `undated` root for rows where the selected
date field is null. For example, a pending application belongs here when the
source uses an issue date and the permit has yet to be issued.
The shared window helper counts the slice, divides it into disjoint ID ranges
when it exceeds the cap, and exports each range. Tier 1 requires a completed
undated slice even when its count is zero.

The undated root has item scope. A malformed null-date response leaves independently
collectible dated work eligible. The reconciliation root checks the whole source
and has source scope.

A separate `reconcile` task counts the whole source, the rows before
`date_from`, and the rows after the last day of `BACKFILL_AS_OF`. It stores
all three counts together. Tier 1 adds the two exclusions to the dated and
undated rows saved and compares the sum with the unfiltered count. Rows between
an earlier `date_to` and the cutoff will expose a gap in this comparison.
If the source has no usable date field or date range, the connector collects
a whole snapshot and checks its saved rows against the unfiltered count.
Raw snapshots retain null and post-cutoff dates. Equal counts establish row
coverage for a stable source. Publishers can change records between requests.
An oversized Socrata snapshot splits on the ordered row ID before exporting.
Each child retains its ID bounds on retry. Tier 1 checks the child ranges and
their combined row count against the root. PDF and directory listings record
skipped links by reason in the Tier 1 `task_states` check's `details.excluded_links_by_reason`.
These counts describe links on listing pages. One link can lead to many records.
When a PDF page contains a malformed report link or an unusable continuation,
the valid report tasks still run. A separate failed item identifies the listing
for review and keeps the affected cell's missing-item evidence.
CKAN packages likewise retain usable downloads when one resource descriptor is
malformed. The failed item records the package task, resource position and reason.
An identity or resource-count mismatch invalidates the package itself.

### 9.5 Rules for writing a connector

1. Only talk to the outside world through the `fetch` object.
2. Never write to S3 or Postgres yourself.
3. Every non-`DONE` result has a human-readable `note`.
4. Validate every response (section 9.6). If anything looks off, return `RETRY` or `BROKEN`.
5. `SPLIT` children must exactly cover the parent's slice.
6. Prefer the cheapest path: a bulk export beats paging, paging beats one detail page per permit, detail pages beat a browser.
7. Use the browser lane only when there is no other way.
8. Bump `version` whenever behavior changes.
9. Ship fixtures (recorded responses) for every outcome, and pass the connector verification suite (Appendix B).
10. Keep it small. A connector over about 400 lines usually means shared logic belongs in a helper.

### 9.6 The Fetcher

Connectors call `fetch.get(...)`, `fetch.post(...)`, or (browser lane only) `fetch.browser()`. A robots gate (Proxy) checks the fetch policy before each outbound request, including redirects and browser resources.

- `crawl` is the default for new platforms. It applies to PDF listings, HTML tables, directory indexes, vendor portals, website crawling, and unidentified pages fetched during verification.
- `published_data` applies to Socrata, ArcGIS, CKAN, reviewed bulk downloads, and the catalog finders. These requests skip robots and follow the published API or download terms. Each declaration has a documentation link in its platform's file under `docs/connectors/`. Verification switches to the identified connector's policy for its probe.

For a crawl request, workers share a Postgres robots cache keyed by scheme, hostname, and port. One worker refreshes a stale origin while other tasks postpone. Each robots request and redirect takes a slot on the host it contacts. A redirect of the robots file supplies rules for the original origin. A redirect of a page requires checking the destination origin's rules. [RFC 9309](https://www.rfc-editor.org/rfc/rfc9309.html#section-2.3.1)

| Result of fetching robots.txt | Gate decision |
|---|---|
| 2xx | Read up to 500 KiB of decoded bytes and cache the policy. Archive complete files unchanged. If the read stops at the limit, keep the prefix in Postgres and stage a raw file only when the response is known to be complete. Match groups against the leading product name in `USER_AGENT`. HTML and bodies with no usable rules allow crawling. |
| Redirect | Follow up to five hops. If another redirect follows, treat the file as unavailable and allow crawling. |
| 4xx except 429 | Allow crawling, including when robots.txt returns 401 or 403. |
| 429, 5xx or a network failure | Withhold the page request and retry the task. Recheck after the 24-hour cache interval or a longer `Retry-After`. Keep retrying under the task's attempt budget even if the origin has been unreachable for 30 days. |

Rules and unavailable results expire after 24 hours. A failed refresh counts as a retry. A task encountering a cached failure postpones without spending an attempt. A matching `Crawl-delay` raises the hostname's shared `min_interval_ms`, rounded up to the next millisecond. A later, shorter delay keeps the existing interval. A disallowed path raises `BlockedError` with reason `robots`. A source-scoped denial blocks the source and drafts a records request. An item-scoped denial ends that task under the existing item-failure rules.

Run `uv run alembic upgrade head` before starting the new workers. Migration `0013_robots_cache` adds the shared cache. Migration `0014_host_interval` widens the host interval to support delays longer than 24.8 days. Earlier workers still use the old portal-only check. Drain them before relying on crawl coverage across the fleet. Before downgrading, stop workers that use the cache and review any host intervals that exceed the old integer range.

After the gate permits a request, the Fetcher takes these steps:

| Step | What happens |
|---|---|
| 1. Reserve a slot | Asks Postgres for the next allowed send time for this host (9.7) and waits until then. If the wait would exceed 60 seconds, it gives the task back and postpones it without counting an attempt. |
| 2. Send | Send the crawler contact in the User-Agent. Allow 10 s to connect and 60 s between reads. Spool large responses to disk. Require at least 1 KiB/s of wire progress over each measured 60-second body interval. Follow at most five redirects within the remaining task budget. |
| 3. Retry transport errors | Up to 2 quick retries for connection resets and timeouts, then raises a temporary error. |
| 4. Classify | An interstitial challenge, including a `cf-mitigated: challenge` response or a 403/503 challenge page, is blocked as CAPTCHA. A 401, recognized login or robots denial is blocked. A plain 403 retries and resolves to blocked on its third consecutive observation on the same task. A 404 or 410 is gone. A 429 or ordinary 503 is rate limited (read `Retry-After`). Other 5xx responses are temporary. |
| 5. Validate content | On success, require the content requested by the connector, such as report links, permit rows, a PDF signature or JSON keys. A public page can include a staff login or a contact-form CAPTCHA. If the expected content is missing, diagnose a login form or interactive CAPTCHA as blocked, a server error message as temporary, and other unexpected content as a shape error. Loading reCAPTCHA v3 alone does not establish an access barrier. |
| 6. Save | Hash the decoded body and write to `raw/sha256/<aa>/<hash>`. At 64 MiB use multipart. PutObject and CompleteMultipartUpload require `If-None-Match: *`. A 412 confirms the key exists. A conditional conflict retries a PUT or restarts a multipart upload with a fresh upload ID. |
| 7. Stage | Insert a `fetch_staging` row (URL, params, status, headers, hash, size, task, connector version). |
| 8. Count | Updates the host's failure counter (reset on success, increment on failure; 10 failures in a row pauses the host for an hour). |

The S3 client uses standard retries with five total attempts per SDK request. A 409 conditional conflict allows up to five attempts at the write. Multipart completion conflicts require a new upload ID and retransmission of all parts. If cleanup fails, the worker logs the upload ID and the seven-day lifecycle rule can reclaim the parts. A staging row is written only after the object exists.

Errors map to outcomes automatically, so connectors stay short:

| Fetcher error | Outcome |
|---|---|
| `TemporaryError`, `RateLimitedError` | `RETRY` |
| `BlockedError` (401, confirmed access barrier) | `BLOCKED` |
| Plain HTTP 403 | `RETRY` on the first two observations, subject to the attempt budget. The third resolves to `BLOCKED`. |
| `GoneError` (404, 410, dead domain) | `GONE` |
| `ShapeError` (missing fields, wrong content type, count mismatch) | `BROKEN` |
| `HostBusyError` (the host's next free slot is more than 60 seconds away) | Not an outcome: the task goes back to `ready` for that time without using up an attempt (9.7) |
| Any other exception (a bug) | `RETRY`, with an alert; becomes `dead` after `max_attempts` |

### 9.7 The task queue in Postgres

**Claiming a task.** `FOR UPDATE SKIP LOCKED` lets many workers claim at the same time without ever grabbing the same row.

```sql
WITH next_task AS (
  SELECT t.task_id,
         now() + make_interval(secs => coalesce(
           (%(task_budgets)s::jsonb -> s.platform ->> t.kind)::integer,
           %(max_claim_seconds)s)) AS claim_deadline
  FROM tasks t
  JOIN sources s ON s.source_id = t.source_id
  JOIN hosts   h ON h.host = t.host
  WHERE t.lane = %(lane)s
    AND t.status = 'ready'
    AND t.attempts < t.max_attempts
    AND t.next_attempt_at <= now()
    AND s.status = 'active'
    AND (h.paused_until IS NULL OR h.paused_until <= now())
    AND h.next_slot_at <= now() + interval '5 seconds'
  ORDER BY t.priority, t.next_attempt_at
  LIMIT 1
  FOR KEY SHARE OF s SKIP LOCKED FOR UPDATE OF t SKIP LOCKED
)
UPDATE tasks t
SET status = 'running',
    attempts = t.attempts + 1,
    worker_id = %(worker_id)s,
    claim_deadline = next_task.claim_deadline,
    lease_until = LEAST(now() + interval '15 minutes', next_task.claim_deadline)
FROM next_task
WHERE t.task_id = next_task.task_id
RETURNING t.*;
```

Each claim gets a new deadline. A connector can declare `task_budgets` in seconds by task kind. Other kinds use `MAX_CLAIM_SECONDS`, which defaults to 3,600. File tasks on bulk files, PDF listings and directory indexes, CKAN resource tasks, and discovery verification tasks get six hours. Verification can download a representative file before it schedules collection.

The Fetcher shares the claim budget across requests, redirects, retries and host waits. It reserves up to five minutes for validation, hashing, upload and staging. A worker heartbeats every five minutes while the connector runs. Neither a new request nor a heartbeat resets the claim deadline.

Claims take a key-share lock on the source, which allows claims while siblings finish. A source stop takes an exclusive row lock before changing status and closing siblings.

Drain producers and workers before applying migration `0012_task_scope`. It classifies existing tasks by platform, kind, parameters and parent, retaining their deduplication keys. It reports ambiguous task IDs and closes open work on failure-stopped sources. For legacy cancellations, `stopped_by_task_id` stays null when the original trigger cannot be identified. Before downgrading, dispatch pending rediscovery episodes and deferred candidate verifications, then drain the new workers. The migration checks both queues before removing them.

Downgrading drops the scope, counters, cancellation links and recorded resume reasons. Export those fields first if you need their audit history. Cancelled tasks stay dead until an operator recovers them.

If claims get slow because many ready tasks belong to busy hosts, claim in two steps: first pick a host whose slot is free, then pick a task for that host.

**Spacing actual sends.** Each worker keeps a `Hosts(...).sending()` scope open across Fetchers, using a third dedicated Postgres connection for host gates. Before sending, it takes a session advisory lock for the request host. Under the lock, Postgres calculates the remaining wait and sets a durable in-flight flag. The worker waits that duration on a monotonic timer. After response headers arrive, it advances the next slot and retains the lock for a full minimum interval measured by a monotonic timer. A background thread then clears the flag and releases the lock. Body downloads and requests to other hosts can proceed during this cooldown. Redirects and transport retries acquire a slot for each new request.

Shutdown or a crash releases the session lock while leaving unfinished cooldown markers set. The next owner sees the in-flight flag and waits a fresh full minimum interval. Recovery intervals longer than 60 seconds run in the background while the task is postponed. Repeated deferrals keep the same retry time. A busy host returns a retry time to the worker, which postpones the task and refunds its attempt. Apply migration `0004_host_send_gate` and drain all earlier sender versions, including those that release the lock at response headers, before deploying monotonic cooldown workers. Drain the new workers before rolling back to an older sender or removing the migration.

**Heartbeat.** Long tasks extend their lease every five minutes. For a heartbeat, finish, postponement or browser handoff, the queue locks the owned task before comparing the database clock to its fixed deadline. If the deadline passed while waiting for the lock, the operation returns false and the reaper recovers the task. The following sketches assume the ownership locks have been acquired.

```sql
UPDATE tasks
SET lease_until = LEAST(clock_timestamp() + interval '15 minutes', claim_deadline)
WHERE task_id = %(task_id)s AND worker_id = %(worker_id)s AND status = 'running'
  AND claim_deadline = %(claimed_deadline)s AND attempts = %(claimed_attempt)s
  AND clock_timestamp() < claim_deadline;
```

**Finishing a task.** The queue locks the source before it accepts a terminal task result. One transaction checks claim ownership, applies the policy for the persisted task scope, inserts children with `ON CONFLICT (source_id, kind, params_hash) DO NOTHING`, and commits the side effects from §9.3. A stale finish returns false. The task holds its plain-403 count across leases. An accepted observation other than a plain 403 clears the count. Lease expiry, host postponement and browser transfer provide no new HTTP observation.

Compute `next_status` from section 9.3 and the claimed attempt count.
For a retry that returns to `ready`, supply its backoff timestamp as
`retry_at`. Otherwise supply NULL. Run this update before inserting children
or applying source and host effects. Roll back if it returns no row.

```sql
UPDATE tasks
SET status = %(next_status)s, outcome = %(outcome)s,
    next_attempt_at = COALESCE(%(retry_at)s, next_attempt_at),
    finished_at = CASE WHEN %(next_status)s::task_status = 'ready' THEN NULL ELSE now() END,
    worker_id = NULL, lease_until = NULL, claim_deadline = NULL
WHERE task_id = %(task_id)s AND worker_id = %(worker_id)s AND status = 'running'
  AND claim_deadline = %(claimed_deadline)s AND attempts = %(claimed_attempt)s
RETURNING task_id;
```

**Reaper.** Runs every minute. It releases expired claims for another attempt or records a dead task at exhaustion. A final expired item lease counts toward the same source streak as an exhausted item retry.

**Postpone.** When the Fetcher raises `HostBusyError`, the worker hands the task back without using up an attempt:

```sql
UPDATE tasks
SET status = 'ready', attempts = attempts - 1, worker_id = NULL, lease_until = NULL,
    claim_deadline = NULL, next_attempt_at = %(send_at)s
WHERE task_id = %(task_id)s AND worker_id = %(worker_id)s AND status = 'running'
  AND claim_deadline = %(claimed_deadline)s AND attempts = %(claimed_attempt)s
  AND clock_timestamp() < claim_deadline;
```

**Retry backoff.** After failed attempt 1: 1 minute. Then 5 minutes, 30 minutes, 2 hours, 6 hours, 12 hours, 24 hours. After attempt 8: `dead`. Add plus or minus 20% random jitter so retries don't arrive in waves.

**Operator reopen.** Reopen gives eligible terminal tasks a fresh attempt budget, clears their plain-403 counts and makes them due immediately. It retains split parents. Reactivate a repaired source before reopening its tasks. `permits sources resume SOURCE --reason REASON` requires a nonblank reason for a gone or blocked source and records it on the source status event.

### 9.8 The worker loop

```python
while not shutting_down:
    task = queue.claim(lane=LANE, worker_id=WORKER_ID)
    if task is None:
        time.sleep(1)
        continue
    with lease_heartbeat(task):
        connector = registry[task.source.platform]
        try:
            result = connector.run(task, fetcher_for(task))
        except HostBusyError as e:  # next free slot is over 60 s away
            queue.postpone(
                task, until=e.send_at
            )  # back to ready; the attempt isn't counted
            continue
        except (TemporaryError, RateLimitedError) as e:
            result = Result(Outcome.RETRY, note=str(e), retry_after_s=e.retry_after_s)
        except BlockedError as e:
            result = Result(Outcome.BLOCKED, note=str(e))
        except GoneError as e:
            result = Result(Outcome.GONE, note=str(e))
        except ShapeError as e:
            result = Result(Outcome.BROKEN, note=str(e))
        except Exception as e:  # a bug: retry, alert, eventually dead
            log.exception("connector_crash", task_id=task.task_id)
            result = Result(Outcome.RETRY, note=f"unexpected error: {e!r}")
    queue.finish(task, result)  # one transaction, ownership-checked
```

On `SIGTERM` (a deploy or scale-down), the worker finishes its current task and exits. If it is killed instead, the reaper returns the task to `ready` once the lease expires.

Unexpected claim, dispatch or finish errors increment `permits_worker_errors_total`. The worker logs the task ID when it owns a claim and backs off before trying again. Shutdown interrupts that wait.

### 9.9 The committer

Many workers committing to Iceberg every few seconds would collide constantly (each commit swaps the table's metadata pointer) and leave millions of tiny files. So workers write to `fetch_staging` in Postgres, and **one** committer moves rows into Iceberg in batches.

1. **Lock.** Take a Postgres advisory lock so only one committer runs. The CronJob also uses `concurrencyPolicy: Forbid`.
2. **Recover.** For each `batch_id` already set in `fetch_staging` (left over from a crash): if an Iceberg snapshot's summary contains that `batch_id`, the append happened, so delete those staging rows. If not, append them now (step 4), then delete them.
3. **Claim.** Mark up to 50,000 unbatched rows with a new `batch_id`, oldest first. Commit.
4. **Append.** Build a pyarrow table from the batch (adding `level` and `state_code` from `issuers` and `committed_at`), then append it to `raw.fetches` with `batch_id` stored in the snapshot properties.
5. **Delete.** Delete the batch's staging rows. Commit.

This gives exactly-once rows in Iceberg even if the committer crashes at any point. Keep Iceberg snapshots for at least 7 days so recovery can always find recent batch IDs. Run Athena's `OPTIMIZE ... REWRITE DATA` weekly to merge small files.

### 9.10 Reconciliation

Turn on **S3 Inventory** (a daily Parquet listing of every object) for `raw/`, and run a weekly Athena query comparing it with the manifest. Exclude the fixed diagnostic object `raw/_doctor/v1/conditional` from the comparison. Doctor uses the same bytes on every run. Its deletion check targets the reserved, unwritten key `raw/_doctor/v1/delete-denied`.

- **Manifest rows whose object is missing:** must be zero. Any other number is a severity-1 bug.
- **Objects with no manifest row ("orphans"):** expected in small numbers. They happen when a worker uploads the bytes and dies before staging the row. Usually the task re-runs, gets the same bytes, sees `412`, stages the row, and the orphan disappears. Orphans that remain (because the source changed between runs) are harmless; list them in the weekly report and leave them in place, because raw is immutable.

---

## 10. Discovery in detail

### 10.1 What discovery produces

- `issuers`: everyone who could issue permits.
- `cells`: which permit types each issuer should have.
- `candidates`: possible sources, before verification.
- `sources` and `source_cells`: verified places to download from, and which cells each covers.
- An updated status on every cell.
- The planned ladder adds a per-cell attempt history and one queue for decisions that need a person. Each attempt records its episode, finder, UTC run time, outcome, candidate count and evidence.

You can't search directly for "all permit sources." First list everyone who **issues** permits, decide what each **should** have, then look for where each one publishes them.

### 10.2 Step 1: the issuer universe

| Level | Seed list | What we take from it |
|---|---|---|
| Local | Census Organization Public Use File (2025), a database of every US state and local government and its major agencies | Counties, municipalities, townships and special districts, with Census IDs. School districts are dropped (they don't issue permits). |
| Local | Census Building Permits Survey place list | Match each permit office to its issuer for the national building expectation. The frame includes some places that use zoning permits for residential construction. [Census survey methodology](https://www.census.gov/construction/bps/methodology.html) |
| All | CISA's official list of `.gov` domains (updated daily, includes city, county, tribal and special district domains) | Official websites, matched to issuers by name, city and state. Many governments use `.us`, `.org` or `.com` instead, so expect gaps. |
| Federal | Federal Environmental Review and Authorization Inventory (a spreadsheet of common federal permits and approvals, and the agency and bureau that issues each) | Federal issuers and their permit types |
| Federal | Our own short list of agencies the inventory doesn't cover (for example, FCC licenses) | Remaining federal issuers |
| State | State permit handbooks and agency catalogs. Some are required by law: Texas must compile a comprehensive list of state permits a business might need. Washington's Regulatory Handbook covers local, state and federal permits but says it is not complete. | State agencies and their permit types |
| Tribal | The Bureau of Indian Affairs' annual Federal Register list of federally recognized tribes | Tribal nations |
| Territories | Manual research | Territorial agencies |

**Every seed file is itself ingested into `raw/`** with the manual-ingest command (section 14), so the issuer list has provenance like everything else.

Federal and state seeding is mostly manual research: dozens of federal agencies and a few hundred to a thousand state agencies. Budget days, not months. Local seeding must be automated. Research results go in `config/agencies/<CODE>.yaml` (8.5) and load with `permits issuers load research`; the handbooks and lists they came from are ingested into `raw/` like any other seed.

### 10.3 Step 2: rules turn issuers into cells

`permits cells generate` evaluates `config/rules/US.yaml` for every issuer. Each matched Census Building Permits Survey place gets an expected `building` cell. Discovery still has to establish who publishes records and which years they cover.

The generator then applies `config/rules/<STATE>.yaml` for the issuer's jurisdiction. A state can add expectations or withdraw a baseline expectation through a matching `not_applicable` entry. In the entry's `note`, give the reason followed by an official URL or `statute: <citation>`. An explicit agency assignment independently establishes an expected cell. The following file illustrates the rule syntax for a fictional jurisdiction, `XX`. Each additional permit type in an actual file needs jurisdiction-specific evidence.

```yaml
state: XX
rules:
  - when: {kind: municipality, in_building_permit_survey: true}
    expect: [building, electrical, plumbing, mechanical, demolition, zoning_permit]
  - when: {kind: county, in_building_permit_survey: true}
    expect: [building]                 # unincorporated areas
  - when: {kind: county}
    expect: [septic_onsite, food_establishment]
    note: "county health departments in XX"
  - when: {kind: state_agency, name_contains: "Department of Environmental Quality"}
    expect: [npdes_discharge, air_construction, hazardous_waste_rcra]
not_applicable:
  - when: {kind: municipality}
    permit_types: [air_operating_title_v, npdes_discharge]
```

New cells start in `expected`. Regeneration preserves final statuses and their evidence. Use `permits report coverage` to see each jurisdiction that lacks a rules file, including those with zero known issuers. A jurisdiction remains unruled even when national rules or agency assignments produce cells there. Signoff requires a rules file or a documented waiver for each jurisdiction. Follow the [jurisdiction research skill](.agents/skills/research-state/SKILL.md) to add one jurisdiction.

### 10.4 Step 3: finders, cheapest first

Run the ladder as a Chain of Responsibility for each active issuer and permit type. Start at F1. A stage passes unresolved cells to its successor after its work and candidate decisions settle. A public verified source hands its confirmed cells to collection. The stage ledger distinguishes an empty result from a retry, cap, unavailable provider or outstanding probe. [Discovery design and worked examples](docs/DISCOVERY.md)

| # | Finder | How it works | Example |
|---|---|---|---|
| F1 | **Aggregation registry** | Hand-kept YAML files in `config/sources/` (8.5) listing sources we already know, especially ones that cover many issuers at once | EPA ECHO, FCC license files, New Jersey's statewide construction reports (construction officials in New Jersey's 565 municipalities send the state monthly reports) |
| F2 | **Open-data catalogs** | Search catalog APIs for permit datasets and map each dataset's domain to an issuer | Socrata's Discovery API searches all public Socrata-hosted government data at once; ArcGIS Online and Hub search; the data.gov catalog |
| F3 | **Publication indexes** | Check a reviewed publication against certificate transparency and Common Crawl | An exact-host certificate can corroborate a reviewed OpenGov portal. An archived URL can corroborate an agency path on a shared host. |
| F4 | **Website crawl** | From each issuer's homepage, follow permit-related links up to 2 levels deep (max 50 pages per issuer, robots.txt respected), and fingerprint where they point | Tulsa's site links to `tulsaok-energovweb.tylerhost.net`, so Tulsa uses EnerGov |
| F5 | **Web search plus an LLM** | Search for "<issuer name> <state> building permits"; an LLM judges each result: right issuer? which platform? does it hold permit records? | A town's "Monthly Permit Reports" page |
| F6 | **Human review** | A reviewer can submit a lead, defer, or confirm absence after at least 15 minutes of independent searching | A signed absence decision for an exhausted cell creates its records-request draft. |

Notes on finders:

- **F3 caveat:** sites that use a single wildcard certificate don't reveal their subdomains in certificate logs, so F3 misses some. That's why F4 and F5 exist.
- Every networked finder uses the Fetcher. Cap both requests and dollars per finder per run. Reuse a matching validated raw response younger than the configured N days and link the original fetch to the new attempt. Reserve allowance before each live send.
- F5 uses a search API that permits automated use. Its classifier returns `{is_permit_source, issuer_match, platform, confidence, reason}`. Candidates with unknown confidence or a score below 0.8 enter review. Verification checks every candidate accepted for collection.

Nine automated finders implement F1 through F5. F4 discovers portal links and report listings on issuer websites. F5 searches by issuer and permit type, fetches result pages through the Fetcher and classifies the page text. PostgreSQL records stage transitions, verification and F6 review decisions. Missing credentials and budget caps remain visible in the episode history. [Finder setup and review procedure](docs/DISCOVERY.md)

A malformed F2 row leaves an incomplete search, with the parent response and row position available for review. Valid candidates and further pages can still run. F4 verifies newly evidenced permit types even when they use a portal seen on a previous page. A source-loss search on a blocked cell can run through F5 to find a public alternative. If it runs out of leads, the cell retains its access finding and records request.

Run `uv run --offline --no-sync python tests/verify_finder.py F1` or substitute `F2`, `F3a`, `F3b`, `F4`, `F5`, or a registered finder name. The verifier checks offline fixtures and per-finder matching metrics. Configure per-run spending with `FINDER_BUDGETS`. The worker records a capped task and its reason when it cannot reserve the next send. [Discovery budget settings and rollout](docs/DISCOVERY.md#request-limits-spend-and-raw-response-reuse)

Load the issuer registry and taxonomy before starting a discovery worker. The worker indexes publisher domains, issuer names, permit types and reviewed source entries at startup. Restart the worker after changing these inputs.

```sh
permits discover run --finder finder-registry
permits discover run --finder finder-socrata-catalog
permits worker --lane discovery
```

The other F2 finder names are `finder-arcgis-online`, `finder-arcgis-hub` and `finder-data-gov`. Set `DATA_GOV_API_KEY` in the discovery worker environment to use the Data.gov catalog. Run `permits discover issuer <issuer_id>` to admit the issuer's unresolved cells at F1. The discovery worker schedules later stages as work settles. [Data.gov catalog API](https://resources.data.gov/catalog-api/)

F1 reads local YAML and uses `localhost` as its queue host. Within a discovery episode, observations can share a candidate for a publisher and URL. Verification checks the proposed cells before linking them to a source. The current registry counts, environment gates and gaps are in [Coverage readiness](docs/COVERAGE_READINESS.md).

When a catalog caps a broad search, the finder keeps the candidates from the page and queues narrower searches for the registered issuers. If an issuer search also reaches the cap, its task records the limit and keeps its candidates. Other searches on that catalog can continue.

### 10.5 Platform fingerprints

These rules live in `config/fingerprints.yaml` (8.5). Verify them against real samples in Phase 3; vendors change URL schemes.

| Platform | URL pattern or page marker | Real example |
|---|---|---|
| `opengov` | Public tenant host `<tenant>.viewpointcloud.com` or `<tenant>.portal.opengov.com` | `bournema.viewpointcloud.com` (Bourne, MA), `countyoflakeca.portal.opengov.com` (Lake County, CA) |
| `energov` | Host matches `*-energovweb.tylerhost.net` or `*-energovpub.tylerhost.net`, path `/apps/selfservice` | `tulsaok-energovweb.tylerhost.net` (Tulsa, OK) |
| `accela` | `aca-prod.accela.com/<AGENCY>` or `aca.accela.com/<agency>`; self-hosted portals show Accela Citizen Access pages on the agency's own domain | `aca-prod.accela.com/MANTECA` (Manteca, CA) |
| `socrata` | Serves `/api/views/<id>` or `/resource/<id>.json` | Big-city open-data portals |
| `arcgis` | Path contains `/arcgis/rest/services/`, or host `services*.arcgis.com` | County GIS layers |
| `ckan` | `/api/3/action/package_search` responds | CKAN portals |
| `pdf_listing` | A page with 3 or more PDF links whose text mentions permits | Fayette County, GA "Permits Issued" page |

### 10.6 Step 4: verify

Every candidate is probed before it becomes a source. The verify task calls the matching connector's `probe()` and checks:

1. **Reachable:** loads after redirects; final URL recorded.
2. **Platform identified:** fingerprint matches and `probe()` succeeds.
3. **Right issuer:** the name the site shows matches the issuer. Watch for county versus city mix-ups. A county portal sometimes also serves towns that contract with it; after confirming, add `source_cells` rows for each town.
4. **Access:** public, login required, or CAPTCHA. Anything but public makes the cell `blocked`.
5. **Coverage:** which permit types it holds, earliest record date, total if the site reports one.
6. **Politeness:** creates the `hosts` row with the default rate, and flags hosts shared by many agencies (for example, Santa Barbara and Manteca both sit on `aca-prod.accela.com`) so they get one shared budget.

Verification leaves a public source's pending cells in `searching`. A later download establishes the dates needed for `covered` or `partial`. A login or CAPTCHA blocks the affected pending cells and creates a draft records request when they have no verified public alternative. A dead link or an issuer mismatch rejects the candidate and leaves the cell available to other finders. An ambiguous publisher or platform goes to `needs_review`.

### 10.7 Step 5: the gap queue

The planned review queue combines candidates below the confidence bar or awaiting clarification, sources awaiting review, dead item tasks requiring a decision, and cells awaiting F6 after automated discovery. Each decision records its reviewer, evidence and disposition against the version reviewed. Prompt 11 supplies the CLI. [Queue subjects and decisions](docs/DISCOVERY.md#one-queue-for-human-decisions)

| Situation | Next action |
|---|---|
| No candidate after F1 to F4 | Run F5, then F6 |
| Candidate confirmed dead or attributed to the wrong issuer | Continue the stage and try later finders. Retry transient failures. After F6 confirms exhaustion, atomically mark the cell `no_online_source` and link a draft records request. |
| Login or CAPTCHA on a permit source | With no verified public alternative, mark the affected cell `blocked` and draft a records request. |
| Can't tell which issuer it belongs to | Human review |
| Only summary counts are published (for example, a monthly PDF that says "33 permits issued" with no permit numbers or addresses) | Record the limitation and continue the record-level search through F6. |
| Only some years are online | Document the available years, mark the cell `partial` and draft a request for the missing years. |
| A source moves | Admit its pending rediscovery episode and affected service-area cells at F1. Acknowledge the pending row in the transaction that schedules F1. |

### 10.8 How we know we have everything

We can't prove 100%, but we measure three layers, and every gap has a reason:

1. **Issuers.** What share of the seed lists has at least one verified source? Every issuer in the Census list and every Building Permits Survey place must appear in our registry or in a reviewed exceptions file.
2. **Cells and years.** What share of expected cells is covered, and for which years? History is often split across systems. Albany, OR's Accela portal only has permits created after 11/17/2014; older ones live in a different system. Finding only the new one makes the cell `partial`, not `covered`.
3. **Records.** Did each source give us everything? Tier 1 checks run automatically during the crawl; Tier 2 checks run in Phase 8 (section 11).
   - Compare records saved with the totals the source reports.
   - Look for holes: a city averaging 400 permits a month that shows 0 for March 2019 has a gap.
   - Check permit numbers: if we have `B24-00001` through `B24-01250` with 37 numbers missing, those are candidate gaps (some will be voided permits).
   - Compare new-home permits with the Census Building Permits Survey, which surveys 9,000 places monthly and another 11,000 annually.

For the Phase 3 precision audit, draw 100 verified sources at random without replacement and check issuer, platform and permit types. At least 98 must be correct. For recall, draw 50 active `no_online_source` cells without replacement and spend 15 minutes independently searching each. At least 45 absences must be confirmed. Freeze the eligible population at the draw, save the seed and selected IDs, and record findings and evidence against the original sample. [Sampling and scoring](docs/DISCOVERY.md#draw-and-record-the-audits)

---

## 11. Phases: steps, deliverables and exit criteria

Every phase has the same parts: **Goal**, **Needs** (people, access, inputs), **Steps**, **Deliverables**, and **Done when** (measurable checks). Don't start a phase until the previous phase's "Done when" list is green, unless the timeline table says they can overlap.

### Timeline at a glance

| Phase | Rough duration | Can overlap with |
|---|---|---|
| 0. Foundations | 2 weeks | Nothing |
| 1. Issuer universe and cells | 2 to 3 weeks | 2 |
| 2. Download framework | 3 to 4 weeks | 1 |
| 3. Discovery | 4 to 6 weeks | 4 (bulk sources can start early) |
| 4. Connectors wave 1 (bulk and open data) | 3 to 4 weeks | 3 |
| 5. Connectors wave 2 (vendor portals) | 6 to 8 weeks | 6, 7 |
| 6. Long tail (PDF and HTML) | 4 to 6 weeks | 7 |
| 7. Records requests | From Phase 3 until M2 | Everything |
| 8. Completeness and sign-off | 2 weeks | Nothing |

Rough total to M1: **6 to 9 months** with 2 to 3 engineers and a records coordinator. M2 usually lands 1 to 3 or more months after M1, depending on agencies. These are estimates; re-plan after Phase 3.

---

### Phase 0: Foundations

**Goal:** everything needed to write, test and run code safely exists.

**Needs:** AWS accounts for staging and prod; a domain for the crawler information page and a contact mailbox; a GitHub repo; budget approval; counsel availability.

**Steps**

1. Create the repo: uv project, `src/permits/` package, ruff, mypy, pytest, pre-commit, and CI that runs all of them on every pull request.
2. Create the local stack: `docker-compose.yml` with Postgres 16 and MinIO; pyiceberg's SQL catalog on the same Postgres; `.env.example`.
3. Write Terraform for: the S3 bucket (versioning, default encryption, bucket policy requiring `If-None-Match` on `raw/*` and denying deletes there), S3 Inventory on `raw/`, RDS Postgres (private subnets, automated backups, point-in-time recovery), the Glue database, an Athena workgroup, the EKS namespace, an ECR repository, one IAM role per component, a NAT gateway with fixed Elastic IPs, and Secrets Manager entries.
4. Add typed settings, including `BACKFILL_AS_OF=2026-11-30` and our crawler identity (User-Agent with a contact URL).
5. Build the CLI skeleton with `permits doctor`.
6. Publish the crawler information page: who we are, what we collect, our rate limits, how to contact us or ask us to stop.
7. Send section 15 (rules we never break) to counsel for review.

**Deliverables:** the repo; staging and prod infrastructure; `permits doctor`; the crawler page; decision records in `docs/adr/`.

**Done when**

- [ ] `permits doctor` passes in staging and prod: uploading the same probe object twice with `If-None-Match` gets a 412 on the second try; an upload without `If-None-Match` and a delete under `raw/` are both denied for the worker role; an Iceberg test table can be created, appended to and read through Glue; outbound requests from the worker subnet come from the fixed IPs.
- [ ] CI is green on `main` (ruff, mypy strict on `src/permits/core`, tests).
- [ ] The crawler page is live at the URL in our User-Agent.
- [ ] Counsel review is scheduled. **Crawling real sources at scale waits for counsel's approval** (before Phase 4).

---

### Phase 1: Issuer universe and expected cells

Follow the [Phase 1 runbook](docs/phase1-notes.md) to ingest the seed files, validate rules, generate cells, and print the grouped report.

**Goal:** the full checklist of (issuer, permit type) cells.

**Needs:** Phase 0 done; three pieces of Phase 2 built first (the migrations, the storage writer and `permits manual ingest`); the seed files listed in 10.2; about 1 to 2 research hours per state for handbooks and agency lists; a taxonomy reviewer.

**Steps**

1. Ingest every seed file into `raw/` with `permits manual ingest` (section 14).
2. Write loaders: `permits issuers load <seed> --sha256 <hash>` for the file-based seeds (`census-puf`, `bps`, `federal-inventory`, `tribes`), and `permits issuers load research`, which reads `config/agencies/` (8.5).
3. Match Building Permits Survey places to Census governments: by FIPS codes first, then by name and state. Write anything unmatched to `exceptions/bps_unmatched.csv` and resolve it by hand.
4. Attach websites from the `.gov` list and other sources.
5. Write `config/taxonomy.yaml` v1 and one rules file per state, DC and territory.
6. Run `permits cells generate`.
7. Run `permits cells sample --n 100` and have a person check every row.

**Deliverables:** populated `issuers`, `permit_types` and `cells`; rules files; reviewed exceptions files; the Phase 1 report (`permits report cells --by level --by state`).

**Done when**

- [ ] Issuer counts by kind reconcile with the Census file, with any differences explained in `docs/phase1-notes.md`.
- [ ] 100% of Building Permits Survey places are matched to an issuer or listed (and reviewed) in the exceptions file.
- [ ] Rules files exist and pass validation for all 50 states, DC and the territories.
- [ ] Human spot-check of 100 random cells: 95% or more judged correct; rule fixes applied and cells regenerated.

---

### Phase 2: Download framework

**Goal:** a tested engine that can run any connector safely at scale.

**Needs:** Phase 0 done.

**Steps**

1. Migrations for every table in 8.1. From here on, `permits doctor` also checks that migrations are at head.
2. The queue: claim, heartbeat, finish, reaper, host slot reservation, backoff, circuit breaker (9.7).
3. The storage writer: hash, upload with `If-None-Match`, stage the manifest row. `permits manual ingest` (14.3) is a thin CLI on top of it; Phase 1 needs it early.
4. The Fetcher (9.6): politeness, timeouts, redirects, classification, fake-success detection, validators, error classes.
5. The committer (9.9) and reconciliation (9.10).
6. The worker runtime (9.8): lanes, graceful shutdown, Prometheus metrics, JSON logs, Docker image, Kubernetes manifests.
7. A **mock permit portal** (a small FastAPI app) that simulates paging, result caps, `429`s, flaky `5xx`s, login walls, fake-success pages and slow responses. Every framework and connector test can use it.
8. A model of the task state machine, checked automatically (the pstack `statechart` skill can generate a TLA+ model and a Mermaid chart).

**Deliverables:** `permits worker`, `permits reap`, `permits commit`, `permits reconcile`; the mock portal; chaos and politeness test suites; the state machine model in `docs/`.

**Done when**

- [ ] **Chaos test:** 1,000,000 synthetic tasks, 100 workers, 10% of workers killed at random during the run. Afterwards: every task is in a final state; Iceberg has exactly one row per `fetch_id`; no manifest row points at a missing object.
- [ ] **Politeness test:** across all workers, requests to one host are never closer together than 95% of its `min_interval_ms`.
- [ ] **Committer crash test:** killing the committer at each step of 9.9 produces no duplicate and no missing rows.
- [ ] **State machine invariants hold:** a finished task never returns to `ready`; `attempts` never exceeds `max_attempts`; no task stays `running` after its lease expires and the reaper runs.
- [ ] **Speed:** claim plus finish takes under 20 ms at the 95th percentile at 500 tasks per second on the planned RDS size.

---

### Phase 3: Discovery

**Goal:** every cell has been searched by every applicable finder and has a status other than `expected` or `searching`.

**Needs:** Phases 1 and 2 done; web search and LLM API keys with spending caps; reviewers for F6 (plan for a few hours a day during this phase).

**Steps**

1. Load the aggregation registry (F1).
2. Run the catalog finders (F2) and fingerprint finders (F3).
3. Run the website crawl (F4) for every issuer with a known website.
4. Run search plus LLM (F5) for cells still without candidates.
5. Verify every candidate; create `sources` and `source_cells`.
6. Run human review (F6): `permits candidates review export`, reviewers fill in the CSV, then `permits candidates review import`.
7. Update cell statuses. Create draft records requests for every `blocked`, `no_online_source` and `partial` cell (Phase 7 starts filing now).
8. Run the precision and recall audits (10.8).

**Deliverables:** the `sources` table; updated `cells`; the discovery report (coverage by level, state and platform, plain and population-weighted); records request drafts; audit results.

**Done when**

- [ ] Zero cells in `expected` or `searching`.
- [ ] Precision audit: 98% or more of 100 random verified sources have the right issuer, platform and permit types.
- [ ] Recall audit: 90% or more of 50 random `no_online_source` cells are confirmed by a person after 15 minutes of searching. If lower, improve the finders and re-run before exiting.
- [ ] The discovery report is published, and the owner has confirmed or adjusted the targets in 5.4.

---

### Phase 4: Connectors wave 1 (bulk files and open data)

**Goal:** download everything from bulk files and open-data APIs, including federal and state bulk sources.

**Connectors:** `bulk_file`, `socrata`, `arcgis`, `ckan`.

**Needs:** Phase 2 done; counsel approval of section 15; the discovery report (for priorities).

**Steps for each connector**

1. Build it with fixtures for every outcome.
2. Pass the connector verification suite (Appendix B).
3. Run a live smoke test on 3 real sources in staging, at the default rate.
4. Code review, then deploy.

**Steps for each source**

1. Verify the source. The discovery worker plans its first tasks.
2. Let workers run; watch the dashboard.
3. Tier 1 checks run automatically when the last task finishes.
4. The source becomes `done` and its cells update.

**Done when**

- [ ] Each connector's fixtures cover `DONE`, `RETRY` (429 and 503), pagination or `SPLIT`, `BLOCKED` (login page), `GONE` (404), `BROKEN` (missing fields) and a fake-success page, and its live smoke test passed on 3 real sources.
- [ ] Every source on these platforms is `done`, `blocked`, `gone`, or `broken` with an open fix ticket. Zero tasks `ready` or `running`.
- [ ] Tier 1 checks pass for 99% or more of finished sources, with written waivers for the rest.
- [ ] Every federal cell is covered or has a FOIA request filed.

---

### Phase 5: Connectors wave 2 (vendor portals)

**Goal:** download everything from vendor permitting portals: Accela, EnerGov and OpenGov first, then the next platforms by source count from the discovery report.

Vendor connectors run in local and staging environments. Production enables each
vendor once its registry entry records a completed terms review and three fresh
staging smoke receipts for its connector version. Each receipt must reconcile a
nonempty window on a distinct portal. [Recording staging receipts](docs/connectors/vendor-arena.md#staging-acceptance)

**Extra steps for this wave**

1. Build the shared date-window helper (9.4) once and reuse it.
2. Use the browser lane only where a portal can't be driven with plain HTTP.
3. Set explicit, conservative budgets for hosts shared by many agencies.
4. For the biggest jurisdictions on each platform, ask the agency (or vendor) for a bulk export. One export can replace weeks of polite crawling.

**Done when:** the same per-connector and per-source checks as Phase 4, plus:

- [ ] Each source's finished windows cover its earliest date through the as-of date with no gaps.
- [ ] No source has been `broken` for more than 7 days without a fix in progress.

---

### Phase 6: Long tail (PDF and HTML)

**Goal:** the small sites. Connectors: `pdf_listing`, `html_table`, `directory_index`, plus config-only onboarding for one-off sites.

**Done when:** the same per-connector and per-source checks as Phase 4, and every remaining cell is `covered`, `partial` with a request, `blocked` with a request, `no_online_source` with a request, `not_public`, or `not_applicable`.

---

### Phase 7: Records requests (runs from Phase 3 until M2)

**Goal:** every gap has a request, and every response is ingested.

**Needs:** the records coordinator; a shared mailbox (for example `records@<our-domain>`); in-state requesters for states that limit requests to residents; a fee budget.

**Steps:** follow section 13.

**Done when (M1)**

- [ ] Every `blocked`, `no_online_source` and `partial` cell has a filed request or a written decision not to file.
- [ ] No request is past due without a logged follow-up.

**Done when (M2)**

- [ ] Every request is `fulfilled` and ingested, `denied` (appealed where worth it), or `closed` with a reason.

---

### Phase 8: Completeness and sign-off

**Goal:** prove M1 (section 5.2).

**Tier 1 checks** run automatically during the crawl, per source:

| Check | Passes when |
|---|---|
| `slice_counts` | `saved_count` equals `expected_count` for every task where the source reported a count |
| `total_reconciles` | For Socrata and ArcGIS, every planned slice has evidence. Dated rows saved + undated rows saved + rows before `date_from` + rows after `BACKFILL_AS_OF` equal the unfiltered count. For whole snapshots, all saved rows equal the unfiltered count. |
| `window_coverage` | Finished windows cover `date_from` through `date_to` with no gaps or overlaps |
| `empty_months` | No month has zero records while its neighbors average 50 or more (flagged ones are reviewed by a person) |
| `task_states` | Zero tasks `ready` or `running`; every `dead` task resolved |

**Tier 2 checks** run in this phase as a batch job, using DuckDB over the raw structured files (CSV and JSON):

| Check | Passes when |
|---|---|
| `number_gaps` | For sources with sequential permit numbers, missing numbers are under 2% or explained |
| `bps_benchmark` | For Building Permits Survey places, new residential building permits (where the type field is clear) are compared with Census housing-unit totals; any difference over 20% is investigated on a sample of 100 |
| `reconciliation` | S3 Inventory and the manifest agree (9.10) |

**Steps:** run all checks; fix or waive each failure in writing; generate the sign-off report with `permits report signoff` (it evaluates every M1 criterion automatically); owner review; walk the on-call engineers through the runbook.

**Done when**

- [ ] Every item in 5.2 is true.
- [ ] The owner has approved the sign-off report.
- [ ] The runbook walkthrough is done.

---

## 12. Operations runbook

Use the [operator runbook](docs/RUNBOOK.md) for dashboard setup, alert routing,
task and host recovery, and the commands for P1–P12.

### 12.1 Daily routine (on-call, about 20 minutes)

1. Open the **Backfill overview** dashboard.
2. Look at:
   - tasks finished per hour, compared with yesterday
   - new `dead` tasks in the last 24 hours
   - sources that became `broken`, `blocked` or `gone` today
   - paused hosts
   - committer lag (age of the oldest unbatched row in `fetch_staging`)
   - records requests due today or overdue
3. Work through each new item with the playbooks in 12.4.
4. Post a three-line daily note in the team channel: progress, problems, asks.

### 12.2 Dashboards

| Dashboard | Shows |
|---|---|
| Backfill overview | Tasks by status and lane, throughput, ETA per phase |
| Coverage | Cells by status, by level and state; population-weighted coverage |
| Sources | Sources by status and platform; slowest sources; largest remaining backlogs |
| Hosts | Paused hosts, failure rates, request rates of the busiest hosts |
| Storage | Bytes and objects per day; committer lag; reconciliation results |
| Records requests | Open requests by status; due and overdue; fees spent |

### 12.3 Alerts

| Alert | Threshold | Action |
|---|---|---|
| Committer lag | Oldest staged row older than 30 minutes | Page on-call (playbook P8) |
| Throughput stopped | Zero tasks finished for 15 minutes while tasks are ready | Page on-call |
| Missing raw objects | Reconciliation finds any manifest row without an object | Page on-call, severity 1 |
| Worker crash loop | Any lane restarting repeatedly | Page on-call |
| Dead task spike | More than 500 new `dead` tasks in an hour | Ticket |
| Host paused too long | A host paused for more than 6 hours | Ticket |
| Postgres pressure | CPU over 80% for 15 minutes, or storage over 80% | Ticket, page if both |
| Complaint or legal notice | Any message to the crawler contact address | Page the owner (playbooks P5 and P12) |

### 12.4 Playbooks

**P1. A task is `dead`**

1. `permits tasks show <task_id>`: read `outcome`, `last_error`, `attempts`, and the files it saved (`permits fetches --task <task_id>`).
2. Decide which case it is:
   - The site was down longer than our retries lasted: `permits tasks retry <task_id>`.
   - A bug in our code: open a ticket and follow P2.
   - The site changed: follow P2.
   - The site is gone: follow P3.
3. Never delete a task. Resolve it.

**P2. A source is `broken` (the page or API changed)**

1. Reproduce it locally: `permits sources replay <source_id> --task <task_id>` runs the connector against the responses we already saved in `raw/`.
2. Fetch one fresh sample from staging at the default rate.
3. Fix the connector, add the new response as a fixture, bump `version`, and pass the verification suite.
4. Deploy, then `permits sources resume <source_id>` and `permits tasks retry --source <source_id> --outcome broken`.

**P3. A source is `gone` (404, dead domain, moved)**

1. Check whether it moved: look at `final_url` on the last fetches and at the issuer's homepage.
2. `permits discover issuer <issuer_id>` re-runs every finder for that issuer.
3. If a new source turns up: verify, add and plan it. The old source stays `gone`, and the data it already gave us stays.
4. If nothing turns up: the cell becomes `no_online_source` or `partial`, and we file a records request.

**P4. A source is `blocked` (login or CAPTCHA)**

1. Confirm it by opening the page yourself in a normal browser.
2. If a person can get a bulk export behind a simple human step, a person may do it by hand, within the site's terms (section 14).
3. Otherwise, file a records request (section 13) and email the agency asking for a bulk export or API access.
4. Never automate around a login or a CAPTCHA.

**P5. A host is rate-limiting us, or someone complains**

1. If there is a complaint, pause immediately: `permits hosts pause <host> --hours 24`.
2. Reply within one business day: apologize, explain who we are, and offer to slow down or receive an export instead.
3. Lower the rate: `permits hosts set-rate <host> --min-interval-ms 5000`.
4. Write what happened in `hosts.notes`.
5. Resume only after the agency agrees, or (when there was no complaint, only `429`s) after 24 hours at the lower rate.

**P6. A slice can't get under the result cap (one day is still too big)**

1. Add a second split dimension to the connector: permit type, status, or permit number range.
2. If the platform offers none, ask the agency for an export. Meanwhile the slice stays `BROKEN` with a clear note.

**P7. A slice marked `done` turns out to be wrong (a fake success slipped through)**

1. `permits tasks reopen --source <source_id> --from <date> --to <date>` sets the affected tasks back to `ready`. Old manifest rows stay; they are history.
2. Fix the validator so it can't happen again, and add the bad response as a fixture.

**P8. The committer is stuck or lagging**

1. Read the committer logs for Glue or Iceberg errors (permissions, commit conflicts).
2. Check who holds the advisory lock (`pg_locks`).
3. Run `permits commit --once --verbose` by hand.
4. If commits keep conflicting, make sure only one committer is running.

**P9. Re-running a source**

- `permits sources replan <source_id>` only adds tasks that are missing, because planning is idempotent.
- To download everything again, `permits tasks reopen --source <source_id> --all`. Files that didn't change are deduplicated by their hash automatically.

**P10. Adding a source by hand**

`permits sources add --issuer <issuer_id> --platform <platform> --config '<json>' --cells building,electrical`

Generate the cells before adding the source. For a cell outside the publishing
issuer, use `issuer_id:permit_type` in `--cells`. Supply `--url` when the
connector config has no single `url` or `base_url`. The add command prints the
source ID and queues a probe. A discovery worker verifies the source and plans its
download tasks in the same transaction. Use `sources show` to inspect the result.
Repeated plans insert only missing tasks. Pausing stops new claims and lets
in-flight tasks finish. For the reviewed file declaration format, see the
[bulk connector reference](docs/connectors/bulk_file.md).

**P11. Adding a connector for a new platform**

Follow the connector checklist in Appendix B: build with fixtures, register it, add its fingerprint rule to discovery, pass the verification suite, run a smoke test, get a review, deploy, then re-run verify on candidates that match the new platform.

**P12. A legal notice or takedown request**

Pause the affected hosts and sources immediately. Forward the notice to counsel and the owner the same day. Don't delete anything until counsel decides; deleting raw objects requires the break-glass role and a written decision.

### 12.5 CLI reference

| Command | What it does |
|---|---|
| `permits doctor` | Checks the Postgres migration revision against the packaged head and probes S3, the Iceberg catalog and egress |
| `permits issuers load <seed> [--sha256 <hash>]` | Loads a seed list: `census-puf`, `bps`, `federal-inventory` or `tribes` from an ingested file (by its hash), or `research` from `config/agencies/` |
| `permits cells generate` | Builds or updates cells from the rules |
| `permits cells sample --n 100` | Exports random cells for a spot check |
| `permits discover run --finder <name>` | Queues discovery tasks for one finder |
| `permits discover issuer <issuer_id>` | Re-runs every finder for one issuer |
| `permits candidates review export` / `import` | The human review loop |
| `permits review list` | Lists candidates awaiting review and sources paused by a planning error, with their reasons |
| `permits sources add` / `verify` / `plan` / `replan` / `pause` / `resume` / `show` / `replay` | Manage sources |
| `permits tasks list` / `show` / `retry` / `reopen` | Manage tasks |
| `permits hosts list` / `set-rate` / `pause` / `resume` | Politeness controls |
| `permits worker --lane <http\|browser\|discovery>` | Runs a worker |
| `permits reap` | Frees tasks with expired leases (cron) |
| `permits commit [--once]` | Moves staged rows into Iceberg (cron) |
| `permits reconcile [--publish]` | Compares S3 Inventory with the manifest. The scheduled job publishes discrepancy counts and daily object totals. |
| `permits checks run [--source <id>] [--tier 1\|2] [--bps-seed <csv>]` | Runs the selected tier and records evidence for each applicable source check. |
| `permits manual ingest ...` | Stores a hand-downloaded or received file (section 14) |
| `permits requests new` / `file` / `update` / `due` / `ingest` / `list` | Records request tracker (section 13) |
| `permits fetches --task <id>` / `--source <id>` / `--issuer <id>` / `--origin <origin>` | Lists manifest rows (staged and committed) |
| `permits report cells` / `sources` / `coverage` / `progress` / `signoff` | Reports. The reporter stores one progress snapshot per UTC hour. |

**Tier 1 and coverage reports**

Apply migration `0015_task_reconciliation` before starting updated workers.
Dated downloads store counts by issue month with the task outcome. When a
source has no pending tasks, the worker records its applicable checks in the same
transaction as the final outcome. Split parents use the counts of their
completed children. For pre-migration work, a saved count establishes a
single-month total. A multi-month window without monthly evidence needs review.
Set `EMPTY_MONTH_NEIGHBOR_THRESHOLD` to change the default of 50.

Run `permits sources replan <id>` on previously collected Socrata and ArcGIS
sources to enqueue missing roots. Re-run Tier 1 before signing off those
sources. A previous check of dated windows alone does not establish the
unfiltered total.

`permits checks run --tier 1` checks every permit source. Add `--source <id>`
to check one. The command prints the evidence and exits with status 1 when any
check fails. `permits sources show <id>` includes the latest results. A passing
source contributes its reviewed interval to each linked cell. Disjoint intervals
produce a partial cell with the individual ranges in its evidence.

`permits report sources` groups sources by platform and status and lists their
task backlogs. `permits report coverage` reports overall coverage and coverage
by issuer level and state. Plain coverage is the percentage of active,
applicable cells marked `covered`. Population-weighted coverage weights each
such cell by its issuer's population. Cells with unknown population count
toward plain coverage and appear in `missing_population_cells`. A zero
denominator produces JSON `null`. Use `--permit-type building` for the
building-permit metric.

`permits checks run --tier 2 --bps-seed annual-units.csv` checks the committed
CSV and JSON record responses selected by each source's `tier2` configuration.
`permits report signoff [--review review.yaml] [--output signoff.md]` evaluates
section 5.2 and writes the Markdown report. Exit status 1 means M1 is blocked.
The report uses the last published reconciliation and names missing evidence
for coverage publication, target misses and human review decisions. See the
[M1 sign-off procedure](docs/RUNBOOK.md#generate-the-m1-sign-off-report) for
the source mapping, annual seed and review formats.

---

## 13. Records requests and FOIA

### 13.1 When to file

File a request when a cell is `blocked`, `no_online_source` or `partial`, or when the online data is missing key fields (for example, no addresses). One request per issuer can cover all of that issuer's permit types and missing years.

### 13.2 Before you file

- [ ] Search once more for online data (the issuer's site, the state's open-data portal, any state roll-up).
- [ ] Check whether a state or federal source already covers this issuer (the `source_cells` table).
- [ ] Combine everything you need from this issuer into one request.
- [ ] Look up the law, deadline and residency rule for this state in `config/records_laws.yaml`.
- [ ] Check whether the agency has a records portal (many use portals such as GovQA, NextRequest or JustFOIA) or prefers email.

### 13.3 What to ask for

- An **electronic export** (CSV or Excel) of the permit records from their permitting system for a date range ending on the as-of date.
- The fields we want: permit number, type, description, status, application, issue and final dates, address, parcel number, valuation, and contractor. Ask for owner names only if the agency treats them as public.
- **Electronic delivery**, a **fee estimate before any work starts**, and **rolling release** if the full set is large.
- Avoid asking for copies of every document. Exports are faster, cheaper and easier for the agency.

### 13.4 State and local requests

- **The law differs by state.** Each state has its own public records act with its own deadlines and fee rules. Keep one entry per state in `config/records_laws.yaml` (statute name, citation, response deadline, appeal path, residency rule, fee notes), filled in from each statute and checked by counsel.
- **Some states only owe answers to their own residents.** The Supreme Court upheld this in *McBurney v. Young* (2013), and Virginia, Tennessee, Arkansas and a few others have such provisions, though not all enforce them. For those states, file through an in-state requester (a team member, contractor, or service).
- **Channels:** agency portal, email from the shared records mailbox, or postal mail. MuckRock is an optional service whose API can file and track requests programmatically.
- **Fees:** the coordinator may approve up to $100 per request. Anything above needs the owner's approval. Always ask for an itemized estimate first.

### 13.5 Federal FOIA requests

- **Where:** the National FOIA Portal on FOIA.gov can send a request to any federal agency. Some agencies prefer their own portals.
- **Who can file:** anyone, regardless of citizenship.
- **Timing:** agencies generally must respond within 20 working days and can take up to 10 more working days in unusual circumstances. In practice, large requests often take much longer.
- **Appeals:** agencies set an appeal window in their response letters (often 90 days). Note the deadline in the tracker the day the response arrives.

### 13.6 Step by step

1. **Draft.** `permits requests new --issuer <issuer_id> --types building,electrical --from 1990-01-01 --to 2014-11-16` creates a draft and renders the letter from the right template in Appendix A.
2. **Review** the letter. Fix names and details.
3. **File** it through the chosen channel, then record it: `permits requests file <request_id> --channel agency_portal --tracking <number> --letter <path-to-letter.pdf>`. This stores the exact letter in `raw/`, sets `filed_at`, and computes `due_at` from the state's rules. If the law sets no fixed deadline, `due_at` stays empty and the first follow-up is 10 business days after filing.
4. **Follow up.** `permits requests due` lists what is due or overdue. Follow up 2 business days after a missed due date, then weekly. Log every contact: `permits requests update <request_id> --status acknowledged --note "Clerk confirmed receipt by phone"`.
5. **Fees.** Log quotes and payments with `permits requests update --fee-quoted` and `--fee-paid`. Follow the approval rule in 13.4.
6. **Receive.** `permits requests ingest <request_id> --file <path> [--file <path> ...]`. Store files exactly as received: zips stay zipped; reply emails are saved as `.eml`. Rows go to the manifest with `origin = records_request`, and the cell becomes `received` (or `partial` if years are still missing).
7. **Denied?** Read the reason. If the cited exemption doesn't fit, appeal through the state's process or the federal appeal path. If the records really are confidential, mark the cell `not_public` with the citation as the reason.
8. **Close.** `permits requests update <request_id> --status closed --note "<why>"`.

Run `uv sync --locked` and `uv run alembic upgrade head` before using the tracker.
Redirect the output of `new` to a file for review. The command prints the request ID
on stderr. If discovery already created a draft, render it with
`permits requests new --request <id> --from <date>`. The end date defaults to
`BACKFILL_AS_OF`. Use `--template bulk_export` for the informal letter, or
use `--request <id> --template follow_up` for a filed request.

Replace the legal TODOs in the jurisdiction's entry in `config/records_laws.yaml`
with counsel-reviewed values before filing. Set `review_status` to `reviewed`.
For a fixed deadline, set `response_days` and use `business` or `calendar`
for `response_day_type`. For a reviewed law with no fixed deadline, set
`response_day_type: none` and `response_days: null`. A TODO law permits drafting
and blocks filing. The US entry uses nationwide observed federal holidays for
the statutory clock. State business-day calculations and coordinator service
levels count weekdays. Record any applicable holiday, extension, or promised
date adjustment with `update --due-at YYYY-MM-DD --note "..."`.

Use `--requester` to name the actual filer and `--operator` to identify the
person recording an action. Both can differ. Run `requests due --as-of YYYY-MM-DD`
to inspect the follow-up queue. After contacting an agency, use
`update <id> --followed-up --note "..."` to schedule another contact in a week.
Record a denial's appeal deadline with `--appeal-deadline YYYY-MM-DD`.

Enter `--fee-paid` as the **total paid to date** for the request, in USD.
For example, recording a total of $100.01 requires
`update <id> --fee-paid 100.01 --approved-by "<owner name>"`.
Quotes, payments, approvals, notes, and status changes are recorded in
`records_request_events`.

By default, `requests ingest` confirms full delivery for every type and date
on the request. Use `--types building,electrical` to limit the delivery and
`--covers-from` with `--covers-to` to identify the dates delivered.
Use `--partial` when files omit records within that selection or the extent
of the delivery is unknown. Repeat `--file` to archive several files together.
The command stages their manifest rows and records the receipt in one
Postgres transaction after the immutable uploads succeed.

For optional public submission through MuckRock, set `MUCKROCK_ENABLED=true`,
`MUCKROCK_ACCESS_TOKEN`, and `MUCKROCK_ORGANIZATION_ID`. Use
`requests file <id> --channel muckrock --letter reviewed.txt --submit-muckrock --agency-id <number>`.
This action sends the reviewed UTF-8 letter publicly and may spend an account credit.
Use `requests update <id> --poll-muckrock` to read the remote status.
If the submission outcome is unclear, check the organization's MuckRock account.
If MuckRock saved a draft, complete it there using the archived letter.
After confirming the filing there, record the remote request ID with
`requests file <id> --channel muckrock --tracking <number> --letter reviewed.txt --filed-at YYYY-MM-DD`.

### 13.7 Request statuses and service levels

| Status | Our service level |
|---|---|
| `draft` | File within 5 business days of creation |
| `filed` | Follow up 2 business days after `due_at` if there is no answer |
| `acknowledged` | Follow up weekly until fulfilled |
| `fee_requested` | Decide within 3 business days |
| `fee_paid` | Follow up weekly |
| `partially_fulfilled` | Ingest within 2 business days; keep following up for the rest |
| `fulfilled` | Ingest within 2 business days, then close |
| `denied` | Decide on an appeal within 10 business days |
| `appealed` | Follow the appeal deadline |
| `closed` | Final |

---

## 14. Manual downloads

### 14.1 When a person may download by hand

- The site requires a human step, such as a CAPTCHA on an export button or clicking through terms, and the terms allow the download.
- An agency emails a file or a download link.
- Records arrive on physical media (USB drive, DVD) or on paper.
- A one-off historical archive that isn't worth writing a connector for.

### 14.2 When a person may not

- Never use a CAPTCHA-solving service, shared or fake accounts, or anything else that gets around a restriction.
- Never download records the law makes confidential.
- Never do repetitive manual downloading at a pace or volume that amounts to crawling by hand. Ask the agency for an export instead.

### 14.3 Step by step

1. Find or create the source or records request this file belongs to.
2. Download the file as a person, in a normal browser, at a normal pace.
3. **Don't change the file.** Don't open and re-save it (Excel silently changes CSV files on save). Keep zips zipped.
4. Ingest it:

   ```bash
   permits manual ingest \
     --issuer us-ct-town-tolland \
     --permit-type building \
     --file ~/Downloads/permits-2022.pdf \
     --covers-from 2022-01-01 --covers-to 2022-12-31 \
     --how "Emailed by the Building Department on 2027-01-12 in reply to request 431" \
     --request 431
   ```

5. The CLI hashes the file, uploads it with `If-None-Match` (a `412` means we already have it), stages a manifest row with `origin = manual` (or `records_request` when `--request` is given), your name as `operator` and your note, and updates the cell's coverage dates.
6. Check it: `permits fetches --issuer us-ct-town-tolland --origin manual` shows your row. The committer moves it into Iceberg within about 5 minutes.

**Seed lists (Phase 1)** belong to no issuer or permit type yet, so leave out `--issuer` and `--permit-type`; no cell is updated. The command prints the file's `sha256`, which the loader takes: `permits issuers load census-puf --sha256 <hash>`.

### 14.4 Paper records

Scan to PDF at 300 dpi, one file per folder or box. Ingest each file with a note saying which box or folder it came from and who scanned it.

### 14.5 Physical media

Copy the files off exactly as they are, ingest each one, and write the media label in the note.

---

## 15. Rules we never break

This section is reviewed by counsel before we crawl at scale. It is not legal advice.

1. **Identify ourselves.** Every request carries our User-Agent, for example `PermitArchiveBot/1.0 (+https://<our-domain>/crawler; crawler@<our-domain>)`. Our fixed outbound IP addresses are listed on the crawler page.
2. **Be gentle.** Default: 1 request per second per host and at most 2 open connections per host. Slower for small government servers. Always honor `Retry-After`.
3. **Respect robots.txt** when crawling web pages, and follow the published terms of any API we use.
4. **Never get around a barrier.** No CAPTCHA-solving services, no logins we aren't entitled to, no rotating IPs or residential proxies to dodge blocks, no fake user agents.
5. **Stop when asked.** Pause immediately and reply within one business day.
6. **Track terms of use.** Record the review status of each platform's terms in `config/platforms.yaml`. Counsel decides gray areas.
7. **Treat raw data as sensitive.** Permit records contain names, addresses and phone numbers. Access to the bucket is restricted, raw files are never published, and any future product applies a personal-data policy.
8. **No plan sets by default.** Architectural drawings are only downloaded where approved, and never where copying is restricted (for example, California requires consent from the designer and the owner).
9. **Never try to obtain confidential records.**

---

## 16. Security

| Area | Rule |
|---|---|
| Accounts | Separate AWS accounts for staging and prod |
| Worker role | May initiate, upload and abort parts under `raw/*`. Publishing an object requires `If-None-Match: *` for both PUT and multipart completion. The worker has no raw delete or warehouse read permission. |
| Committer role | May write `warehouse/*` and update Glue; nothing else |
| Analyst role | Read-only, through Athena |
| Break-glass role | The only role that can delete under `raw/`; needs two-person approval and a written reason |
| Secrets | AWS Secrets Manager only. Never in code, config files or task params. Rotate database passwords quarterly. |
| Network | Workers and RDS in private subnets; outbound traffic through a NAT gateway with fixed IPs; nothing public except the crawler page |
| Encryption | Default S3 encryption at rest; TLS in transit; RDS encryption at rest |
| Audit | CloudTrail data events for writes and deletes on `raw/`; S3 versioning; RDS automated backups with point-in-time recovery |
| Dependencies | Pinned in `uv.lock`; automated update PRs; container image scanning in CI |
| Browser lane | Separate pods with no extra credentials; downloaded files are never executed |
| Raw files | Untrusted input. Never open them in privileged contexts. Future parsers run sandboxed. |

The raw bucket aborts incomplete multipart uploads after seven days. The rule has no object or version expiration. Only the foundation deployment role and the existing break-glass exception can change the lifecycle configuration. The raw-object delete denial keeps its original break-glass exception.

---

## 17. Testing strategy

| Layer | What it covers | Tools | When it runs |
|---|---|---|---|
| Unit | Pure logic: window splitting, hashing, key building, rules engine, backoff | pytest, hypothesis | Every PR |
| Connector fixtures | Recorded responses for every outcome, per connector | pytest, respx | Every PR |
| Integration | The full local stack: Postgres, MinIO, SQL catalog, mock portal, workers, committer | docker-compose, pytest | Fast subset on every PR; full suite nightly |
| Chaos | Killed workers, killed committer, flaky network | Custom harness on the mock portal | Weekly and before releases |
| Politeness | Spacing between requests to one host, across all workers | Mock portal timestamps | Every release |
| State machine | Task lifecycle invariants | TLA+ (via the pstack `statechart` skill) | Whenever queue logic changes |
| Live smoke | One or two requests per platform to stable public sources | pytest, marked `live` | Nightly in staging |

Rules for tests:

- Unit and fixture tests never touch the network.
- Only the live smoke tests talk to real sites, at the default rate.
- For dated Socrata or ArcGIS plans, the public-source smoke test follows the sampled window and its download children. The full collection plan also includes undated and reconciliation work.
- Fixtures may contain personal data from real responses. Replace names, phone numbers and emails with fake values before committing a fixture.

---

## 18. Capacity, cost and timeline estimates

All numbers here are rough planning estimates. Re-estimate after Phase 3, and check current AWS pricing before budgeting.

### 18.1 Politeness, not computers, sets the speed

The default host interval is 1,000 ms across the fleet. A worker holds the host gate until response headers arrive, then starts the cooldown. Ten agencies sharing a vendor hostname share that one budget. Requests to distinct active hostnames can proceed in parallel.

For a lane with `W` busy workers taking an average of `T` worker-seconds per HTTP request, the worker ceiling is `W / T` requests/s. Include body transfer, validation, upload and task overhead in `T`. Across active hosts the ceiling is the sum of `1 / (host interval + time to headers)`, with both times in seconds. The lower ceiling bounds throughput. Count redirects, retries, robots refreshes and browser resource requests. Each consumes a send slot.

For example, 40 HTTP workers averaging 2 seconds per request can sustain at most 20 requests/s. With five active default-rate hosts, they can send at most 5 requests/s even if headers arrive immediately. With 100 independent hosts, the workers still cap the lane at 20 requests/s. Other lanes share the same host gates. Crawl delays, pauses and long response bodies lower these estimates.

At 1 request/s, 2,000,000 detail requests to one host take at least 23 days. At a vendor-approved 2 requests/s, 20,000,000 requests take at least 116 days.

1. Start the biggest hosts first.
2. Prefer bulk exports and list pages over one request per permit.
3. Ask the largest agencies for exports early.
4. Give shared vendor hosts an explicit, conservative budget, and agree on higher limits with the agency or vendor where possible.

### 18.2 Volume

| Item | Rough estimate |
|---|---|
| Issuers | 25,000 to 30,000 |
| Sources | 30,000 to 50,000 |
| Tasks created | 50 to 200 million |
| Raw objects and manifest rows | 50 to 300 million |
| Raw bytes, excluding plan sets | 10 to 30 TB |

Terraform starts PostgreSQL at 100 GiB of gp3 and enables autoscaling up to `db_max_allocated_storage` (1,024 GiB by default). Autoscaling adds disk capacity. Connection capacity depends on the DB instance class and parameter group.

The `tasks` table drives storage demand. If it passes about 100 million rows, move finished tasks older than 30 days into an Iceberg table `ops.tasks_history` and delete them from Postgres.

Each worker holds three PostgreSQL sessions for the queue, fetching/staging and the host send gate. A robots-cache refresh can open a fourth. The heartbeat uses the queue session. Staging's three workers need up to 12 sessions. Production's 40 HTTP, eight discovery and four browser workers need up to `(40 + 8 + 4) × 4 = 208`. Allow six more for the four scheduled jobs and two metrics pods during rollout. With 20 connections budgeted for other clients, staging needs 38 ordinary slots and production needs 234. Run the preflight against the actual server before rollout. [Deployment and connection check](docs/RUNBOOK.md#deploy-the-collection-workers)

### 18.3 Cost

| Item | Rough cost |
|---|---|
| S3 storage: 10 to 30 TB at about $0.023 per GB-month | $230 to $700 per month |
| S3 uploads: 50 to 300 million at about $0.005 per 1,000 | $250 to $1,500, one time |
| NAT gateway data processing: 10 to 30 TB at about $0.045 per GB | $450 to $1,350, one time |
| RDS Postgres | $700 to $1,500 per month |
| EKS and worker nodes (50 to 150 small pods) | $1,000 to $4,000 per month |
| Athena | Small (billed per TB scanned) |
| Web search and LLM calls for discovery | $1,000 to $5,000, one time |
| Records request fees | Estimate after Phase 3 (number of requests x typical fee; many agencies charge nothing for electronic exports) |
| People | The main cost |

### 18.4 Timeline

See the table at the top of section 11.

---

## 19. Risks and mitigations

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Agencies block us or complain | Medium | Medium | Conservative rates, clear identity, fast replies, ask for exports |
| A vendor's terms prohibit automated access | Medium | High | Counsel review; ask the vendor or agencies for exports or partner access; records requests |
| Discovery misses issuers or sources | Medium | High | Several independent finders, human review, recall audit, benchmarks |
| The long tail takes far longer than planned | High | Medium | Prioritize by population; accept `partial` plus a request; time-box per source |
| Sites change during the crawl | High | Medium | Small connectors, fixtures, nightly smoke tests, the `BROKEN` playbook |
| Postgres becomes a bottleneck | Low to medium | Medium | Partial indexes, two-step claims, archiving finished tasks, a larger instance |
| Records requests are slow or costly | High | Medium | Start in Phase 3, ask for exports, fee policy, M2 tracked separately from M1 |
| Personal data exposure | Low | High | Restricted bucket, least-privilege IAM, audit logs, nothing public |
| Fake successes slip through | Medium | High | Validators, count checks, empty-month checks, Tier 2 checks |
| Iceberg small files slow down queries | Medium | Low | Batched commits, weekly `OPTIMIZE` |
| Data changes while we crawl | Certain | Low | The as-of cutoff and `fetched_at` on every row; the freshness project reconciles later |

---

## 20. Decision log

| # | Decision | Why | Trade-off |
|---|---|---|---|
| 1 | Postgres is the task queue (not SQS or Kafka) | Task state changes in the same transaction as source and cell state; per-host budgets are plain SQL; operators can inspect everything with SQL; hundreds of tasks per second is comfortable for Postgres | We own the claim and lease logic, so it gets a state machine model and chaos tests |
| 2 | Raw files are content-addressed | Free deduplication, immutability, safe retries | File names mean nothing, so we need the manifest |
| 3 | The manifest is an Iceberg table filled by one batch committer | SQL over hundreds of millions of rows, cheap storage, incremental reads later | A few minutes of lag; one more small process |
| 4 | Glue and Athena in prod | No servers to run | AWS-specific; local dev uses the SQL catalog and DuckDB |
| 5 | Python | Best libraries for HTTP, browsers and Iceberg | Slower than JVM languages, which doesn't matter when politeness sets the pace |
| 6 | One connector per platform | Don't repeat yourself; sources are config | Platform quirks live in config, which needs validation |
| 7 | No Kafka, Temporal or Spark in this project | You aren't going to need them for a backfill | Revisit in the freshness project if a measured need appears |
| 8 | Store raw files only; no parsing here | Separates the two hardest problems; the archive allows reprocessing forever | Nobody can use clean records until the parsing project ships |
| 9 | Records requests are a first-class source | Needed for honest coverage | Slow, manual, and paced by agencies |

---

## 21. Future: what this data will be used for (not built here)

- **A parsing agent** reads new raw files from the manifest (using Iceberg's "what's new since snapshot X") and writes structured records to a `permits.records` table, each record pointing back to its raw file's hash and its location in that file.
- **Normalization** into a common schema (for building permits, BLDS, an open standard for building permit data), plus geocoding.
- **Entity resolution:** linking permits to parcels, addresses, contractors and projects, and merging the same permit seen in several sources.
- **Products:** a permit search API, alerts on new permits, construction activity indices, site screening, insurance risk features, contractor intelligence, policy research.

Hooks this project already provides: hash-based lineage for every byte; a manifest that supports incremental reads; per-source metadata; a clean as-of cutoff.

---

## 22. Future: keeping it fresh (not built here)

The freshness project adds a scheduler and change detection on top of the same registry, connectors, queue, raw store and manifest:

- **Probe, then pull.** Check cheap change signals first (HTTP `ETag` and `Last-Modified`, Socrata's `:updated_at` field, ArcGIS's `lastEditDate`), and download only when something changed.
- **Incremental tasks.** Each connector gets `plan_incremental(source, since)`, re-reading a small overlap window to catch late-arriving records.
- **Record-level change detection** (after parsing): hash each normalized record; keep every version with "valid from" and "valid to" dates; order versions by the source's own timestamps, not by when we saw them; mark a record deleted only after it is missing from two or more complete snapshots.
- **A freshness scheduler** with tiers (daily for the largest jurisdictions, weekly or monthly for the rest), adapting to how often each source actually changes, and rechecking open permits more often than closed ones.
- **Monthly re-discovery,** reusing the `GONE` and `BROKEN` loops that already exist.
- **Possibly a change stream** (for example Kafka) for downstream consumers, if a measured need appears.

---

## Appendix A: letter templates

Replace every `{{PLACEHOLDER}}`. Keep letters short and polite.

### A.1 State or local public records request

```text
Subject: Public records request: permit records, {{DATE_FROM}} to {{DATE_TO}}

Dear Records Custodian,

Under the {{STATE_LAW_NAME}} ({{STATUTE_CITATION}}), I request an electronic copy of the
following records held by {{AGENCY_NAME}}:

A data export (CSV or Excel) of all permits of these types applied for, issued, or finaled
between {{DATE_FROM}} and {{DATE_TO}}: {{PERMIT_TYPES}}.

If your system has them, please include: permit number, permit type and subtype, work
description, status, application date, issue date, final or expiration date, site address,
parcel number, valuation, and contractor name and license number.

I am asking for an export from your existing permitting system, not copies of individual
documents. If any part is exempt, please release the rest and cite the exemption for
anything withheld.

Please send the records electronically to this email address. If fees will exceed
${{FEE_LIMIT}}, please send an itemized estimate before starting. I am happy to receive
large records in installments.

Thank you for your help.

{{REQUESTER_NAME}}
{{ORGANIZATION}}
{{EMAIL}} | {{PHONE}}
{{MAILING_ADDRESS}}
```

### A.2 Federal FOIA request

```text
Subject: FOIA request: {{RECORD_DESCRIPTION}}, {{DATE_FROM}} to {{DATE_TO}}

To the FOIA Officer, {{AGENCY_NAME}}:

Under the Freedom of Information Act, 5 U.S.C. 552, I request the following records:
{{RECORD_DESCRIPTION}}, for {{DATE_FROM}} through {{DATE_TO}}.

I request the records in electronic, machine-readable form (for example, CSV or Excel
exports of database records) where they are readily reproducible in that form.

Fee category: {{FEE_CATEGORY}}. I agree to pay fees up to ${{FEE_LIMIT}}; please contact me
before incurring higher fees.

If any records are withheld, please cite the specific exemption and release all reasonably
segregable portions.

{{REQUESTER_NAME}}, {{ORGANIZATION}}
{{EMAIL}} | {{PHONE}} | {{MAILING_ADDRESS}}
```

Note: a company requesting records for business use is usually a "commercial use" requester under FOIA, which means search, review and copying fees can apply.

### A.3 Follow-up

```text
Subject: Follow-up: records request {{TRACKING_NUMBER}}, filed {{FILED_DATE}}

Hello,

I'm following up on my request filed on {{FILED_DATE}} (tracking number {{TRACKING_NUMBER}})
for {{SHORT_DESCRIPTION}}. Could you share when I can expect a response or the first
installment?

Thank you,
{{REQUESTER_NAME}}
```

### A.4 Asking an agency for a bulk export (informal, before or instead of a formal request)

```text
Subject: Request for a bulk export of permit data

Hello {{NAME}},

We are building an archive of public permit records. Your online portal has the records we
need, but downloading them page by page would put unnecessary load on your system. Could you
provide a bulk export (CSV) of permits from {{DATE_FROM}} to {{DATE_TO}}, or API access?
We are glad to file a formal public records request if you prefer.

Thank you,
{{REQUESTER_NAME}} | {{EMAIL}}
```

---

## Appendix B: checklists

### B.1 New connector

- [ ] Implements `probe`, `plan` and `run`; `platform` and `version` are set.
- [ ] Talks to the outside world only through the Fetcher.
- [ ] Fixtures exist for `DONE`, `RETRY` (429 and 503), pagination or `SPLIT`, `BLOCKED` (login page and CAPTCHA), `GONE` (404), `BROKEN` (missing fields), and a fake-success `200` error page.
- [ ] A property test proves `SPLIT` children exactly cover the parent slice.
- [ ] Saved counts are checked against reported counts wherever the platform reports them.
- [ ] Passes the `verify-connector` suite against the mock portal.
- [ ] Its fingerprint rule is added to `config/fingerprints.yaml`.
- [ ] Live smoke test passed on 3 real sources in staging at the default rate.
- [ ] Platform terms reviewed and recorded in `config/platforms.yaml`. For a vendor, attach the three fresh staging receipts to its entry.
- [ ] Code reviewed, `version` bumped, changelog updated.

### B.2 Source sign-off

- [ ] Issuer and `source_cells` are correct.
- [ ] Every task is in a final state; every `dead` task is resolved.
- [ ] Tier 1 checks passed, or are waived in writing.
- [ ] Cell statuses and coverage dates are updated.
- [ ] A records request is filed for any missing years.

### B.3 Launch readiness (before crawling at scale in Phase 4)

- [ ] Counsel has approved section 15.
- [ ] The crawler page is live and the contact mailbox is monitored.
- [ ] Alerts are wired up and tested.
- [ ] Dashboards are live.
- [ ] The on-call rotation is set and the runbook walkthrough is done.
- [ ] Phase 2 chaos and politeness tests passed.
- [ ] A database restore from backup has been tested.

### B.4 Daily on-call

- [ ] Throughput normal compared with yesterday
- [ ] New `dead` tasks triaged
- [ ] New `broken`, `blocked` and `gone` sources triaged
- [ ] Paused hosts reviewed
- [ ] Committer lag under 30 minutes
- [ ] Records requests due today handled
- [ ] Daily note posted

---

## Appendix C: references

**Government and data sources**

- Census Bureau, Government Organization Summary Report 2022 and 2025 (91,438 local governments in 2025): https://www.census.gov/library/publications/2026/econ/govtorg2225.html
- Census Bureau, 2025 Government Organization counts and the Organization Public Use File: https://census.gov/newsroom/press-releases/2025/government-organization-counts.html
- Census Bureau, Building Permits Survey: https://www.census.gov/construction/bps/ (survey design: https://bhs.econ.census.gov/bhs/bps/about.html; how the permit-place list is canvassed: https://census.gov/construction/bps/forms.html)
- Federal Environmental Review and Authorization Inventory: https://cms.permits.performance.gov/tools/federal-environmental-review-and-authorization-inventory
- Texas Government Code 481.125 (state permit list requirement): https://codes.findlaw.com/tx/government-code/gov-t-sect-481-125/
- Washington Office of Regulatory Innovation and Assistance (Regulatory Handbook and agency permit catalogs): https://www.oria.wa.gov/site/alias__oria/8406/EO-25-03-Agency-Catalogs.aspx
- CISA official list of .gov domains: https://github.com/cisagov/dotgov-data/
- EPA ECHO data downloads (weekly refresh): https://echo.epa.gov/tools/data-downloads
- FCC ULS daily and weekly files: https://www.fcc.gov/uls/transactions/daily-weekly
- New Jersey DCA Construction Reporter: https://www.nj.gov/dca/codes/reporter/

**Platforms and discovery tools**

- Socrata Discovery API: https://dev.socrata.com/docs/other/discovery
- Socrata system fields (`:updated_at`): https://dev.socrata.com/docs/system-fields
- ArcGIS web feature layer query patterns (pagination, `exceededTransferLimit`): https://pro.arcgis.com/en/pro-app/help/data/services/web-feature-layer-query-patterns.htm
- ArcGIS Server default 1,000-record query limit: https://support.esri.com/en-us/knowledge-base/how-to-return-more-than-1000-query-results-for-arcgis-s-000001159
- Accela Citizen Access CSV export of search results: https://help.accela.com/Content/ACAadmin/Admin/searchExportCSV.htm
- crt.sh certificate transparency search: https://crt.sh/
- Common Crawl index server and CDXJ index: https://index.commoncrawl.org/ and https://commoncrawl.org/cdxj-index

**Storage and Iceberg**

- S3 conditional writes (`If-None-Match`): https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html
- Enforcing conditional writes with a bucket policy: https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html
- S3 performance per prefix: https://docs.aws.amazon.com/AmazonS3/latest/userguide/optimizing-performance.html
- PyIceberg (catalogs, appends): https://py.iceberg.apache.org/ and https://py.iceberg.apache.org/api

**Records law**

- FOIA.gov, how to make a request: https://www.foia.gov/how-to.html
- DOJ launch of the National FOIA Portal: https://www.justice.gov/opa/pr/department-justice-announces-launch-national-foia-portal
- EPA FOIA request process (20 working days, extensions): https://19january2021snapshot.epa.gov/foia/foia-request-process_.html
- *McBurney v. Young* (residency limits on state records requests): https://en.wikipedia.org/wiki/McBurney_v._Young
- MuckRock API: https://www.muckrock.com/api/
- California Health and Safety Code 19851 (copying building plans): https://california.public.law/codes/health_and_safety_code_section_19851





