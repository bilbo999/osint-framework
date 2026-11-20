"""Canonical normalizers with traceability (SPECS.md §7, ADR-012).

Every normalizer returns a `NormalizedValue`: the canonical value plus the ordered list of
`NormalizationStep`s that turned the original into it. A step is recorded only when it
changed something, so an already-canonical value has `steps == []`. The chain is valid for
`Finding` (first step starts at the original, each step starts where the previous ended).

Operation names are stable (they are persisted): strip, lowercase, strip_trailing_dot,
idna_encode, strip_wildcard, compress_ipv6, e164, remove_default_port, sort_query,
strip_at.

Normalizers raise `ValueError` for input that cannot be normalized; they never touch the
network (`registrable_domain` uses the bundled public-suffix snapshot).
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import phonenumbers
import tldextract

from app.domain.finding import NormalizationStep

_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class NormalizedValue:
    value: str
    steps: list[NormalizationStep] = field(default_factory=list)


class _Chain:
    """Accumulates steps; `apply` records one only if the operation changed the value."""

    def __init__(self, raw: str) -> None:
        self.value = raw
        self.steps: list[NormalizationStep] = []

    def apply(self, operation: str, new_value: str) -> None:
        if new_value != self.value:
            self.steps.append(
                NormalizationStep(operation=operation, input=self.value, output=new_value)
            )
            self.value = new_value

    def result(self) -> NormalizedValue:
        return NormalizedValue(self.value, self.steps)


def _idna(host: str) -> str:
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(f"invalid internationalized hostname: {host!r}") from exc


def _normalize_host(chain: _Chain, *, wildcard: bool) -> None:
    chain.apply("strip", chain.value.strip())
    chain.apply("lowercase", chain.value.lower())
    chain.apply("strip_trailing_dot", chain.value.rstrip("."))
    if wildcard:
        chain.apply("strip_wildcard", chain.value.removeprefix("*."))
    chain.apply("idna_encode", _idna(chain.value))


def normalize_domain(raw: str) -> NormalizedValue:
    """ " WWW.Example.COM. " -> "www.example.com"; "*.example.com" -> "example.com"."""
    chain = _Chain(raw)
    _normalize_host(chain, wildcard=True)
    if not chain.value:
        raise ValueError("empty domain")
    return chain.result()


def normalize_email(raw: str) -> NormalizedValue:
    """Trim and lower-case the whole address; IDNA-encode the domain part."""
    chain = _Chain(raw)
    chain.apply("strip", chain.value.strip())
    chain.apply("lowercase", chain.value.lower())
    local, sep, domain = chain.value.rpartition("@")
    if not sep or not local or not domain:
        raise ValueError(f"not an email address: {raw!r}")
    chain.apply("idna_encode", f"{local}@{_idna(domain.rstrip('.'))}")
    return chain.result()


def normalize_ip(raw: str) -> NormalizedValue:
    """Canonical textual form (IPv6 compressed and lower-case)."""
    chain = _Chain(raw)
    chain.apply("strip", chain.value.strip())
    try:
        address = ipaddress.ip_address(chain.value)
    except ValueError as exc:
        raise ValueError(f"not an IP address: {raw!r}") from exc
    chain.apply("compress_ipv6", str(address))
    return chain.result()


def normalize_url(raw: str) -> NormalizedValue:
    """Lower-case scheme and host, IDNA host, drop the default port, sort the query string."""
    chain = _Chain(raw)
    chain.apply("strip", chain.value.strip())
    try:
        parts = urlsplit(chain.value)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"not a URL: {raw!r}") from exc
    if parts.scheme.lower() not in _DEFAULT_PORTS or not parts.hostname:
        raise ValueError(f"not an http(s) URL: {raw!r}")

    scheme = parts.scheme.lower()
    userinfo = parts.netloc.rpartition("@")[0]
    host = parts.hostname  # already lower-cased by urlsplit
    prefix = f"{userinfo}@" if userinfo else ""
    bracketed = f"[{host}]" if ":" in host else host

    def rebuild(h: str, p: int | None) -> str:
        netloc = f"{prefix}{h}" + (f":{p}" if p is not None else "")
        return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))

    chain.apply("lowercase", rebuild(bracketed, port))
    ascii_host = bracketed if ":" in host else _idna(host.rstrip("."))
    chain.apply("idna_encode", rebuild(ascii_host, port))
    chain.apply(
        "remove_default_port", rebuild(ascii_host, None if port == _DEFAULT_PORTS[scheme] else port)
    )
    if parts.query:
        pairs = sorted(parse_qsl(parts.query, keep_blank_values=True))
        sorted_query = urlencode(pairs)
        current = urlsplit(chain.value)
        chain.apply(
            "sort_query",
            urlunsplit(
                (current.scheme, current.netloc, current.path, sorted_query, current.fragment)
            ),
        )
    return chain.result()


def normalize_username(raw: str) -> NormalizedValue:
    """Trim, drop a leading "@" and lower-case."""
    chain = _Chain(raw)
    chain.apply("strip", chain.value.strip())
    chain.apply("strip_at", chain.value.removeprefix("@"))
    chain.apply("lowercase", chain.value.lower())
    if not chain.value:
        raise ValueError("empty username")
    return chain.result()


def normalize_phone(
    raw: str, default_region: str | None = None, *, require_valid: bool = True
) -> NormalizedValue:
    """E.164 form. Numbers without "+" need `default_region` (ISO 3166-1 alpha-2).

    With `require_valid=False`, numbers that are merely *possible* (plausible length) are
    accepted too: reserved fictional ranges such as +1 555 01xx are not "valid" numbers.
    """
    chain = _Chain(raw)
    chain.apply("strip", chain.value.strip())
    try:
        number = phonenumbers.parse(chain.value, default_region)
    except phonenumbers.NumberParseException as exc:
        raise ValueError(f"cannot parse phone number: {raw!r}") from exc
    acceptable = (
        phonenumbers.is_valid_number(number)
        if require_valid
        else phonenumbers.is_possible_number(number)
    )
    if not acceptable:
        raise ValueError(f"invalid phone number: {raw!r}")
    chain.apply("e164", phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164))
    return chain.result()


@lru_cache(maxsize=1)
def _extractor() -> tldextract.TLDExtract:
    # suffix_list_urls=() => use the snapshot bundled with the package: never hits the network.
    return tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)


def registrable_domain(hostname: str) -> str | None:
    """ "a.b.example.co.uk" -> "example.co.uk"; None for IPs, bare TLDs or unknown suffixes."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return None
    return _extractor()(host).top_domain_under_public_suffix or None


def public_suffix(hostname: str) -> str | None:
    """ "a.b.example.co.uk" -> "co.uk"."""
    host = hostname.strip().lower().rstrip(".")
    return _extractor()(host).suffix or None
