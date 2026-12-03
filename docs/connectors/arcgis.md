# ArcGIS

Set `layer_url` to a numeric FeatureServer or MapServer layer with Query
capability. The probe can resolve a service root with one identifiable permit
layer. It samples feature attributes, requests a count, and reports an issue-date
field when exactly one recognized field has the ArcGIS date type.

Version 1 starts every slice with `returnCountOnly=true`. On layers that support
pagination, it requests all fields and geometries with `resultOffset` and
`resultRecordCount`, ordered by the layer's object-ID field. The connector
follows `exceededTransferLimit` even after a short page. Repeated IDs fail
validation. A shortfall against the count returns `RETRY`.

On layers without pagination, `returnIdsOnly=true` establishes the ID range
when one response cannot hold the slice. Child tasks query adjacent, inclusive
ranges and split again as needed. The ranges also work with sparse object IDs.
Concurrent edits can change the results between the count and feature queries.

When `date_field` is known, the upper bound is the earlier of `date_to` and
`BACKFILL_AS_OF`. A known `date_from` supplies the lower bound. Without a date
field the connector saves the published layer as a full snapshot. Its cutoff tag
identifies the run. Historical coverage requires separate evidence.

Run `uv run --locked python tests/verify_connector.py arcgis` offline.
