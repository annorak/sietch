"""Match reviewed platform rules against URLs and saved pages."""

from permits.core.models import Fetched, Params


def match_platform(url: str, page: Fetched, rules: Params) -> str | None:
    """Return a platform name when the URL or page markers identify it."""
    raise NotImplementedError
