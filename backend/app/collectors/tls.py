"""Public TLS certificate retrieval (handshake only).

`SocketTlsFetcher` performs a TLS handshake to READ the certificate a public host presents
and closes the connection: it never sends application data (SPECS.md §33). Verification is
disabled (`CERT_NONE`, no hostname check) only so that the certificate can be read from any
host, including expired/self-signed ones; the collector records whether validation would
have failed instead of hiding it.

The host is typed by the user, so it is resolved through a `NetworkGuard` first and the socket is
opened to the validated public address (never to a name the stack would resolve again): a domain
that points at 127.0.0.1 or at an internal host is refused (see `netguard`).
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
from typing import Protocol

from app.collectors.dns import DnspythonResolver
from app.collectors.errors import CollectorTimeoutError, PermanentCollectorError
from app.collectors.netguard import NetworkGuard, PublicNetworkGuard


class NoCertificateError(PermanentCollectorError):
    """The host does not serve TLS (connection refused, name not resolved, failed handshake)."""


class TlsFetcher(Protocol):
    async def fetch_certificate(self, host: str, port: int, timeout: float) -> bytes:
        """Return the DER encoding of the leaf certificate presented by `host:port`."""
        ...


class SocketTlsFetcher:
    def __init__(self, guard: NetworkGuard | None = None) -> None:
        self._guard = guard or PublicNetworkGuard(DnspythonResolver())

    async def fetch_certificate(self, host: str, port: int, timeout: float) -> bytes:
        address = await self._guard.resolve_public(host)  # NonPublicDestinationError: refused
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        writer: asyncio.StreamWriter | None = None
        try:
            _, opened = await asyncio.wait_for(
                asyncio.open_connection(address, port, ssl=context, server_hostname=host),
                timeout=timeout,
            )
            writer = opened
            ssl_object = opened.get_extra_info("ssl_object")
            der: bytes | None = ssl_object.getpeercert(binary_form=True) if ssl_object else None
        except TimeoutError as exc:
            raise CollectorTimeoutError("TLS handshake timeout") from exc
        except (OSError, ssl.SSLError, socket.gaierror) as exc:
            raise NoCertificateError(f"no TLS certificate ({type(exc).__name__})") from exc
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(OSError, ssl.SSLError):
                    await writer.wait_closed()
        if not der:
            raise NoCertificateError("peer presented no certificate")
        return der
