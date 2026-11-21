"""FindingType -> EntityType mapping (docs/architecture.md, section A.5).

Every finding type is either an entity (a node of the graph) or an attribute of the entity it
describes. `finding_entity_type` returns the former, `None` for the latter.
"""

from __future__ import annotations

from app.analyzers.normalizers import registrable_domain
from app.domain.enums import EntityType, FindingType
from app.domain.finding import Finding

#: Types whose value is a host name: a registrable domain is a `domain`, anything below it
#: (mail.example.com) is a `subdomain`.
HOST_FINDING_TYPES: frozenset[FindingType] = frozenset(
    {
        FindingType.DOMAIN,
        FindingType.MX_RECORD,
        FindingType.NS_RECORD,
        FindingType.REVERSE_DNS,
    }
)

_DIRECT: dict[FindingType, EntityType] = {
    FindingType.SUBDOMAIN: EntityType.SUBDOMAIN,
    FindingType.IP_ADDRESS: EntityType.IP_ADDRESS,
    FindingType.EMAIL: EntityType.EMAIL,
    FindingType.USERNAME: EntityType.USERNAME,
    FindingType.ACCOUNT_PRESENCE: EntityType.USERNAME,
    FindingType.PHONE: EntityType.PHONE,
    FindingType.URL: EntityType.URL,
    FindingType.CERTIFICATE: EntityType.CERTIFICATE,
    FindingType.AUTONOMOUS_SYSTEM: EntityType.AUTONOMOUS_SYSTEM,
    FindingType.PERSON_NAME: EntityType.PERSON,
    FindingType.ORGANIZATION: EntityType.ORGANIZATION,
}

#: Findings that describe an entity instead of being one.
ATTRIBUTE_FINDING_TYPES: frozenset[FindingType] = frozenset(
    {
        FindingType.TLD,
        FindingType.TXT_RECORD,
        FindingType.SPF_POLICY,
        FindingType.DMARC_POLICY,
        FindingType.DOMAIN_REGISTRATION,
        FindingType.NETWORK_REGISTRATION,
        FindingType.GEOLOCATION,
        FindingType.EMAIL_VALIDATION,
        FindingType.PHONE_METADATA,
        FindingType.GRAVATAR_PROFILE,
        FindingType.BREACH_EXPOSURE,
        FindingType.TECHNOLOGY,
    }
)

#: Attribute findings whose `normalized_value` is itself the host of their subject.
HOST_SUBJECT_ATTRIBUTE_TYPES: frozenset[FindingType] = frozenset({FindingType.DOMAIN_REGISTRATION})


def host_entity_type(value: str) -> EntityType:
    """`domain` for a registrable domain, `subdomain` for any other host name."""
    registrable = registrable_domain(value)
    if registrable is not None and registrable == value.strip().lower().rstrip("."):
        return EntityType.DOMAIN
    if registrable is None:
        return EntityType.DOMAIN
    return EntityType.SUBDOMAIN


def finding_entity_type(finding: Finding) -> EntityType | None:
    """Entity type a finding materializes as, or None if it is an attribute."""
    if finding.type in HOST_FINDING_TYPES:
        return host_entity_type(finding.normalized_value)
    return _DIRECT.get(finding.type)


def is_attribute_type(finding_type: FindingType) -> bool:
    return finding_type in ATTRIBUTE_FINDING_TYPES
