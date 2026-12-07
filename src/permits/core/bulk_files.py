"""Resolve a reviewed bulk declaration into the exact files it names."""

from urllib.parse import urlsplit

from permits.core.models import Params, TaskSpec


def _file(url: object, file_format: object) -> TaskSpec:
    if not isinstance(url, str):
        raise TypeError("Bulk files need a download URL")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as error:
        raise ValueError("Invalid bulk file URL") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or any(char.isspace() for char in url)
    ):
        raise ValueError("Expected a public HTTP or HTTPS file URL")
    if file_format is None:
        file_format = parsed.path.rsplit(".", 1)[-1].lower()
    if file_format not in ("csv", "xls", "xlsx", "zip", "pdf"):
        raise ValueError("Bulk files require a csv, xls, xlsx, zip or pdf format")
    assert isinstance(file_format, str)
    return TaskSpec(
        kind="file", params={"url": url, "format": file_format}, host=parsed.hostname
    )


def declared_file_tasks(params: Params) -> list[TaskSpec]:
    """Validate one declared URL or a fixed list using the same file contract."""
    if "urls" not in params:
        return [_file(params.get("url"), params.get("format"))]
    if "url" in params:
        raise ValueError("Configure either url or urls for a bulk source")
    urls = params.get("urls")
    if not isinstance(urls, list) or not urls:
        raise ValueError("A bulk file set requires a nonempty list of URLs")
    files = [_file(url, params.get("format")) for url in urls]
    if len({spec.params["url"] for spec in files}) != len(files):
        raise ValueError("Bulk file URLs must be unique")
    return files
