"""Network-guard doubles for tests: no DNS, no sockets.

The guard only accepts globally routable addresses, and every reserved range the fixtures use
(`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`) is by definition NOT global. Tests that need
the guard to say "yes" therefore use `PUBLIC_TEST_IP`, a real public address that is only ever
a string here: nothing connects to it.
"""

from __future__ import annotations

from tests.fixtures.fake_dns import FakeResolver

PUBLIC_TEST_IP = "1.1.1.1"


class AllowAnyGuard:
    """Lets the collector through to whatever address the test points it at."""

    def __init__(self) -> None:
        self.hosts: list[str] = []

    async def resolve_public(self, host: str) -> str:
        self.hosts.append(host)
        return host


def public_zone(*names: str) -> FakeResolver:
    """A resolver that answers every given name with `PUBLIC_TEST_IP` (A record)."""
    return FakeResolver({(name, "A"): [PUBLIC_TEST_IP] for name in names})
