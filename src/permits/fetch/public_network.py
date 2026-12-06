"""Pin public website requests to addresses vetted before the transport sends."""

import asyncio
import ipaddress
import socket
from typing import Any, cast

from permits.fetch.errors import BlockedError, GoneError, ShapeError, TemporaryError


async def resolve_public_address(host: str, port: int) -> str:
    """Resolve one public address and reject a hostname with any unsafe answer."""
    try:
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except socket.gaierror as error:
        if error.errno in {socket.EAI_NONAME, socket.EAI_NODATA}:
            raise GoneError(f"Domain does not resolve: {host}") from error
        raise TemporaryError(
            f"Failed to resolve website destination: {host}"
        ) from error
    except OSError as error:
        raise TemporaryError(
            f"Failed to resolve website destination: {host}"
        ) from error

    addresses = []
    for record in records:
        address = record[4][0]
        if not isinstance(address, str):
            raise ShapeError("DNS returned an invalid website address")
        address = address.split("%", 1)[0]
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise GoneError(f"Domain does not resolve: {host}")
    for address in addresses:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError as error:
            raise ShapeError("DNS returned an invalid website address") from error
        public_address = (
            parsed.ipv4_mapped
            if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped
            else parsed
        )
        site_local = (
            isinstance(public_address, ipaddress.IPv6Address)
            and public_address.is_site_local
        )
        if not public_address.is_global or public_address.is_multicast or site_local:
            raise BlockedError(
                f"Website discovery refuses a nonpublic destination address for {host}",
                "blocked",
            )
    return addresses[0]


class PinnedNetworkBackend:
    """Vet DNS answers, then dial an IP while HTTPX retains its hostname origin."""

    def __init__(self, backend: object) -> None:
        self._backend = backend

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object | None = None,
    ) -> Any:
        address = await resolve_public_address(host, port)
        return await cast(Any, self._backend).connect_tcp(
            host=address,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: object | None = None,
    ) -> Any:
        return await cast(Any, self._backend).connect_unix_socket(
            path=path, timeout=timeout, socket_options=socket_options
        )

    async def sleep(self, seconds: float) -> None:
        await cast(Any, self._backend).sleep(seconds)
