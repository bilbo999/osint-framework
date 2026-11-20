"""Normalizers: canonical values and valid, stable NormalizationStep chains."""

from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

import pytest

from app.analyzers.normalizers import (
    NormalizedValue,
    normalize_domain,
    normalize_email,
    normalize_ip,
    normalize_phone,
    normalize_url,
    normalize_username,
    public_suffix,
    registrable_domain,
)
from app.domain import Finding, FindingType, ProvenanceKind
from tests.conftest import FIXED_NOW


def _ops(result: NormalizedValue) -> list[str]:
    return [s.operation for s in result.steps]


@pytest.mark.parametrize(
    ("raw", "expected", "ops"),
    [
        (" WWW.Example.COM. ", "www.example.com", ["strip", "lowercase", "strip_trailing_dot"]),
        ("example.com", "example.com", []),
        ("*.example.com", "example.com", ["strip_wildcard"]),
        ("münchen.de", "xn--mnchen-3ya.de", ["idna_encode"]),
        ("MÜNCHEN.de", "xn--mnchen-3ya.de", ["lowercase", "idna_encode"]),
    ],
)
def test_normalize_domain(raw: str, expected: str, ops: list[str]) -> None:
    result = normalize_domain(raw)
    assert result.value == expected
    assert _ops(result) == ops


@pytest.mark.parametrize("raw", ["", "  .", "a..b"])
def test_normalize_domain_rejects_garbage(raw: str) -> None:
    with pytest.raises(ValueError, match=r"domain|hostname"):
        normalize_domain(raw)


def test_normalize_email() -> None:
    result = normalize_email("  Alex.Example@EXAMPLE.org ")
    assert result.value == "alex.example@example.org"
    assert _ops(result) == ["strip", "lowercase"]
    assert normalize_email("a@münchen.de").value == "a@xn--mnchen-3ya.de"
    with pytest.raises(ValueError, match="email"):
        normalize_email("not-an-email")


@pytest.mark.parametrize(
    ("raw", "expected", "ops"),
    [
        ("192.0.2.1", "192.0.2.1", []),
        (" 192.0.2.1 ", "192.0.2.1", ["strip"]),
        ("2001:0DB8:0000:0000:0000:0000:0000:0001", "2001:db8::1", ["compress_ipv6"]),
    ],
)
def test_normalize_ip(raw: str, expected: str, ops: list[str]) -> None:
    result = normalize_ip(raw)
    assert result.value == expected
    assert _ops(result) == ops


def test_normalize_ip_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="IP"):
        normalize_ip("999.1.1.1")


@pytest.mark.parametrize(
    ("raw", "expected", "ops"),
    [
        ("https://a.b.example.co.uk:443/x", "https://a.b.example.co.uk/x", ["remove_default_port"]),
        ("http://Example.COM:80/", "http://example.com/", ["lowercase", "remove_default_port"]),
        ("https://example.com:8443/x", "https://example.com:8443/x", []),
        ("https://example.com/?b=2&a=1", "https://example.com/?a=1&b=2", ["sort_query"]),
        ("https://münchen.de/", "https://xn--mnchen-3ya.de/", ["idna_encode"]),
        ("https://[2001:db8::1]:443/", "https://[2001:db8::1]/", ["remove_default_port"]),
    ],
)
def test_normalize_url(raw: str, expected: str, ops: list[str]) -> None:
    result = normalize_url(raw)
    assert result.value == expected
    assert _ops(result) == ops


def test_normalize_url_rejects_non_http() -> None:
    with pytest.raises(ValueError, match="URL"):
        normalize_url("ftp://example.com/")


def test_normalize_username() -> None:
    assert normalize_username(" @Alex-Example ").value == "alex-example"
    with pytest.raises(ValueError, match="empty"):
        normalize_username(" @ ")


def test_normalize_phone_e164() -> None:
    result = normalize_phone("+34 612 34 56 78")
    assert result.value == "+34612345678"
    assert _ops(result) == ["e164"]
    assert normalize_phone("612 34 56 78", "ES").value == "+34612345678"
    with pytest.raises(ValueError, match="phone"):
        normalize_phone("123")


@pytest.mark.parametrize(
    ("host", "expected", "suffix"),
    [
        ("a.b.example.co.uk", "example.co.uk", "co.uk"),
        ("WWW.Example.com.", "example.com", "com"),
        ("192.0.2.1", None, None),
        ("com", None, "com"),
    ],
)
def test_registrable_domain_offline(host: str, expected: str | None, suffix: str | None) -> None:
    assert registrable_domain(host) == expected
    assert public_suffix(host) == suffix


@pytest.mark.parametrize(
    "normalizer",
    [normalize_domain, normalize_url, normalize_email, normalize_ip, normalize_username],
)
def test_step_chain_is_valid_for_a_finding(
    normalizer: Callable[[str], NormalizedValue],
) -> None:
    inputs: dict[Callable[[str], NormalizedValue], str] = {
        normalize_domain: " *.WWW.Example.COM. ",
        normalize_url: " HTTP://Example.COM:80/?b=1&a=2 ",
        normalize_email: " A@Example.COM ",
        normalize_ip: " 2001:DB8::0:1 ",
        normalize_username: " @Alex ",
    }
    raw = inputs[normalizer]
    result = normalizer(raw)
    assert result.steps, "this input must need at least one step"
    # Finding validates that the chain starts at `value`, is contiguous and ends at normalized.
    finding = Finding(
        type=FindingType.DOMAIN,
        value=raw,
        normalized_value=result.value,
        raw_value=raw,
        normalization_steps=result.steps,
        source="local_parser",
        timestamp=FIXED_NOW,
        confidence=0.5,
        collector="demo",
        investigation_id=uuid4(),
        provenance_kind=ProvenanceKind.DERIVED,
        derived_from=[uuid4()],
    )
    assert finding.normalized_value == result.value
