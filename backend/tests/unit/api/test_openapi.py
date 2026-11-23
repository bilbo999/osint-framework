"""OpenAPI: every SPECS.md §17 / phase-08 endpoint documented, with tags and error schemas."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import AppConfig
from app.main import create_app
from tests.unit.api.conftest import Api

PREFIX = "/api/v1"

#: (method, path) of every endpoint in docs/phases/phase-08.md.
ENDPOINTS: list[tuple[str, str]] = [
    ("get", "/health"),
    ("get", "/health/ready"),
    ("post", "/auth/login"),
    ("post", "/auth/logout"),
    ("get", "/auth/me"),
    ("post", "/auth/tokens"),
    ("delete", "/auth/tokens/{token_id}"),
    ("get", "/investigations"),
    ("post", "/investigations"),
    ("get", "/investigations/{investigation_id}"),
    ("patch", "/investigations/{investigation_id}"),
    ("delete", "/investigations/{investigation_id}"),
    ("post", "/investigations/{investigation_id}/duplicate"),
    ("post", "/investigations/{investigation_id}/close"),
    ("post", "/investigations/{investigation_id}/reopen"),
    ("post", "/investigations/{investigation_id}/scan"),
    ("get", "/investigations/{investigation_id}/progress"),
    ("get", "/investigations/{investigation_id}/export"),
    ("get", "/targets"),
    ("post", "/targets"),
    ("get", "/targets/{target_id}"),
    ("delete", "/targets/{target_id}"),
    ("get", "/findings"),
    ("get", "/findings/{finding_id}"),
    ("get", "/evidence/{evidence_id}"),
    ("get", "/entities"),
    ("get", "/entities/{entity_id}"),
    ("get", "/relationships"),
    ("get", "/relationships/{relationship_id}"),
    ("get", "/graph/{investigation_id}"),
    ("get", "/graph/{investigation_id}/neighbors/{entity_id}"),
    ("get", "/graph/{investigation_id}/path"),
    ("get", "/graph/{investigation_id}/export"),
    ("get", "/scores/{investigation_id}"),
    ("get", "/scores/{investigation_id}/history"),
    ("get", "/scores/{investigation_id}/categories/{name}"),
    ("get", "/reports"),
    ("post", "/reports"),
    ("get", "/reports/{report_id}/download"),
    ("get", "/collectors"),
    ("get", "/collectors/{name}"),
    ("patch", "/collectors/{name}"),
    ("put", "/collectors/{name}/api-key"),
    ("delete", "/collectors/{name}/api-key"),
    ("post", "/collectors/{name}/run"),
    ("get", "/collectors/runs"),
    ("get", "/audit"),
]

SPEC_TAGS = {
    "investigations",
    "targets",
    "findings",
    "entities",
    "relationships",
    "graph",
    "scores",
    "reports",
    "collectors",
}


@pytest.fixture
def spec(app_config: AppConfig) -> dict[str, Any]:
    schema: dict[str, Any] = create_app(app_config).openapi()
    return schema


def test_every_endpoint_is_documented(spec: dict[str, Any]) -> None:
    missing = [
        f"{method.upper()} {path}"
        for method, path in ENDPOINTS
        if method not in spec["paths"].get(f"{PREFIX}{path}", {})
    ]
    assert missing == []


def test_every_resource_of_the_spec_has_a_tag(spec: dict[str, Any]) -> None:
    used = {tag for item in spec["paths"].values() for op in item.values() for tag in op["tags"]}
    assert used >= SPEC_TAGS
    assert {"auth", "audit", "evidence", "health"} <= used


def test_all_operations_are_under_the_versioned_prefix(spec: dict[str, Any]) -> None:
    assert all(path.startswith(f"{PREFIX}/") for path in spec["paths"])
    # /metrics is operational, not part of the versioned API
    assert "/metrics" not in spec["paths"]


def test_authenticated_endpoints_document_the_error_schema(spec: dict[str, Any]) -> None:
    problem_ref = "#/components/schemas/Problem"
    for method, path in ENDPOINTS:
        if path.startswith(("/health", "/auth/login")):
            continue
        responses = spec["paths"][f"{PREFIX}{path}"][method]["responses"]
        for code in ("401", "403", "404", "422", "429"):
            assert code in responses, f"{method} {path} lacks {code}"
            assert responses[code]["content"]["application/json"]["schema"]["$ref"] == problem_ref
    assert "Problem" in spec["components"]["schemas"]


def test_page_schema_names_are_stable(spec: dict[str, Any]) -> None:
    names = set(spec["components"]["schemas"])
    expected = {
        "Page_FindingRead_",
        "Page_InvestigationRead_",
        "Page_TargetRead_",
        "Page_EntityRead_",
        "Page_RelationshipRead_",
        "Page_ReportRead_",
        "Page_CollectorRunRead_",
        "Page_AuditRead_",
        "Page_ScoreHistoryItem_",
    }
    assert expected <= names
    assert not [n for n in names if n.startswith("Page") and n not in expected]
    page = spec["components"]["schemas"]["Page_FindingRead_"]
    assert set(page["properties"]) == {"items", "total", "limit", "offset"}


def test_api_keys_are_not_in_any_response_schema(spec: dict[str, Any]) -> None:
    schemas = spec["components"]["schemas"]
    for name in ("CollectorRead", "ApiKeyStatus"):
        assert not [p for p in schemas[name]["properties"] if p in {"api_key_value", "secret"}]
    assert set(schemas["ApiKeyStatus"]["properties"]) == {"configured", "last4", "source"}
    assert "password_hash" not in str(schemas["UserRead"])
    assert "content" not in schemas["EvidenceSummary"]["properties"]
    assert "content" in schemas["EvidenceRead"]["properties"]


def test_endpoint_inventory_matches_the_documented_paths(spec: dict[str, Any]) -> None:
    documented = {
        (method, path.removeprefix(PREFIX))
        for path, item in spec["paths"].items()
        for method in item
    }
    assert documented == set(ENDPOINTS) | {("get", "/auth/tokens")}


async def test_docs_and_openapi_are_served(api: Api) -> None:
    client = api.client()
    assert (await client.get(f"{PREFIX}/openapi.json")).status_code == 200
    assert (await client.get(f"{PREFIX}/docs")).status_code == 200


async def test_metrics_endpoint_exposes_prometheus_text(api: Api) -> None:
    from app.core import metrics

    metrics.COLLECTOR_RUNS.labels(collector="echo", status="success").inc()
    response = await api.client().get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "osint_collector_runs_total" in response.text
