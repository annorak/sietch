# Socrata

The `published_data` policy covers Socrata's dataset endpoints and SoQL queries. [Socrata API endpoints](https://dev.socrata.com/docs/endpoints)

Configure `base_url` with the portal origin and `dataset_id` with its four-by-four ID. The probe reads the column metadata, a sample row and the unfiltered count. Among date columns it prefers issue or issuance dates, then final or approval dates, then application or filing dates. It records its choice and alternatives in the probe notes. A tie for first place or a lack of recognized candidates leaves `date_field` unset.

With a usable `date_field` and a reviewed start date, the planner requests dated windows from `date_from` through the earlier of `date_to` and `BACKFILL_AS_OF`. It also requests one `date_field IS NULL` slice. Socrata JSON can omit a column whose value is null. Both representations qualify for that slice.

The connector counts each slice with `count(*)`. The default `page_size` is 1,000 and `max_results` is 100,000. Dated windows above the cap split by date. A single day above the cap requires operator review. An undated slice above the cap splits at the middle row in Socrata's `:id` order. One child takes IDs below the boundary and the other starts at that ID. Both children retain the null-date predicate.

Without a usable date field or date window, the connector downloads the whole dataset, including null and post-cutoff dates. It orders the SODA 2 `/resource` endpoint by `:id ASC` and advances `$offset` by each page's row count with a fixed `$limit`. It checks for repeated IDs across pages and compares the saved row count with an independent unfiltered `count(*)`. A mismatch returns `RETRY`. [Socrata's full-dataset paging instructions](https://support.socrata.com/hc/en-us/articles/202949268-How-to-query-more-than-1000-rows-of-a-dataset) and [ordering guidance](https://dev.socrata.com/docs/queries/order)

For windowed downloads, Tier 1 reconciles the unfiltered total with dated rows saved, undated rows saved, and the source's counts before `date_from` and after `BACKFILL_AS_OF`. If `date_to` ends earlier than the cutoff, any rows in the intervening period cause the check to fail. A publisher can edit a dataset between requests, so matching counts cannot establish a point-in-time snapshot.

Version 4 also splits whole snapshots above `max_results` into disjoint `:id` ranges. Each range counts and exports its own rows. Tier 1 checks that the ranges meet at the split boundary and their saved counts sum to the root count. Drain version 3 workers before running the split children because older workers read a snapshot as a whole dataset.

Run `uv run --locked python tests/verify_connector.py socrata` offline.
