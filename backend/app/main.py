"""FastAPI application factory. Run with: uvicorn app.main:app --reload"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import structlog
from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis

from app import __version__
from app.api.errors import install_error_handlers
from app.api.middleware import install_middleware
from app.api.rate_limit import InMemoryApiRateLimiter, RedisApiRateLimiter
from app.api.v1.router import api_router
from app.core.config import AppConfig, get_config
from app.core.settings import get_env_settings
from app.db.session import create_engine, create_session_factory
from app.graph.driver import close_driver, create_driver_if_configured

log = structlog.get_logger(__name__)

API_DESCRIPTION = """OSINT exposure analysis over public sources.

**Roles.** `admin`: everything, including users and collector settings. `analyst`: creates and runs
investigations and sees ONLY their own (other people's are `404`, not `403`). `viewer`: read-only
access to EVERY investigation, deliberately: it is the role for auditors and reviewers, and it
includes the personal data those investigations hold (findings, entities, and raw evidence through
`GET /evidence/{id}`). Grant it as you would grant access to all the cases (ADR-027).

**Provenance.** Every datum carries `provenance_kind`; `INFERRED` and `CORRELATED` are inferences,
never observations.
"""


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Create the DB engine on startup and dispose it on shutdown.

    Without DATABASE_URL or NEO4J_PASSWORD the app still starts (liveness works) but readiness
    reports 503. The Neo4j driver is created lazily by the neo4j package: no connection is made
    here, so an unreachable Neo4j never prevents startup. The Redis client (API rate limiting)
    connects on first use and fails open.
    """
    env = get_env_settings()
    application.state.graph_driver = create_driver_if_configured(env)
    secret = env.database_url
    application.state.engine = None
    application.state.session_factory = None
    redis: Redis | None = None
    redis_url = getattr(env, "redis_url", None)
    if redis_url and not isinstance(application.state.rate_limiter, RedisApiRateLimiter):
        redis = Redis.from_url(redis_url)
        application.state.rate_limiter = RedisApiRateLimiter(redis)
    if secret is None:
        log.warning("database_url_not_set", detail="/health/ready will return 503")
    else:
        engine = create_engine(secret.get_secret_value())
        application.state.engine = engine
        application.state.session_factory = create_session_factory(engine)
    try:
        yield
    finally:
        await close_driver(application.state.graph_driver)
        application.state.graph_driver = None
        queue = getattr(application.state, "job_queue", None)
        if queue is not None and hasattr(queue, "aclose"):
            await queue.aclose()
        application.state.job_queue = None
        if redis is not None:
            await redis.aclose()
            application.state.rate_limiter = InMemoryApiRateLimiter(
                application.state.config.settings.security.api_rate_limit_max_tracked_keys
            )
        engine = application.state.engine
        if engine is not None:
            await engine.dispose()
        application.state.engine = None
        application.state.session_factory = None
        application.state.services_cache = None


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or get_config()
    prefix = cfg.settings.app.api_prefix
    application = FastAPI(
        title=cfg.settings.app.name,
        version=__version__,
        description=API_DESCRIPTION,
        openapi_url=f"{prefix}/openapi.json",
        docs_url=f"{prefix}/docs",
        redoc_url=f"{prefix}/redoc",
        lifespan=lifespan,
    )
    application.state.config = cfg
    application.state.clock = lambda: datetime.now(UTC)
    application.state.rate_limiter = InMemoryApiRateLimiter(
        cfg.settings.security.api_rate_limit_max_tracked_keys
    )
    application.state.services_cache = None
    application.state.job_queue = None
    application.state.graph_store = None
    application.state.registry = None
    application.state.report_renderer = None
    install_error_handlers(application)
    install_middleware(application, cfg.settings.security, prefix)
    if cfg.settings.app.cors_origins:  # added last = outermost: preflights skip everything else
        application.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.settings.app.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Content-Type", cfg.settings.security.csrf_header_name, "Authorization"],
        )
    application.include_router(api_router, prefix=prefix)

    @application.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Prometheus exposition. Labels are bounded sets (collector names, statuses): no target
        values or user data. Keep it reachable only from the monitoring network."""
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return application


app = create_app()
