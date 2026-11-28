"""FastAPI dependencies: authentication, roles, pagination, units of work and services.

Everything stateful hangs from `app.state` (set by `create_app` / the lifespan, or replaced by
tests): `session_factory`, `clock`, `registry`, `job_queue`, `graph_store`, `rate_limiter`,
`report_renderer`, `env_provider`. Services are built once per session factory and reused.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import structlog
from fastapi import Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.collectors.deps import load_environment
from app.collectors.registry import CollectorRegistry, create_registry
from app.core.config import AppConfig
from app.core.settings import REPO_ROOT, get_env_settings
from app.db.uow import UnitOfWork
from app.domain.auth import User
from app.domain.enums import InvestigationStatus, Role
from app.domain.errors import (
    AuthenticationError,
    FeatureUnavailableError,
    InvestigationClosedError,
    InvestigationNotFoundError,
    PermissionDeniedError,
    ServiceValidationError,
)
from app.domain.records import Investigation
from app.graph.queries import GraphQueryService
from app.graph.store import GraphStore, Neo4jGraphStore
from app.reports.base import ReportRenderer
from app.scoring.confidence import ConfidenceService
from app.scoring.exposure import ExposureService
from app.services.access import ensure_read, ensure_write
from app.services.analysis import AnalysisPipeline
from app.services.auth import AuthContext, AuthService
from app.services.collector_admin import CollectorAdminService
from app.services.correlation import CorrelationService
from app.services.exports import ExportService
from app.services.investigations import InvestigationService, stale_after_of
from app.services.progress import ProgressService
from app.services.queue import ArqJobQueue, JobQueue
from app.services.users import UserService

log = structlog.get_logger(__name__)

BEARER_PREFIX = "bearer "


def _utc_now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- app state
def get_config(request: Request) -> AppConfig:
    config: AppConfig = request.app.state.config
    return config


ConfigDep = Annotated[AppConfig, Depends(get_config)]


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )
    if factory is None:
        raise FeatureUnavailableError("the database is not configured")
    return factory


@dataclass(frozen=True, slots=True)
class Services:
    """The service layer, wired to one session factory."""

    uow_factory: Callable[[], UnitOfWork]
    auth: AuthService
    users: UserService
    investigations: InvestigationService
    exports: ExportService
    progress: ProgressService
    collectors: CollectorAdminService


def get_registry(request: Request) -> CollectorRegistry:
    registry: CollectorRegistry | None = getattr(request.app.state, "registry", None)
    if registry is None:
        registry = create_registry(get_config(request).collectors, REPO_ROOT)
        request.app.state.registry = registry
    return registry


RegistryDep = Annotated[CollectorRegistry, Depends(get_registry)]


def get_services(request: Request) -> Services:
    state = request.app.state
    factory = get_session_factory(request)
    cached: tuple[object, Services] | None = getattr(state, "services_cache", None)
    if cached is not None and cached[0] is factory:
        return cached[1]
    config = get_config(request)

    def uow_factory() -> UnitOfWork:
        return UnitOfWork(factory)

    def clock() -> datetime:
        current: Callable[[], datetime] = getattr(state, "clock", _utc_now)  # tests swap it
        return current()

    registry = get_registry(request)
    env_provider: Callable[[], Mapping[str, str]] = getattr(state, "env_provider", load_environment)
    services = Services(
        uow_factory=uow_factory,
        auth=AuthService(
            uow_factory,
            config.settings.security,
            clock,
            email_digest_key=getattr(get_env_settings(), "secret_key", None),
        ),
        users=UserService(uow_factory, config.settings.security, clock),
        investigations=InvestigationService(
            uow_factory,
            clock,
            stale_after=stale_after_of(config.settings.execution),
            analysis=AnalysisPipeline(
                CorrelationService(uow_factory, config.settings.entity_resolution, clock),
                ConfidenceService(uow_factory, config.scoring, clock),
                ExposureService(
                    uow_factory,
                    config.scoring,
                    config.scoring_hash,
                    clock,
                    discoverable=registry.discoverable_types(),
                ),
                clock,
            ),
        ),
        exports=ExportService(uow_factory, config.settings.reports, clock),
        progress=ProgressService(uow_factory, registry, config.collectors),
        collectors=CollectorAdminService(
            uow_factory,
            registry,
            config.collectors,
            env=env_provider,
            encryption_key=get_env_settings().encryption_key,
            clock=clock,
        ),
    )
    state.services_cache = (factory, services)
    return services


ServicesDep = Annotated[Services, Depends(get_services)]


async def get_uow(services: ServicesDep) -> AsyncIterator[UnitOfWork]:
    """A unit of work for read endpoints (writes go through services)."""
    async with services.uow_factory() as uow:
        yield uow


UowDep = Annotated[UnitOfWork, Depends(get_uow)]


async def get_job_queue(request: Request) -> JobQueue:
    queue: JobQueue | None = getattr(request.app.state, "job_queue", None)
    if queue is None:
        try:
            queue = await ArqJobQueue.connect(get_env_settings().redis_url)
        except Exception as exc:
            log.error("job_queue_unavailable", error=type(exc).__name__)
            raise FeatureUnavailableError("the job queue is unavailable") from exc
        request.app.state.job_queue = queue
    return queue


JobQueueDep = Annotated[JobQueue, Depends(get_job_queue)]


def get_graph_queries(request: Request, config: ConfigDep) -> GraphQueryService:
    store: GraphStore | None = getattr(request.app.state, "graph_store", None)
    if store is None:
        driver = getattr(request.app.state, "graph_driver", None)
        if driver is None:
            raise FeatureUnavailableError("the graph database is not configured")
        store = Neo4jGraphStore(driver)
        request.app.state.graph_store = store
    return GraphQueryService(store, config.settings.graph)


GraphDep = Annotated[GraphQueryService, Depends(get_graph_queries)]


def get_report_renderer(request: Request) -> ReportRenderer | None:
    renderer: ReportRenderer | None = getattr(request.app.state, "report_renderer", None)
    return renderer


# -------------------------------------------------------------------- authentication
async def get_auth_context(
    request: Request, services: ServicesDep, config: ConfigDep
) -> AuthContext:
    """Bearer token wins over the cookie: a client that sends one never relies on the other."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith(BEARER_PREFIX):
        return await services.auth.authenticate_token(header[len(BEARER_PREFIX) :].strip())
    cookie = request.cookies.get(config.settings.security.session_cookie_name)
    if cookie:
        return await services.auth.authenticate_session(cookie)
    raise AuthenticationError("not authenticated")


