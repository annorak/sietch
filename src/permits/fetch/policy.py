"""Fetch policies declared by platform, including discovery finders."""

from typing import Literal

from permits.core.models import BuiltinFinder

type FetchPolicy = Literal["crawl", "published_data"]

_POLICIES: dict[str, FetchPolicy] = {
    "accela": "crawl",
    "arcgis": "published_data",
    "bulk_file": "published_data",
    "ckan": "published_data",
    "directory_index": "crawl",
    "energov": "crawl",
    "etrakit": "crawl",
    "html_table": "crawl",
    "mock": "crawl",
    "opengov": "crawl",
    "pdf_listing": "crawl",
    "socrata": "published_data",
    "discovery-verify": "crawl",
    BuiltinFinder.WEBSITE: "crawl",
    BuiltinFinder.CERTIFICATES: "crawl",
    BuiltinFinder.COMMON_CRAWL: "published_data",
    BuiltinFinder.REGISTRY: "crawl",
    BuiltinFinder.ARCGIS_HUB: "published_data",
    BuiltinFinder.ARCGIS_ONLINE: "published_data",
    BuiltinFinder.DATA_GOV: "published_data",
    BuiltinFinder.SOCRATA: "published_data",
}


def policy_for_platform(platform: str) -> FetchPolicy:
    """New platforms obey robots until their published API or download is documented."""
    return _POLICIES.get(platform, "crawl")
