from __future__ import annotations

from app.collectors import create_registry
from app.core.config import AppConfig
from app.core.settings import REPO_ROOT

PHASE_4A = {"dns_records", "mail_security", "rdap_domain", "tls_certificate", "crtsh"}


def test_registry_discovers_domain_collectors(app_config: AppConfig) -> None:
    registry = create_registry(app_config.collectors, REPO_ROOT)
    assert set(registry.names()) >= PHASE_4A
    for cls in registry.classes():
        if cls.name in PHASE_4A:
            cls.metadata()  # valid metadata
