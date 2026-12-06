# Catalog fixtures

These are synthetic metadata examples, not captured permit records. They contain
no personal data. Government names and dataset identifiers exercise matching;
the service URLs do not assert that those governments publish those services.

Contracts checked on 2026-12-02:

- [Socrata Discovery API](https://dev.socrata.com/docs/other/discovery)
  uses `results`, `resultSetSize`, `resource`, and `metadata.domain`; pagination
  uses `offset` and `limit`.
- [ArcGIS Online search](https://developers.arcgis.com/rest/users-groups-and-items/search/)
  uses `results`, 1-based `start`, and `nextStart=-1` at the end. The public
  search index exposes at most 10,000 results.
- [Hub Search OpenAPI](https://hub.arcgis.com/api/search/definition/?f=json)
  documents the OGC Records `FeatureCollection`, `features`, `properties`,
  `numberMatched`, 1-based `startindex`, and a maximum `limit` of 100.
- [Data.gov Catalog API](https://resources.data.gov/catalog-api/)
  now uses `https://api.gsa.gov/technology/datagov/v4/search`, `results`, and
  cursor-based `after` pagination. It replaced CKAN. The Fetcher supplies the
  required API key only to that API host and route; fixtures need no key.

No tests fetch these URLs. Public, unauthenticated sample requests verified the
Socrata, ArcGIS Online, and Hub request contracts. Hub returns
`application/geo+json`, while ArcGIS Online returns `application/json` with
`f=json`. Hub's OpenAPI schema was also read directly. Data.gov's authenticated
endpoint was not queried.

Hub rejected sorting by `id` and `properties.id`; the finder uses its documented
default ordering. A capped global search retains observed candidates and queues
issuer searches. An issuer query still at the cap fails with task scope, so its
uncertainty remains visible without stopping the shared finder.

## Labeled finder hits

`matching.psv` describes 64 synthetic permit datasets. Each row has a distinct
dataset ID, a reviewed registry declaration and catalog metadata. The matching
check reads the input columns through `asset` to build each provider's native
response. The Socrata view represents datasets on Socrata. The ArcGIS Online
view includes feature services, map services and filtered items. Hub and
data.gov expose the target URL directly. F1 receives a reviewed declaration
whose service area differs from the publisher.

The columns ending in `_gold` hold independent annotations. `registry_gold` gives
the F1 publisher/platform pair, and `issuer_gold` identifies the F2 publisher in
the fixture issuer roster. A dash means no known label. `skip` marks a hit the
adapter should filter. `target_gold` applies to both Hub and data.gov because
their fixture responses link to the same target. The publisher can be known to
the annotator even when catalog text is ambiguous or a city mirrors a county's
data. Catalogs that leave an identifiable CSV platform unknown lose recall.
