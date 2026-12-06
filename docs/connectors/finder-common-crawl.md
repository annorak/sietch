# Common Crawl index finder

The `published_data` policy applies to the public collection metadata and CDX pagination endpoints at `index.commoncrawl.org`. Each request runs through the Fetcher with the finder allowance and global host budget. Search a reviewed public permit URL prefix and save the returned index records as evidence. [Common Crawl index server](https://index.commoncrawl.org/)

A count query can return HTTP 404 with a JSON message naming the requested URL and reporting zero captures. The finder validates that message against the exact query, stores the original response and records a zero count. An ambiguous error or a missing page after a positive count leaves the search incomplete. Only successful HTTP responses are eligible for cache reuse. [Common Crawl client response handling](https://github.com/commoncrawl/cdx_toolkit/blob/main/cdx_toolkit/__init__.py#L48-L56)
