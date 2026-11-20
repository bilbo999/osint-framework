"""DNS access for collectors: a small protocol plus the dnspython implementation.

Collectors depend on `DnsResolver` (injected through `CollectorDependencies.dns_resolver`) so
tests run with a fake and without network. Only ordinary recursive lookups are made
(SPECS.md §33): no zone transfers (AXFR) and no brute-forcing of names.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

import dns.asyncresolver
import dns.exception
import dns.resolver
from pydantic import BaseModel, ConfigDict

from app.collectors.errors import CollectorTimeoutError, TransientCollectorError


class DnsAnswer(BaseModel):
    """Normalized DNS response. NXDOMAIN / NoAnswer are represented by `records == []`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    rdtype: str
    ttl: int | None = None
    records: list[str]
    nameserver: str | None = None


class DnsResolver(Protocol):
    async def resolve(self, name: str, rdtype: str) -> DnsAnswer:
        """Resolve `name`/`rdtype`. NXDOMAIN/NoAnswer -> empty `records`.

        Raises CollectorTimeoutError on timeout and TransientCollectorError on SERVFAIL or
        other temporary failures. TXT records are returned with their character-strings
        already concatenated (no separators).
        """
        ...


class DnspythonResolver:
    """`DnsResolver` backed by `dns.asyncresolver`. Empty `nameservers` = system resolver."""

    def __init__(self, nameservers: Sequence[str] = (), timeout: float = 5.0) -> None:
        self._nameservers = list(nameservers)
        self._timeout = timeout

    def _build(self) -> dns.asyncresolver.Resolver:
        resolver = dns.asyncresolver.Resolver()
        resolver.lifetime = self._timeout
        resolver.timeout = self._timeout
        if self._nameservers:
            resolver.nameservers = self._nameservers
        return resolver

    async def resolve(self, name: str, rdtype: str) -> DnsAnswer:
        empty = DnsAnswer(name=name, rdtype=rdtype, records=[])
        try:
            answer = await self._build().resolve(name, rdtype)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return empty
        except dns.resolver.NoNameservers as exc:  # SERVFAIL / refused by every server
            raise TransientCollectorError("DNS: no nameserver could answer") from exc
        except dns.exception.Timeout as exc:
            raise CollectorTimeoutError("DNS timeout") from exc
        except dns.exception.DNSException as exc:
            raise TransientCollectorError(f"DNS error: {type(exc).__name__}") from exc

        records: list[str] = []
        for rdata in answer:
            strings = getattr(rdata, "strings", None)
            if rdtype.upper() == "TXT" and strings is not None:
                records.append(b"".join(strings).decode("utf-8", errors="replace"))
            else:
                records.append(rdata.to_text())
        rrset = answer.rrset
        return DnsAnswer(
            name=name,
            rdtype=rdtype,
            ttl=rrset.ttl if rrset is not None else None,
            records=records,
            nameserver=answer.nameserver,
        )
