from __future__ import annotations

from app.collectors import create_registry
from app.core.config import AppConfig
from app.core.settings import REPO_ROOT

PHASE_4A = {"dns_records", "mail_security", "rdap_domain", "tls_certificate", "crtsh"}
PHASE_4B = {
    "reverse_dns",
    "rdap_ip",
    "cymru_asn",
    "geoip_maxmind",
    "email_basics",
    "gravatar",
    "hibp_breaches",
    "username_github",
    "username_gitlab",
    "url_analysis",
    "http_technologies",
    "phone_basics",
    "seed_pivot",
}


def test_registry_discovers_all_builtin_collectors(app_config: AppConfig) -> None:
    registry = create_registry(app_config.collectors, REPO_ROOT)
    assert len(PHASE_4B) == 13
    assert set(registry.names()) >= PHASE_4A | PHASE_4B
    for cls in registry.classes():
        cls.metadata()  # every collector has valid metadata


def test_no_collector_config_refers_to_an_unknown_collector(app_config: AppConfig) -> None:
    registry = create_registry(app_config.collectors, REPO_ROOT)
    assert set(app_config.collectors.collectors) <= set(registry.names())


def test_every_source_has_a_reliability_entry(app_config: AppConfig) -> None:
    registry = create_registry(app_config.collectors, REPO_ROOT)
    reliability = set(app_config.scoring.confidence.source_reliability)
    used = {name for meta in registry.metadata() for name in meta.source_names()}
    assert used - {"default"} <= reliability | {"default"}, used - reliability
