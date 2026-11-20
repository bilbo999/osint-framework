"""Fake TLS fetcher and a synthetic certificate generator for tests: no network."""

from __future__ import annotations

from datetime import datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def make_certificate_der(
    common_name: str,
    *,
    sans: list[str] | None = None,
    not_before: datetime,
    valid_days: int = 90,
    serial: int = 0x0A1B2C3D4E5F,
    issuer_cn: str = "Example Test CA",
) -> bytes:
    """Synthetic certificate (throw-away key) for `common_name`; self-signed if issuer == cn."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(not_before)
        .not_valid_after(not_before + timedelta(days=valid_days))
    )
    if sans:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(n) for n in sans]), critical=False
        )
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


class FakeTlsFetcher:
    def __init__(self, result: bytes | Exception) -> None:
        self.result = result
        self.calls: list[tuple[str, int, float]] = []

    async def fetch_certificate(self, host: str, port: int, timeout: float) -> bytes:
        self.calls.append((host, port, timeout))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result
