# HTML permit tables

Use `html_table` for a public page that includes the permit rows in its HTML. Each page task archives the response and sets `saved_count` to the number of data rows. The header and `tfoot` totals are excluded.

## Add a source

Substitute an existing issuer ID, permit type, and reviewed page URL.

```sh
permits sources add \
  --issuer us-xx-city-example \
  --platform html_table \
  --cells building \
  --config '{"url":"https://town.example.test/permits","table_selector":"#issued-permits","required_headers":["Permit","Issued"],"next_selector":"a[rel~=next]"}'
```

The discovery worker validates the selected table and compares the page’s publisher heading with the issuer. If the page has no identifiable publisher heading, the probe checks its publisher metadata or Open Graph site name. It plans the first tasks when verification succeeds. Check `permits sources show <source-id>` for the result.

| Setting | Behavior |
| --- | --- |
| `table_selector` | Must identify exactly one table. Defaults to `table`. |
| `required_headers` | Optional list of case-insensitive header names to require on every page. With no list, a header must contain the word "permit". |
| `next_selector` | Selects the active next-page anchor. Defaults to `a[rel~="next"]`. Set it to `null` for a single-page publication. |
| `empty_selector` | Optional selector for an explicit no-results marker. It allows a header-only table to count as zero rows. |
| `max_pages` | Maximum pages, including the first. Defaults to 100. |

The table must have one row of unique, nonempty column headers. Data rows must have the same number of cells. Nested tables, spanning data cells, and header changes during pagination require review. The final page must omit the active next link. A cycle, cross-origin link, or limit reached with pages outstanding stops the crawl.

Page counts describe the archived HTML. The connector does not infer a source-wide total or earliest issue date. A page can contain records on either side of `BACKFILL_AS_OF`. Review the publisher's terms, pagination order, and historical coverage for each source.

Run the fixtures with `uv run --locked python tests/verify_connector.py html_table`.
