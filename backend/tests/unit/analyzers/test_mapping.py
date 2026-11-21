from __future__ import annotations

from uuid import uuid4

import pytest

from app.analyzers.mapping import (
    ATTRIBUTE_FINDING_TYPES,
    finding_entity_type,
    host_entity_type,
    is_attribute_type,
)
from app.domain import EntityType, FindingType
from tests.unit.analyzers.builders import finding

EXPECTED_ENTITY = {
    FindingType.DOMAIN: EntityType.DOMAIN,  # registrable domain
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
    FindingType.MX_RECORD: EntityType.DOMAIN,
    FindingType.NS_RECORD: EntityType.DOMAIN,
    FindingType.REVERSE_DNS: EntityType.DOMAIN,
}


@pytest.mark.parametrize("finding_type", list(FindingType))
def test_every_finding_type_is_an_entity_or_an_attribute(finding_type: FindingType) -> None:
    f = finding(uuid4(), finding_type, "example.com")
    entity_type = finding_entity_type(f)
    if finding_type in ATTRIBUTE_FINDING_TYPES:
        assert entity_type is None
        assert is_attribute_type(finding_type)
    else:
        assert entity_type is EXPECTED_ENTITY[finding_type]
        assert not is_attribute_type(finding_type)


def test_the_two_sets_partition_the_enum() -> None:
    assert set(EXPECTED_ENTITY) | ATTRIBUTE_FINDING_TYPES == set(FindingType)
    assert not set(EXPECTED_ENTITY) & ATTRIBUTE_FINDING_TYPES


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("example.com", EntityType.DOMAIN),
        ("mail.example.com", EntityType.SUBDOMAIN),
        ("a.b.example.co.uk", EntityType.SUBDOMAIN),
        ("example.co.uk", EntityType.DOMAIN),
        ("localhost", EntityType.DOMAIN),
    ],
)
def test_host_names_below_the_registrable_domain_are_subdomains(
    value: str, expected: EntityType
) -> None:
    assert host_entity_type(value) is expected


@pytest.mark.parametrize(
    "finding_type", [FindingType.DOMAIN, FindingType.MX_RECORD, FindingType.NS_RECORD]
)
def test_host_valued_findings_follow_the_registrable_rule(finding_type: FindingType) -> None:
    inv = uuid4()
    assert finding_entity_type(finding(inv, finding_type, "mail.example.com")) is (
        EntityType.SUBDOMAIN
    )
    assert finding_entity_type(finding(inv, finding_type, "example.com")) is EntityType.DOMAIN
