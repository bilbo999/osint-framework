"""`Source` constants for the built-in collectors.

`Source.name` is the stable key used by Finding.source, Evidence.source and
config/scoring.yaml `confidence.source_reliability` (reliability itself is configuration).
"""

from __future__ import annotations

from app.domain.source import Source, SourceKind

DNS = Source(name="dns", display_name="DNS", kind=SourceKind.DNS)

RDAP = Source(
    name="rdap",
    display_name="RDAP (Registration Data Access Protocol)",
    kind=SourceKind.RDAP,
    homepage_url="https://www.icann.org/rdap",
    terms_url="https://www.iana.org/help/terms-of-service",
)

TLS = Source(name="tls", display_name="Public TLS certificate", kind=SourceKind.TLS)

CRTSH = Source(
    name="crtsh",
    display_name="crt.sh (Certificate Transparency)",
    kind=SourceKind.CERTIFICATE_TRANSPARENCY,
    homepage_url="https://crt.sh",
    terms_url="https://crt.sh",
)

LOCAL_PARSER = Source(
    name="local_parser", display_name="Local deterministic parser", kind=SourceKind.LOCAL_PARSER
)
