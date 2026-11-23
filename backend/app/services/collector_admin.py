"""Collector administration: enable/disable, timeouts, rate limits and API keys (ADR-005).

* Overrides live in `collector_overrides` and are merged OVER `collectors.yaml`.
* API keys: the environment wins; a key saved from the UI is encrypted with Fernet
  (`OSINT_ENCRYPTION_KEY`) and never returned, logged or audited (only its last 4 characters can
  be read back, via `GET /collectors`).
* `load()` makes this service the `CollectorRuntimeProvider` of the worker, so a change takes
  effect on the next run without restarting anything.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal

from pydantic import SecretStr

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.registry import CollectorRegistry, DependencyFactory
from app.core.config import CollectorOverride, CollectorsConfig
from app.core.security import decrypt_secret, encrypt_secret, last_chars
from app.db.uow import UnitOfWork
from app.domain.auth import CollectorOverrideRecord, CollectorSecretRecord
from app.domain.enums import TargetType
from app.domain.records import AuditEvent
from app.schemas.collector import ApiKeyStatus, CollectorRead, CollectorUpdate
from app.services.errors import (
    FeatureUnavailableError,
    ResourceNotFoundError,
    ServiceValidationError,
)
from app.services.orchestrator import CollectorRuntime

COLLECTOR_UPDATED = "collector.updated"
API_KEY_SET = "collector.api_key_set"
API_KEY_DELETED = "collector.api_key_deleted"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def apply_overrides(
    base: CollectorsConfig, overrides: list[CollectorOverrideRecord]
) -> CollectorsConfig:
    """`collectors.yaml` with the stored overrides merged over it (unset fields inherit)."""
    merged = dict(base.collectors)
    for record in overrides:
        update: dict[str, object] = {}
        if record.enabled is not None:
            update["enabled"] = record.enabled
        if record.timeout_seconds is not None:
            update["timeout_seconds"] = record.timeout_seconds
        if record.rate_limit is not None:
            update["rate_limit"] = record.rate_limit
        if update:
            current = merged.get(record.collector, CollectorOverride())
            merged[record.collector] = current.model_copy(update=update)
    return base.model_copy(update={"collectors": merged})


class _KeyedDependencies:
    """Wraps a dependency factory: a collector without an environment key gets the saved one."""

    def __init__(self, base: DependencyFactory, keys: Mapping[str, SecretStr]) -> None:
        self._base = base
        self._keys = keys

    def __call__(self, collector_cls: type[Collector]) -> CollectorDependencies:
        deps = self._base(collector_cls)
        saved = self._keys.get(collector_cls.name)
        if deps.api_key is None and saved is not None:
            return replace(deps, api_key=saved)
        return deps


class CollectorAdminService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        registry: CollectorRegistry,
        config: CollectorsConfig,
        *,
        env: Callable[[], Mapping[str, str]],
        encryption_key: SecretStr | None,
        deps_factory: DependencyFactory | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._uow_factory = uow_factory
        self._registry = registry
        self._config = config
        self._env = env
        self._encryption_key = encryption_key
        self._deps_factory = deps_factory
        self._clock = clock

    # ----------------------------------------------------------------------- reads
    async def list_all(self) -> list[CollectorRead]:
        overrides, secrets = await self._load_state()
        effective = apply_overrides(self._config, overrides)
        return [self._view(cls, effective, secrets) for cls in self._registry.classes()]

    async def enabled_targets(self) -> dict[str, frozenset[TargetType]]:
        """Enabled collectors (yaml + admin overrides) and the target types each supports: what
        `InvestigationService.request_scan` needs to refuse a scan that would run nothing."""
        return {c.name: frozenset(c.supported_targets) for c in await self.list_all() if c.enabled}

    async def get(self, name: str) -> CollectorRead:
        cls = self._class(name)
        overrides, secrets = await self._load_state()
        return self._view(cls, apply_overrides(self._config, overrides), secrets)

    # ---------------------------------------------------------------------- writes
    async def update(self, name: str, change: CollectorUpdate, *, actor: str) -> CollectorRead:
        self._class(name)
        sent = change.model_fields_set
        async with self._uow_factory() as uow:
            current = await uow.collector_overrides.get(name) or CollectorOverrideRecord(
                collector=name
            )
            values = current.model_dump()
            for field in sent:
                values[field] = getattr(change, field)
            now = self._clock()
            await uow.collector_overrides.upsert(
                CollectorOverrideRecord.model_validate({**values, "updated_at": now})
            )
            await uow.audit.add(
                AuditEvent(
                    actor=actor,
                    action=COLLECTOR_UPDATED,
                    entity_type="collector",
                    details={"collector": name, "fields": [*sorted(sent)]},
                    created_at=now,
                )
            )
            await uow.commit()
        return await self.get(name)

    async def set_api_key(self, name: str, api_key: SecretStr, *, actor: str) -> CollectorRead:
        cls = self._class(name)
        if cls.api_key_env is None:
            raise ServiceValidationError(f"collector {name!r} does not use an API key")
        plaintext = api_key.get_secret_value().strip()
        if not plaintext:
            raise ServiceValidationError("the API key is empty")
        try:
            ciphertext = encrypt_secret(plaintext, self._encryption_key)
        except RuntimeError as exc:
            raise FeatureUnavailableError(
                "saving API keys needs OSINT_ENCRYPTION_KEY (see .env.example)"
            ) from exc
        now = self._clock()
        async with self._uow_factory() as uow:
            await uow.collector_secrets.upsert(
                CollectorSecretRecord(
                    collector=name,
                    ciphertext=ciphertext,
                    last4=last_chars(plaintext),
                    updated_at=now,
                )
            )
            await uow.audit.add(
                AuditEvent(
                    actor=actor,
                    action=API_KEY_SET,
                    entity_type="collector",
                    details={"collector": name},
                    created_at=now,
                )
            )
            await uow.commit()
        return await self.get(name)

    async def delete_api_key(self, name: str, *, actor: str) -> CollectorRead:
        self._class(name)
        async with self._uow_factory() as uow:
            if await uow.collector_secrets.delete(name):
                await uow.audit.add(
                    AuditEvent(
                        actor=actor,
                        action=API_KEY_DELETED,
                        entity_type="collector",
                        details={"collector": name},
                        created_at=self._clock(),
                    )
                )
            await uow.commit()
        return await self.get(name)

    # ------------------------------------------------------------ worker integration
    async def load(self) -> CollectorRuntime:
        """The settings in force for the next run (overrides merged, saved keys decrypted)."""
        if self._deps_factory is None:
            raise RuntimeError("CollectorAdminService.load() needs a deps_factory")
        overrides, secrets = await self._load_state()
        keys: dict[str, SecretStr] = {}
        for record in secrets:
            decrypted = decrypt_secret(record.ciphertext, self._encryption_key)
            if decrypted is not None:
                keys[record.collector] = decrypted
        return CollectorRuntime(
            config=apply_overrides(self._config, overrides),
            deps_factory=_KeyedDependencies(self._deps_factory, keys),
        )

    # ---------------------------------------------------------------------- helpers
    def _class(self, name: str) -> type[Collector]:
        try:
            return self._registry.get(name)
        except KeyError:
            raise ResourceNotFoundError("collector", name) from None

    async def _load_state(
        self,
    ) -> tuple[list[CollectorOverrideRecord], list[CollectorSecretRecord]]:
        async with self._uow_factory() as uow:
            return (
                await uow.collector_overrides.list_all(),
                await uow.collector_secrets.list_all(),
            )

    def _view(
        self,
        cls: type[Collector],
        effective: CollectorsConfig,
        secrets: list[CollectorSecretRecord],
    ) -> CollectorRead:
        meta = cls.metadata()
        resolved = effective.resolve(cls.name)
        key = self._key_status(cls, {s.collector: s for s in secrets})
        status: Literal["ready", "disabled", "missing_api_key"]
        if not resolved.enabled:
            status = "disabled"
        elif meta.requires_api_key and not key.configured:
            status = "missing_api_key"
        else:
            status = "ready"
        return CollectorRead(
            name=meta.name,
            description=meta.description,
            version=meta.version,
            source=meta.source.name,
            supported_targets=sorted(meta.supported_targets),
            data_types=sorted(meta.data_types),
            requires_api_key=meta.requires_api_key,
            api_key_env=meta.api_key_env,
            enabled=resolved.enabled,
            timeout_seconds=resolved.timeout_seconds,
            rate_limit=resolved.rate_limit or meta.rate_limit,
            api_key=key,
            status=status,
            is_synthetic=meta.source.is_synthetic,
        )

    def _key_status(
        self, cls: type[Collector], saved: Mapping[str, CollectorSecretRecord]
    ) -> ApiKeyStatus:
        if cls.api_key_env is None:
            return ApiKeyStatus(configured=False)
        from_env = self._env().get(cls.api_key_env, "").strip()
        if from_env:
            return ApiKeyStatus(configured=True, last4=last_chars(from_env) or None, source="env")
        record = saved.get(cls.name)
        if record is not None:
            return ApiKeyStatus(configured=True, last4=record.last4 or None, source="db")
        return ApiKeyStatus(configured=False)