AuthDep = Annotated[AuthContext, Depends(get_auth_context)]


async def get_current_user(context: AuthDep) -> User:
    return context.user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_role(*roles: Role) -> Callable[..., Awaitable[User]]:
    """Dependency that yields the user only when their role is one of `roles`."""
    allowed = frozenset(roles)

    async def checker(user: CurrentUser) -> User:
        if user.role not in allowed:
            raise PermissionDeniedError("your role does not allow this operation")
        return user

    return checker


#: Roles that may create and change data (viewers are read-only).
WRITERS = (Role.ADMIN, Role.ANALYST)
Writer = Annotated[User, Depends(require_role(*WRITERS))]
Admin = Annotated[User, Depends(require_role(Role.ADMIN))]


def actor_of(user: User) -> str:
    return f"user:{user.id}"


# ----------------------------------------------------------------------- resources
@dataclass(frozen=True, slots=True)
class Resources:
    """Loads investigations enforcing access (404 for what the caller may not see)."""

    uow: UnitOfWork
    user: User

    async def investigation(
        self, investigation_id: UUID, *, write: bool = False, open_: bool = False
    ) -> Investigation:
        investigation = await self.uow.investigations.get(investigation_id)
        if investigation is None:
            raise InvestigationNotFoundError(investigation_id)
        if write:
            ensure_write(self.user, investigation)
        else:
            ensure_read(self.user, investigation)
        if open_ and investigation.status is InvestigationStatus.CLOSED:
            raise InvestigationClosedError(investigation_id)
        return investigation


def get_resources(uow: UowDep, user: CurrentUser) -> Resources:
    return Resources(uow, user)


ResourcesDep = Annotated[Resources, Depends(get_resources)]


# ----------------------------------------------------------------------- pagination
@dataclass(frozen=True, slots=True)
class PageParams:
    limit: int
    offset: int


def get_page_params(
    config: ConfigDep,
    limit: Annotated[int | None, Query(description="Items per page (max from settings).")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PageParams:
    app = config.settings.app
    value = app.default_page_size if limit is None else limit
    if not 1 <= value <= app.max_page_size:
        raise ServiceValidationError(f"limit must be between 1 and {app.max_page_size}")
    return PageParams(limit=value, offset=offset)


PageDep = Annotated[PageParams, Depends(get_page_params)]
