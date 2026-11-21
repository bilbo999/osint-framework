"""arq worker definition. Start with: uv run arq app.workers.settings.WorkerSettings

Importing this module must stay cheap and side-effect free (no DB or Redis connection):
everything stateful is created in `on_startup` and released in `on_shutdown`.
No uvloop: the default event loop is used so the worker also runs on Windows.
"""

from __future__ import annotations

from typing import Any, ClassVar

import structlog
from arq.connections import RedisSettings

from app.collectors.deps import DefaultDependencyFactory
from app.collectors.registry import create_registry
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    DefaultResilientExecutor,
    RedisRateLimiter,
)
from app.core.config import get_config
from app.core.logging import configure_logging
from app.core.settings import REPO_ROOT, get_env_settings
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from app.services.correlation import CorrelationService
from app.services.orchestrator import InvestigationOrchestrator
from app.services.persistence import FindingPersister
from app.workers.jobs import run_investigation

log = structlog.get_logger(__name__)

#: arq kills a job after `job_timeout`; the orchestrator must hit its own
#: `investigation_timeout_seconds` first so it can close the run gracefully.
JOB_TIMEOUT_GRACE_SECONDS = 60


async def startup(ctx: dict[str, Any]) -> None:
    config = get_config()
    configure_logging(config.settings.logging)
    engine = create_engine()
    session_factory = create_session_factory(engine)

    def uow_factory() -> UnitOfWork:
        return UnitOfWork(session_factory)

    deps_factory = DefaultDependencyFactory.create(config)
    # The Redis connection arq already opened for this worker backs the shared rate limiter.
    executor = DefaultResilientExecutor(RedisRateLimiter(ctx["redis"]), CircuitBreakerRegistry())
    registry = create_registry(config.collectors, REPO_ROOT)
    ctx["engine"] = engine
    ctx["deps_factory"] = deps_factory
    ctx["orchestrator"] = InvestigationOrchestrator(
        registry=registry,
        executor=executor,
        persister=FindingPersister(uow_factory, config.settings.evidence),
        uow_factory=uow_factory,
        deps_factory=deps_factory,
        config=config,
        correlation=CorrelationService(uow_factory, config.settings.entity_resolution),
    )
    log.info("worker_started", collectors=registry.names())


async def shutdown(ctx: dict[str, Any]) -> None:
    """Release the shared HTTP client (open connections) and the database pool."""
    deps_factory: DefaultDependencyFactory | None = ctx.get("deps_factory")
    if deps_factory is not None:
        await deps_factory.aclose()
    engine = ctx.get("engine")
    if engine is not None:
        await engine.dispose()
    log.info("worker_stopped")


class WorkerSettings:
    functions: ClassVar[list[Any]] = [run_investigation]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_env_settings().redis_url)
    job_timeout = int(get_config().settings.execution.investigation_timeout_seconds) + (
        JOB_TIMEOUT_GRACE_SECONDS
    )
    # A job interrupted by a worker restart is not re-run: it would duplicate findings.
    # The orchestrator marks the investigation FAILED when it is cancelled.
    max_tries = 1
