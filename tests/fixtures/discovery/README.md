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
