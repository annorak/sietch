# Directory indexes

Use `directory_index` for an Apache or nginx archive with an `Index of /...` heading and a `pre`, `table`, or `ul` listing.

## Add a source

Substitute an existing issuer ID, permit type, and reviewed archive URL. Use the archive's final URL, including its trailing slash.

```sh
permits sources add \
  --issuer us-xx-city-example \
  --platform directory_index \
  --cells building \
  --url https://archive.example.test/permits/ \
  --config '{"filename_pattern":"(?i)^issued-.*\\.pdf$","max_depth":2,"publisher_page":"https://town.example.test/permit-reports"}'
```

The discovery worker compares the publisher's name with the issuer. If the index lacks a publisher heading, supply a `publisher_page` that names the issuer and links directly to the configured directory. The probe also needs a matching file or an in-scope subdirectory. The worker plans the first tasks when verification succeeds. Check `permits sources show <source-id>` for the result.

| Setting | Behavior |
| --- | --- |
| `filename_pattern` | Regular expression searched against the decoded filename. The default selects PDF, CSV, XLS, XLSX, and ZIP, ignoring case. |
| `max_depth` | Number of subdirectory levels below the root. Defaults to 3. Use 0 to download only files at the root. |
| `publisher_page` | Optional public page supplying publisher evidence for a bare index. |

Each directory task archives the listing and queues its matching files and immediate subdirectories. Matching files at the depth limit are included. Parent, sort, and external links are ignored. A valid empty directory finishes with no children.

Version 4 counts skipped links by depth, filename pattern, duplicate path, nonchild path, or invalid/out-of-tree URL. Tier 1 aggregates those counts across the source.

PDFs require the PDF signature. CSV, spreadsheet, and ZIP files use the bulk-file validators. Other explicitly selected formats must have a nonempty body and pass checks for HTML and error responses. The connector archives whole files and leaves permit counts and coverage dates unknown. Review the publisher's terms, archive scope, and years covered for each source.

Run the fixtures with `uv run --locked python tests/verify_connector.py directory_index`.
