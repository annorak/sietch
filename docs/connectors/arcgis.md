# ArcGIS

The `published_data` policy covers public layer metadata and the documented feature and map layer query operations. [Feature layer queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-feature-service-layer/) and [map layer queries](https://developers.arcgis.com/rest/services-reference/enterprise/query-map-service-layer/)

Set `layer_url` to a numeric FeatureServer or MapServer layer with Query
capability. The probe can resolve a service root with one identifiable permit
layer. It samples feature attributes and requests a count. Among fields with
the ArcGIS date type, the probe prefers an issue or issuance date, then a final
or approval date, then an application or filing date. Its notes record the
candidates and the choice. A tie at the highest rank leads to a full snapshot.

For hosted ArcGIS feature layers with no copyright publisher, the probe checks
the service's item ID against the public item's exact service URL and organization
ID, then uses that organization's published name. Owner usernames do not establish
publisher identity. Populated fields labeled Project Number or License Number
can identify records when the layer metadata establishes a license or permit dataset.

Version 3 starts every slice with `returnCountOnly=true`. On layers that support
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

With a date field and a usable date range, the plan collects dated features
from `date_from` through the earlier of `date_to` and `BACKFILL_AS_OF`,
inclusive. A separate `date_field IS NULL` query collects undated features,
including pending applications. An undated slice over the layer cap splits
by object-ID range until each part fits. Each returned feature must contain
the selected date attribute with a null value.

Tier 1 compares the unfiltered layer count with four counts: dated features
saved, undated features saved, features before `date_from`, and features after
`BACKFILL_AS_OF`. The last two come from count queries and remain in the
evidence. A discrepancy fails `total_reconciles`.

Without a usable date field or range, the connector queries the whole layer
with `where=1=1`. The snapshot retains undated and post-cutoff features.
Its cutoff tag identifies the run. Historical coverage requires separate evidence.

Queued version 2 snapshots with a `to` parameter finish using their original
upper date bound, including any object-ID partitions. Replanning adds the
unfiltered snapshot. Tier 1 requires that whole snapshot and still reports failures
in the older tasks.

Run `uv run --locked python tests/verify_connector.py arcgis` offline.
