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
  worker_id       text,
  outcome         text,                          -- last Outcome name
  last_error      text,
  expected_count  integer,                       -- records the source said this slice holds
  saved_count     integer,                       -- records we saved for this slice
  created_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz,
  UNIQUE (source_id, kind, params_hash)          -- planning twice never creates duplicates
);
CREATE INDEX tasks_claimable ON tasks (lane, priority, next_attempt_at) WHERE status = 'ready';
CREATE INDEX tasks_running ON tasks (lease_until) WHERE status = 'running';

-- Politeness: one row per web server.
CREATE TABLE hosts (
  host                 text PRIMARY KEY,
  min_interval_ms      integer NOT NULL DEFAULT 1000,  -- default: 1 request per second
  next_slot_at         timestamptz NOT NULL DEFAULT now(),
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
  law              text NOT NULL,              -- 'FOIA' or the state law, e.g. 'TX Public Information Act'
  channel          text NOT NULL,              -- agency_portal | email | mail | muckrock | foia_gov
  requester        text NOT NULL,              -- the person (or in-state agent) filing
  status           request_status NOT NULL DEFAULT 'draft',
  tracking_number  text,
  filed_at         date,
  due_at           date,                       -- statutory or promised response date
  next_followup_at date,
  fee_quoted_usd   numeric(10,2),
  fee_paid_usd     numeric(10,2),
  letter_sha256    char(64),                   -- the exact letter we sent, stored in raw/
  notes            text,
  updated_at       timestamptz NOT NULL DEFAULT now()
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
