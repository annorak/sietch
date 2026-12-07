# CentralSquare eTRAKiT

The connector collects issued permits through the anonymous ASP.NET Web Forms search at `Search/permit.aspx`. Bal Harbour Village and the Village of Pinecrest both publish this search. They advertise issue date as `Permit_Main.ISSUED`, accept `EQUALS` with a US month/day/year date, and return CSV from the button labeled **Export to Excel**. Clermont uses the shorter export headings `PERMIT_NO` and `ISSUED`. [Bal Harbour](https://balh-trk.aspgov.com/eTRAKiT/) · [Pinecrest](https://pine-trk.aspgov.com/eTRAKiT/) · [Clermont](https://etrakit.clermontfl.org/ETRAKIT3/)

## Discovery and planning

Probe accepts a landing page or a public permit-search URL. It follows the portal's permit-search link, checks the search field, operator and export action, and queries the configured cutoff date. The agency disclaimer identifies the publisher. Visible permit-type values on the returned grid supply discovery evidence. A count for one day says nothing about the size of the register.

Supply a reviewed `date_from` for the source. Planning creates one item-scoped window per day through the earlier of `date_to` and `BACKFILL_AS_OF`. The connector cannot establish the first available year, count unissued applications, or certify coverage outside those dates. A public lookup limited to permit number, address or parcel needs another publication or a records request. Morgan Hill exposed those three fields during review. Modesto's permit search led to a login. [Morgan Hill](https://morg-trk.aspgov.com/etrakit/) · [Modesto](https://mode-trk.aspgov.com/eTRAKiT/)

## Collection and gaps

Each window opens its own anonymous form session. The connector posts the server's form state and checks the echoed issue-date query. On a nonempty day it requests the native export, checks permit identities and dates, and compares the number of rows with the portal's total. A short export retries. The portal's explicit empty-search message can establish zero. Missing controls, conflicting counts or unexpected bytes leave the window incomplete.

Truncation can affect the export itself. Morgan Hill reported 100 permit-number matches and returned only 50 in the CSV. A truncated day is `BROKEN` until a narrower, verified search is available. Larger window tasks split into disjoint days through the shared window helper.

After a daily export reconciles, each permit number produces a separate `detail` task on the same portal. The native `ActivityNo` link opens the permit. The detail number and issue date must match the exported record. Each published attachment link produces a `file` task. Detail and file tasks have item scope and do not add to the permit count. One public Pinecrest detail listed 140 attachments. Its first PDF link led to a login, so the Fetcher stopped and saved no file. A blocked attachment stays visible as an item gap. [Public Pinecrest detail](https://pine-trk.aspgov.com/etrakit/Search/Permit.aspx?ActivityNo=BL2024-1404)

## Verification and release

Run `uv run --locked python tests/verify_connector.py etrakit`. The offline suite replays sanitized Bal Harbour and Pinecrest responses. On November 17, 2025, Bal Harbour reported and exported 3 permits. Pinecrest reported and exported 19. A separate Bal Harbour search on November 16 returned its empty-result notice. [Fixture provenance](../../tests/connectors/etrakit/recordings/README.md)

All requests use the crawl policy and shared host budgets. The terms review covers the two fixture issuers. Check each additional issuer's access terms before staging it. Production collection requires three fresh, distinct, version-matched staging receipts. [Platform registry](../../config/platforms.yaml) · [Staging receipt procedure](vendor-arena.md#staging-acceptance)

## Change history

Version `2026.12.7.1` adds anonymous issue-date search, daily CSV exports, permit details, and public attachment links. The arena selected candidate B for its date-filter echo and separate search/export reconciliation. The independent judge also selected B. Candidate A supplied direct search URLs and daily planning. Candidate C supplied streaming CSV parsing. The connector uses the portal's reported total because the visible grid can contain only the first page.
