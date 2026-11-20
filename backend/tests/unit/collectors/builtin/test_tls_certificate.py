from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest

from app.collectors.builtin.tls_certificate import TlsCertificateCollector
from app.collectors.errors import CollectorTimeoutError, PermanentCollectorError
from app.collectors.tls import NoCertificateError
from app.core.config import CollectorConfig
from app.domain import EvidenceKind, FindingType, RelationType, Target
from tests.conftest import FIXED_NOW
from tests.fixtures.fake_tls import FakeTlsFetcher, make_certificate_der
from tests.unit.collectors.builtin.conftest import build


def collector(
    config_for: Callable[[str], CollectorConfig], fetcher: FakeTlsFetcher
) -> TlsCertificateCollector:
    return build(TlsCertificateCollector, config_for("tls_certificate"), tls_fetcher=fetcher)


async def test_valid_certificate(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    der = make_certificate_der(
        "example.com",
        sans=["example.com", "WWW.example.com"],
        not_before=FIXED_NOW - timedelta(days=10),
    )
    fetcher = FakeTlsFetcher(der)
    c = collector(config_for, fetcher)
    (finding,) = c.validate_output(domain_target, await c.collect(domain_target))

    assert fetcher.calls == [("example.com", 443, 10.0)]
    assert finding.type is FindingType.CERTIFICATE
    assert finding.value == "0a1b2c3d4e5f"
    meta = finding.metadata
    assert meta["sans"] == ["example.com", "www.example.com"]
    assert meta["expired"] is False
    assert meta["hostname_mismatch"] is False
    assert meta["self_signed"] is False
    assert len(str(meta["sha256"])) == 64
    assert "BEGIN CERTIFICATE" not in str(meta)  # PEM lives in the evidence only
    assert finding.evidence is not None
    assert finding.evidence.kind is EvidenceKind.TLS_CERTIFICATE
    assert finding.evidence.content.startswith("-----BEGIN CERTIFICATE-----")
    assert finding.relation_hint is not None
    assert finding.relation_hint.relation is RelationType.HAS_CERTIFICATE


async def test_expired_and_mismatching_certificate_is_still_read(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    der = make_certificate_der(
        "other.example.net",
        not_before=FIXED_NOW - timedelta(days=200),
        issuer_cn="other.example.net",
    )
    c = collector(config_for, FakeTlsFetcher(der))
    (finding,) = await c.collect(domain_target)
    assert finding.metadata["expired"] is True
    assert finding.metadata["hostname_mismatch"] is True
    assert finding.metadata["self_signed"] is True


async def test_wildcard_san_matches(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    der = make_certificate_der("x", sans=["*.example.com"], not_before=FIXED_NOW)
    c = collector(config_for, FakeTlsFetcher(der))
    target = domain_target.model_copy(update={"value": "www.example.com"})
    (finding,) = await c.collect(target)
    assert finding.metadata["hostname_mismatch"] is False


async def test_no_tls_service_is_empty(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    c = collector(config_for, FakeTlsFetcher(NoCertificateError("refused")))
    assert await c.collect(domain_target) == []


async def test_timeout_and_garbage(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    timeout = FakeTlsFetcher(CollectorTimeoutError("t"))
    with pytest.raises(CollectorTimeoutError):
        await collector(config_for, timeout).collect(domain_target)
    with pytest.raises(PermanentCollectorError):
        await collector(config_for, FakeTlsFetcher(b"not der")).collect(domain_target)
