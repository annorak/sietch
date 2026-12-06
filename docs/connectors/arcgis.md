# ArcGIS

The `published_data` policy covers public layer metadata and the documented feature and map layer query operations. [Feature layer queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-feature-service-layer/) and [map layer queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-map-service-layer/)

Set `layer_url` to a numeric FeatureServer or MapServer layer with Query
capability. The probe can resolve a service root with one identifiable permit
layer. It samples feature attributes, requests a count, and reports an issue-date
field when exactly one recognized field has the ArcGIS date type.

Version 2 starts every slice with `returnCountOnly=true`. On layers that support
pagination, it requests all fields and geometries with `resultOffset` and
`resultRecordCount`, ordered by the layer's object-ID field. The connector
follows `exceededTransferLimit` even after a short page. Repeated IDs fail
validation. A shortfall against the count returns `RETRY`.

When the root needs more than one page, `returnIdsOnly=true` establishes the
ID range and the root schedules two adjacent, inclusive item partitions.
A layer without pagination can split those partitions again. A layer with
pagination reads the ordered pages within each partition. Tier 1 compares
the sum of the partition counts against the root count, including sparse ID ranges.
Concurrent edits can change the results between the count and feature queries.

When `date_field` is known, the upper bound is the earlier of `date_to` and
`BACKFILL_AS_OF`. A known `date_from` supplies the lower bound. Without a date
field the connector saves the published layer as a full snapshot. Its cutoff tag
identifies the run. Historical coverage requires separate evidence.

Run `uv run --locked python tests/verify_connector.py arcgis` offline.
