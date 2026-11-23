"""/collectors: listing, admin overrides, API keys (write-only), runs."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.collectors.base import CollectorDependencies
from app.core.config import CollectorsConfig
from app.core.security import decrypt_secret
from app.domain.auth import CollectorOverrideRecord
from app.domain.enums import Role
from app.domain.rate_limit import RateLimit
from app.schemas.collector import CollectorUpdate
from app.services.collector_admin import CollectorAdminService, apply_overrides
from tests.unit.api.conftest import KEY_ENV, Api
from tests.unit.api.helpers import API, add_target, new_investigation, scanned_investigation

BASE = f"{API}/collectors"
SECRET = "sk-live-0123456789abcdef-TOPSECRET"


async def test_list_shows_effective_settings_and_key_status(api: Api) -> None:
    client = await api.as_role(Role.VIEWER)

    collectors = {c["name"]: c for c in (await client.get(BASE)).json()}

    assert set(collectors) == {"echo", "keyed"}
    echo = collectors["echo"]
    assert echo["enabled"] is True
    assert echo["status"] == "ready"
    assert echo["supported_targets"] == ["domain"]
    assert echo["rate_limit"] == {"requests": 1000, "per_seconds": 1.0, "burst": None}
    assert echo["api_key"] == {"configured": False, "last4": None, "source": None}
    keyed = collectors["keyed"]
    assert keyed["requires_api_key"] is True
    assert keyed["api_key_env"] == KEY_ENV
    assert keyed["status"] == "missing_api_key"


async def test_get_one_and_unknown(api: Api) -> None:
    client = await api.as_role()
    assert (await client.get(f"{BASE}/echo")).json()["name"] == "echo"
    assert (await client.get(f"{BASE}/nope")).status_code == 404
    assert (
        await client.get(f"{BASE}/runs", params={"investigation_id": str(uuid4())})
    ).status_code == 404


async def test_only_admins_change_collectors(api: Api) -> None:
    for role in (Role.ANALYST, Role.VIEWER):
        client = await api.as_role(role)
        assert (await client.patch(f"{BASE}/echo", json={"enabled": False})).status_code == 403
        assert (
            await client.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})
        ).status_code == 403
        assert (await client.delete(f"{BASE}/keyed/api-key")).status_code == 403
    assert (await api.client().patch(f"{BASE}/echo", json={"enabled": False})).status_code == 401


async def test_patch_overrides_enabled_timeout_and_rate_limit(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)

    response = await admin.patch(
        f"{BASE}/echo",
        json={
            "enabled": False,
            "timeout_seconds": 7.5,
            "rate_limit": {"requests": 3, "per_seconds": 10},
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["enabled"], body["timeout_seconds"], body["status"]) == (False, 7.5, "disabled")
    assert body["rate_limit"]["requests"] == 3
    assert (await admin.get(f"{BASE}/echo")).json()["enabled"] is False  # persisted
    assert any(e.action == "collector.updated" for e in await api.audit())

    # `null` drops the override: back to what collectors.yaml says.
    reset = (await admin.patch(f"{BASE}/echo", json={"enabled": None, "rate_limit": None})).json()
    assert reset["enabled"] is True
    assert reset["rate_limit"]["requests"] == 1000
    assert reset["timeout_seconds"] == 7.5  # untouched


async def test_patch_validation(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    assert (await admin.patch(f"{BASE}/echo", json={})).status_code == 422
    assert (await admin.patch(f"{BASE}/echo", json={"timeout_seconds": 0})).status_code == 422
    assert (await admin.patch(f"{BASE}/echo", json={"timeout_seconds": -1})).status_code == 422
    assert (
        await admin.patch(f"{BASE}/echo", json={"rate_limit": {"requests": 0, "per_seconds": 1}})
    ).status_code == 422
    assert (await admin.patch(f"{BASE}/echo", json={"nonsense": 1})).status_code == 422
    assert (await admin.patch(f"{BASE}/nope", json={"enabled": True})).status_code == 404


# ----------------------------------------------------------------------------- API keys
async def test_api_keys_are_write_only(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)

    put = await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})

    assert put.status_code == 200
    assert put.json()["api_key"] == {"configured": True, "last4": SECRET[-4:], "source": "db"}
    assert put.json()["status"] == "ready"
    for response in (put, await admin.get(f"{BASE}/keyed"), await admin.get(BASE)):
        assert SECRET not in response.text
        assert SECRET[:-4] not in response.text
    # Stored encrypted, decryptable only with the configured key.
    async with api.uow_factory() as uow:
        record = await uow.collector_secrets.get("keyed")
    assert record is not None
    assert SECRET not in record.ciphertext
    decrypted = decrypt_secret(record.ciphertext, SecretStr(api.encryption_key))
    assert decrypted is not None
    assert decrypted.get_secret_value() == SECRET
    assert decrypt_secret(record.ciphertext, SecretStr("A" * 43 + "=")) is None


async def test_api_keys_never_reach_logs_or_the_audit(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)

    with capture_logs() as logs:
        await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})
        await admin.get(BASE)
        await admin.delete(f"{BASE}/keyed/api-key")
        await admin.put(f"{BASE}/keyed/api-key", json={"api_key": "short"})  # 422 path too

    assert SECRET not in repr(logs)
    audit = [e.model_dump_json() for e in await api.audit()]
    assert SECRET not in " ".join(audit)
    assert SECRET[-4:] not in " ".join(audit)  # not even the last digits
    actions = [e.action for e in await api.audit()]
    assert "collector.api_key_set" in actions
    assert "collector.api_key_deleted" in actions


async def test_delete_removes_the_saved_key(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})

    deleted = await admin.delete(f"{BASE}/keyed/api-key")

    assert deleted.status_code == 200
    assert deleted.json()["api_key"]["configured"] is False
    assert deleted.json()["status"] == "missing_api_key"


async def test_environment_keys_win_and_are_reported_as_env(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})
    api.env[KEY_ENV] = "env-key-value-ABCDEFGH"

    key = (await admin.get(f"{BASE}/keyed")).json()["api_key"]

    assert key == {"configured": True, "last4": "EFGH", "source": "env"}
    deleted = await admin.delete(f"{BASE}/keyed/api-key")  # only removes what the UI saved
    assert deleted.json()["api_key"]["source"] == "env"


async def test_api_key_validation_and_unsupported_collectors(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    assert (await admin.put(f"{BASE}/keyed/api-key", json={"api_key": "short"})).status_code == 422
    assert (
        await admin.put(f"{BASE}/keyed/api-key", json={"api_key": "x" * 513})
    ).status_code == 422
    assert (await admin.put(f"{BASE}/keyed/api-key", json={})).status_code == 422
    assert (
        await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET, "x": 1})
    ).status_code == 422
    unsupported = await admin.put(f"{BASE}/echo/api-key", json={"api_key": SECRET})
    assert unsupported.status_code == 422  # `echo` declares no api_key_env
    assert SECRET not in unsupported.text
    assert (await admin.put(f"{BASE}/nope/api-key", json={"api_key": SECRET})).status_code == 404


async def test_saving_keys_needs_an_encryption_key(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    admin = await api.as_role(Role.ADMIN)
    monkeypatch.setattr(
        "app.api.deps.get_env_settings", lambda: SimpleNamespace(encryption_key=None)
    )
    api.app.state.services_cache = None  # rebuild the services with the new environment

    response = await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})

    assert response.status_code == 503
    assert SECRET not in response.text
    assert "OSINT_ENCRYPTION_KEY" in response.json()["detail"]


# ------------------------------------------------------------ what the worker will use
async def test_runtime_merges_overrides_over_yaml_and_injects_saved_keys(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    await admin.patch(f"{BASE}/echo", json={"enabled": False, "timeout_seconds": 3})
    await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})
    registry = api.app.state.registry
    seen: dict[str, SecretStr | None] = {}

    def base_deps(cls: type) -> CollectorDependencies:
        return CollectorDependencies()

    service = CollectorAdminService(
        api.uow_factory,
        registry,
        api.config.collectors,
        env=lambda: api.env,
        encryption_key=SecretStr(api.encryption_key),
        deps_factory=base_deps,
        clock=api.clock,
    )

    runtime = await service.load()

    assert runtime.config.resolve("echo").enabled is False
    assert runtime.config.resolve("echo").timeout_seconds == 3
    assert runtime.config.resolve("keyed").enabled is True  # untouched
    for cls in registry.classes():
        seen[cls.name] = runtime.deps_factory(cls).api_key
    assert seen["echo"] is None
    key = seen["keyed"]
    assert key is not None
    assert key.get_secret_value() == SECRET
    assert SECRET not in repr(key)
    # Disabled collectors are not built at all by the registry.
    built = registry.build_enabled(runtime.config, runtime.deps_factory)
    assert [c.name for c in built] == ["keyed"]


async def test_an_environment_key_beats_the_saved_one_at_runtime(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    await admin.put(f"{BASE}/keyed/api-key", json={"api_key": SECRET})
    env_key = SecretStr("from-the-environment")

    service = CollectorAdminService(
        api.uow_factory,
        api.app.state.registry,
        api.config.collectors,
        env=lambda: api.env,
        encryption_key=SecretStr(api.encryption_key),
        deps_factory=lambda cls: CollectorDependencies(api_key=env_key),
    )

    runtime = await service.load()

    chosen = runtime.deps_factory(api.app.state.registry.get("keyed")).api_key
    assert chosen is env_key


def test_apply_overrides_leaves_the_base_untouched(api: Api) -> None:
    base: CollectorsConfig = api.config.collectors
    merged = apply_overrides(
        base,
        [
            CollectorOverrideRecord(
                collector="echo", rate_limit=RateLimit(requests=1, per_seconds=5)
            )
        ],
    )
    assert merged.resolve("echo").rate_limit == RateLimit(requests=1, per_seconds=5)
    assert base.resolve("echo").rate_limit is None
    assert merged.defaults == base.defaults


async def test_orchestrator_uses_the_runtime_provider(api: Api) -> None:
    """End to end: an admin disables a collector; the next scan does not run it."""
    from app.collectors.registry import CollectorRegistry
    from app.collectors.resilience import (
        CircuitBreakerRegistry,
        DefaultResilientExecutor,
        InMemoryRateLimiter,
    )
    from app.services.orchestrator import InvestigationOrchestrator
    from app.services.persistence import FindingPersister
    from tests.fixtures.fakes import Script, make_collector

    registry = CollectorRegistry()
    registry.register(make_collector("echo", Script()))
    registry.register(make_collector("other", Script()))
    admin = await api.as_role(Role.ADMIN)
    case = await new_investigation(admin)
    await add_target(admin, case["id"])
    runtime = CollectorAdminService(
        api.uow_factory,
        registry,
        api.config.collectors,
        env=lambda: api.env,
        encryption_key=None,
        deps_factory=lambda cls: CollectorDependencies(clock=api.clock),
        clock=api.clock,
    )
    await runtime.update("other", CollectorUpdate(enabled=False), actor="test")
    orchestrator = InvestigationOrchestrator(
        registry=registry,
        executor=DefaultResilientExecutor(InMemoryRateLimiter(), CircuitBreakerRegistry()),
        persister=FindingPersister(api.uow_factory, api.config.settings.evidence, clock=api.clock),
        uow_factory=api.uow_factory,
        deps_factory=lambda cls: CollectorDependencies(clock=api.clock),
        config=api.config,
        clock=api.clock,
        runtime=runtime,
    )

    await orchestrator.run(UUID(case["id"]))

    async with api.uow_factory() as uow:
        runs = await uow.collector_runs.list_by_investigation(UUID(case["id"]))
    assert {r.collector for r in runs} == {"echo"}


# ------------------------------------------------------------------------------ run / runs
async def test_run_queues_only_that_collector(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)  # echo already ran once
    case_id = done["investigation"]["id"]

    response = await client.post(f"{BASE}/echo/run", json={"target_id": done["target"]["id"]})

    assert response.status_code == 202
    assert response.json()["investigation_id"] == case_id
    assert response.json()["job_id"].startswith("inline-")
    runs = (await client.get(f"{BASE}/runs", params={"investigation_id": case_id})).json()
    assert runs["total"] == 2
    assert {r["collector"] for r in runs["items"]} == {"echo"}
    assert runs["items"][0]["is_synthetic"] is False


async def test_run_errors_and_permissions(api: Api) -> None:
    owner = await api.as_role()
    viewer = await api.as_role(Role.VIEWER)
    stranger = await api.as_role()
    done = await scanned_investigation(owner)
    body = {"target_id": done["target"]["id"]}

    assert (await owner.post(f"{BASE}/nope/run", json=body)).status_code == 404
    assert (
        await owner.post(f"{BASE}/echo/run", json={"target_id": str(uuid4())})
    ).status_code == 404
    assert (await owner.post(f"{BASE}/echo/run", json={})).status_code == 422
    assert (await viewer.post(f"{BASE}/echo/run", json=body)).status_code == 403
    assert (await stranger.post(f"{BASE}/echo/run", json=body)).status_code == 404
    assert (
        await stranger.get(f"{BASE}/runs", params={"investigation_id": done["investigation"]["id"]})
    ).status_code == 404
