"""In-memory DNS resolver for tests: no network."""

from __future__ import annotations

from app.collectors.dns import DnsAnswer


class FakeResolver:
    """Maps (name, rdtype) to a list of records or an exception to raise.

    Unknown names behave like NXDOMAIN/NoAnswer: an empty answer.
    """

    def __init__(self, zone: dict[tuple[str, str], list[str] | Exception] | None = None) -> None:
        self.zone = zone or {}
        self.queries: list[tuple[str, str]] = []

    async def resolve(self, name: str, rdtype: str) -> DnsAnswer:
        self.queries.append((name, rdtype))
        entry = self.zone.get((name, rdtype), [])
        if isinstance(entry, Exception):
            raise entry
        return DnsAnswer(
            name=name,
            rdtype=rdtype,
            ttl=300 if entry else None,
            records=entry,
            nameserver="192.0.2.53",
        )
