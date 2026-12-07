# PDF listings

Use `pdf_listing` for an issuer that publishes permit reports as PDFs on a public HTML page. The Fayette County fixture models its weekly "Permits Issued" reports with synthetic links and PDF bytes.

## Add a source

Substitute an existing issuer ID, permit type, and reviewed listing URL.

```sh
permits sources add \
  --issuer us-ga-fayette-county \
  --platform pdf_listing \
  --cells building \
  --url https://county.example.test/permits/issued.html \
  --config '{"link_selector":"#reports a[href]","keyword":"Permits Issued","next_selector":"a.next"}'
```

The discovery worker checks the page, the issuer shown in its title or heading (falling back to the named publisher or Open Graph site name), and the `%PDF-` signature of one selected report. It plans the first tasks when verification succeeds. Use `permits sources show <source-id>` to see the result.

## Select reports and pages

| Setting | Behavior |
| --- | --- |
| `url` | Starting page. Supply it in the JSON or with `--url`. |
| `link_selector` | CSS selector for report anchors. An explicit selector can match extensionless download links. By default the connector selects links whose path ends in `.pdf`, ignoring case. |
| `keyword` | Optional case-insensitive substring of the anchor text or URL. When both filters are present, links must pass both. |
| `next_selector` | Optional CSS selector for the next page. Leave it out for a single listing. The final page must have no matching link. |
| `max_pages` | Maximum pages per listing, including the first. Defaults to 100. |

The connector archives each validated listing, resolves links against its final URL and HTML `base`, and queues one file task per distinct report URL. Repeated links across pages reuse the same file task. Tier 1 reports links excluded by selector, keyword, extension, or duplication. Each file download must start with `%PDF-`. An invalid signature fails that file task.

Version 4 queues usable reports even if another selected report link is malformed or the next page cannot be followed. An `invalid_link` item records the parent listing task and reason. A malformed report also records its zero-based position in the selected links. Inspect the archived listing to identify the gap. After a publisher correction, rerun the parent listing and review the earlier failed item. An entirely unusable listing or a selector that matches the wrong element type still fails page validation.

PDFs are archived whole. Their permit counts and date coverage stay unknown until the reports are examined. Review the publisher's terms and historical coverage for each source.

Run the fixtures with `uv run --locked python tests/verify_connector.py pdf_listing`.
