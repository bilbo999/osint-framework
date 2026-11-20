"""Public TLS certificate presented by a domain (handshake only, no data sent)."""

from __future__ import annotations

from datetime import UTC
from typing import ClassVar

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import ExtensionOID, NameOID
from pydantic import JsonValue

from app.collectors.base import Collector
from app.collectors.builtin._support import (
    canonical_serial,
    option_int,
    target_domain,
    tls_fetcher_of,
)
from app.collectors.builtin.sources import TLS
from app.collectors.errors import PermanentCollectorError
from app.collectors.tls import NoCertificateError
from app.domain import (
    EntityType,
    EvidenceKind,
    Finding,
    FindingType,
    RateLimit,
    RelationHint,
    RelationType,
    Source,
    Target,
    TargetType,
)


def _sans(cert: x509.Certificate) -> list[str]:
    try:
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    except x509.ExtensionNotFound:
        return []
    san = ext.value
    assert isinstance(san, x509.SubjectAlternativeName)  # noqa: S101 - narrows the type
    return [str(n) for n in san.get_values_for_type(x509.DNSName)]


def _matches(host: str, pattern: str) -> bool:
    pattern = pattern.lower()
    if pattern.startswith("*."):
        return "." in host and host.split(".", 1)[1] == pattern[2:]
    return host == pattern


class TlsCertificateCollector(Collector):
    name: ClassVar[str] = "tls_certificate"
    description: ClassVar[str] = "Public TLS leaf certificate presented by the domain (port 443)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
    source: ClassVar[Source] = TLS
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=5, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.CERTIFICATE})

    async def collect(self, target: Target) -> list[Finding]:
        domain = target_domain(target)
        port = option_int(self.config.options, "port", 443)
        try:
            der = await tls_fetcher_of(self.deps).fetch_certificate(
                domain, port, self.config.timeout_seconds
            )
        except NoCertificateError:
            return []  # the host simply does not serve TLS: not an error
        try:
            cert = x509.load_der_x509_certificate(der)
        except ValueError as exc:
            raise PermanentCollectorError("unparsable certificate") from exc

        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.TLS_CERTIFICATE,
            content=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            content_type="application/x-pem-file",
            request_summary=f"TLS handshake {domain}:{port}",
        )
        serial = canonical_serial(cert.serial_number)
        not_after = cert.not_valid_after_utc
        sans = sorted({n.lower() for n in _sans(cert)})  # wildcards are kept as presented
        common_names = [
            str(a.value) for a in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        ]
        sha256 = cert.fingerprint(hashes.SHA256()).hex()
        metadata: dict[str, JsonValue] = {
            "serial": serial,
            "issuer": cert.issuer.rfc4514_string(),
            "subject": cert.subject.rfc4514_string(),
            "not_before": cert.not_valid_before_utc.isoformat(),
            "not_after": not_after.isoformat(),
            "sans": list(sans),
            "expired": not_after < self.deps.clock().astimezone(UTC),
            "sha256": sha256,
            # The trust chain is not validated; these flags record what would have failed.
            "hostname_mismatch": not any(_matches(domain, n) for n in (sans or common_names)),
            "self_signed": cert.issuer == cert.subject,
            "port": port,
        }
        return [
            self.new_finding(
                target,
                type=FindingType.CERTIFICATE,
                value=serial,
                raw_value={"serial": serial, "sha256": sha256},
                evidence=evidence,
                relation_hint=RelationHint(
                    subject_type=EntityType.DOMAIN,
                    subject_value=domain,
                    relation=RelationType.HAS_CERTIFICATE,
                ),
                metadata=metadata,
            )
        ]
