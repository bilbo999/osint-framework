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

TEAM_CYMRU = Source(
    name="team_cymru",
    display_name="Team Cymru IP-to-ASN mapping (DNS)",
    kind=SourceKind.DNS,
    homepage_url="https://www.team-cymru.com/ip-asn-mapping",
    terms_url="https://www.team-cymru.com/ip-asn-mapping",
)

MAXMIND_GEOLITE2 = Source(
    name="maxmind_geolite2",
    display_name="MaxMind GeoLite2 (local database)",
    kind=SourceKind.LOCAL_DATABASE,
    homepage_url="https://dev.maxmind.com/geoip/geolite2-free-geolocation-data",
    terms_url="https://www.maxmind.com/en/geolite2/eula",
)

GRAVATAR = Source(
    name="gravatar",
    display_name="Gravatar",
    kind=SourceKind.HTTP_API,
    homepage_url="https://gravatar.com",
    terms_url="https://docs.gravatar.com/api/profiles/rest-api/",
)

HIBP = Source(
    name="hibp",
    display_name="Have I Been Pwned",
    kind=SourceKind.HTTP_API,
    homepage_url="https://haveibeenpwned.com",
    terms_url="https://haveibeenpwned.com/API/v3#AcceptableUse",
    requires_api_key=True,
)

GITHUB_API = Source(
    name="github_api",
    display_name="GitHub REST API",
    kind=SourceKind.HTTP_API,
    homepage_url="https://docs.github.com/rest",
    terms_url="https://docs.github.com/site-policy/github-terms/github-terms-of-service",
)

GITLAB_API = Source(
    name="gitlab_api",
    display_name="GitLab REST API",
    kind=SourceKind.HTTP_API,
    homepage_url="https://docs.gitlab.com/ee/api/",
    terms_url="https://handbook.gitlab.com/handbook/legal/policies/website-terms-of-use/",
)

HTTP_PUBLIC = Source(
    name="http_public",
    display_name="Public HTTP response headers",
    kind=SourceKind.PUBLIC_WEB,
    homepage_url=None,
    terms_url=None,
)
