# Socrata

The `published_data` policy covers Socrata’s documented dataset endpoints and their SoQL queries. [Socrata API endpoints](https://dev.socrata.com/docs/endpoints)

Configure `base_url` with the portal origin, `dataset_id` with the four-by-four
Socrata ID, and `date_field` with the issue-date column. The probe reads dataset
metadata and a public record sample. When it finds one recognized issue-date
column, it also requests the earliest date. Set the source's `date_from` to the
reviewed start of coverage.

The planner ends the window at the earlier of `date_to` and `BACKFILL_AS_OF`.
The count and page requests share a SoQL predicate that includes the entire last
day. Rows with null issue dates fall outside this predicate and need separate
coverage evidence.

Version 2 requests `count(*) AS total`, then pages by `:id ASC` using `$limit`
and `$offset`. The default `page_size` is 1,000. A count above `max_results`
(default 100,000) splits the date window. A single day above the cap requires
operator review. Each page must have unique IDs and dates inside the window.
A multi-page root below the cap partitions by date so item tasks own the
downloads. For a single day or an exactly full page, one export item uses
the root count and checks all pages for duplicate IDs and the final row count.
A count mismatch returns `RETRY` with the observed and reported counts. A
publisher can edit a dataset between requests, so count equality cannot
establish a point-in-time snapshot.

Run `uv run --locked python tests/verify_connector.py socrata` offline.
