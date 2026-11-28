"""arq worker definition. Start with: uv run arq app.workers.settings.WorkerSettings

Importing this module must stay cheap and side-effect free (no DB or Redis connection):
everything stateful is created in `on_startup` and released in `on_shutdown`.
No uvloop: the default event loop is used so the worker also runs on Windows.
"""

from __future__ import annotations

from typing import Any, ClassVar

import structlog
from arq import cron
from arq.connections import RedisSettings

from app.collectors.deps import DefaultDependencyFactory, load_environment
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
from app.graph.driver import close_driver, create_driver_if_configured
from app.graph.store import Neo4jGraphStore
from app.graph.sync import GraphSyncService
from app.scoring.confidence import ConfidenceService
from app.scoring.exposure import ExposureService
from app.services.collector_admin import CollectorAdminService
from app.services.correlation import CorrelationService
from app.services.investigations import InvestigationService, stale_after_of
from app.services.orchestrator import InvestigationOrchestrator
from app.services.persistence import FindingPersister
from app.workers.jobs import expire_stale_runs, run_investigation, sync_graph

log = structlog.get_logger(__name__)


def job_timeout_seconds() -> int:
    """arq kills a job after this; the orchestrator must hit its own `investigation_timeout_seconds`
    first so it can close the run gracefully. The grace is half of `stale_run_margin_seconds`: a run
    is declared dead only after the full margin, so one arq could still be running is never
    expired."""
    execution = get_config().settings.execution
    return int(execution.investigation_timeout_seconds + execution.stale_run_margin_seconds / 2)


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
    graph_driver = create_driver_if_configured()
    ctx["graph_driver"] = graph_driver
    if graph_driver is not None:
        ctx["graph_sync"] = GraphSyncService(
            uow_factory, Neo4jGraphStore(graph_driver), config.settings.graph
        )
    ctx["deps_factory"] = deps_factory
    ctx["investigations"] = InvestigationService(
        uow_factory, stale_after=stale_after_of(config.settings.execution)
    )
    ctx["orchestrator"] = InvestigationOrchestrator(
        registry=registry,
        executor=executor,
        persister=FindingPersister(uow_factory, config.settings.evidence),
        uow_factory=uow_factory,
        deps_factory=deps_factory,
        config=config,
        correlation=CorrelationService(uow_factory, config.settings.entity_resolution),
        confidence=ConfidenceService(uow_factory, config.scoring),
        exposure=ExposureService(
            uow_factory,
            config.scoring,
            config.scoring_hash,
            discoverable=registry.discoverable_types(),
        ),
        # Admin overrides (enable/timeout/rate limit) and API keys saved from the UI, read at the
        # start of every run so a change applies without restarting the worker.
        runtime=CollectorAdminService(
            uow_factory,
            registry,
            config.collectors,
            env=load_environment,
            encryption_key=get_env_settings().encryption_key,
            deps_factory=deps_factory,
        ),
    )
    log.info("worker_started", collectors=registry.names())


async def shutdown(ctx: dict[str, Any]) -> None:
    """Release the shared HTTP client (open connections) and the database pool."""
    deps_factory: DefaultDependencyFactory | None = ctx.get("deps_factory")
    if deps_factory is not None:
        await deps_factory.aclose()
    await close_driver(ctx.get("graph_driver"))
    engine = ctx.get("engine")
    if engine is not None:
        await engine.dispose()
    log.info("worker_stopped")


def _sync_seconds() -> set[int]:
    interval = get_config().settings.graph.sync_interval_seconds
    return set(range(0, 60, interval))


class WorkerSettings:
    functions: ClassVar[list[Any]] = [run_investigation, sync_graph, expire_stale_runs]
    cron_jobs: ClassVar[list[Any]] = [
        # Periodic drain: events queued while Neo4j was down are applied when it comes back.
        cron(sync_graph, second=_sync_seconds(), run_at_startup=True, unique=True),
        # Runs whose worker died stay RUNNING forever otherwise: free them (once a minute).
        cron(expire_stale_runs, second={0}, run_at_startup=True, unique=True),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_env_settings().redis_url)
    job_timeout = job_timeout_seconds()
    # A job interrupted by a worker restart is not re-run: it would duplicate findings.
    # The orchestrator marks the investigation FAILED when it is cancelled.
    max_tries = 1
