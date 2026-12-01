"""Decode HTTP response bodies incrementally, checking every gzip member."""

import zlib
from collections.abc import AsyncIterator, Callable

import httpx

from permits.fetch.errors import ShapeError, TemporaryError

ACCEPT_ENCODING = "gzip, identity"
_CHUNK_BYTES = 64 * 1024


async def decoded_chunks(
    response: httpx.Response, check_deadline: Callable[[], None]
) -> AsyncIterator[bytes]:
    check_deadline()
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"gzip", "x-gzip", "identity"}:
        raise ShapeError(f"Unsupported HTTP content encoding {encoding!r}")
    if response.is_stream_consumed or encoding == "identity":
        chunks = (
            response.aiter_bytes(chunk_size=_CHUNK_BYTES)
            if response.is_stream_consumed
            else response.aiter_raw()
        )
        async for chunk in chunks:
            check_deadline()
            yield chunk
    else:
        decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
        async for chunk in response.aiter_raw():
            check_deadline()
            while chunk:
                if decoder.eof:
                    decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
                try:
                    decoded = decoder.decompress(chunk, _CHUNK_BYTES)
                except zlib.error as exc:
                    raise TemporaryError("Invalid HTTP gzip body") from exc
                if decoded:
                    check_deadline()
                    yield decoded
                chunk = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
        if not decoder.eof:
            raise TemporaryError("Incomplete HTTP gzip body")
    check_deadline()
