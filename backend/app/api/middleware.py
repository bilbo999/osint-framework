"""HTTP middleware: request id + security headers, rate limiting and CSRF.

Order (outermost first): request context -> rate limit -> CSRF -> routes. CORS, when enabled,
wraps all of them (see `app.main.create_app`).
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

import structlog
from fastapi import FastAPI, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.api.errors import problem_response
from app.api.rate_limit import ApiRateLimiter, InMemoryApiRateLimiter
from app.core.config import SecuritySection
from app.core.security import csrf_matches

log = structlog.get_logger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
BEARER_PREFIX = "bearer "
RATE_LIMIT_WINDOW_SECONDS = 60
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
#: Pages that load third-party assets (Swagger UI / ReDoc) cannot carry the strict CSP.
_DOC_SUFFIXES = ("/docs", "/redoc")

CallNext = Callable[[Request], Awaitable[Response]]


def csrf_cookie_name(security: SecuritySection) -> str:
    return f"{security.session_cookie_name}_csrf"


def _client_ip(request: Request) -> str:
    # X-Forwarded-For is deliberately ignored: without a trusted proxy list it is spoofable.
    return request.client.host if request.client else "unknown"


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return (
        header[len(BEARER_PREFIX) :].strip() if header.lower().startswith(BEARER_PREFIX) else None
    )


def is_login_path(request: Request, api_prefix: str) -> bool:
    return request.url.path == f"{api_prefix}/auth/login"


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Request id (propagated or generated), structured access log and security headers."""

    def __init__(self, app: ASGIApp, api_prefix: str) -> None:
        super().__init__(app)
        self._api_prefix = api_prefix

    async def dispatch(self, request: Request, call_next: CallNext) -> Response:
        supplied = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = supplied if _REQUEST_ID_PATTERN.match(supplied) else uuid4().hex
        request.state.request_id = request_id
        started = time.perf_counter()
        with structlog.contextvars.bound_contextvars(request_id=request_id):
            response = await call_next(request)
            # Path only: query strings can carry values that must not reach the logs.
            log.info(
                "http_request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )
        response.headers[REQUEST_ID_HEADER] = request_id
        self._security_headers(request, response)
        return response

    def _security_headers(self, request: Request, response: Response) -> None:
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        if request.url.path.startswith(self._api_prefix):
            headers.setdefault("Cache-Control", "no-store")
            if not request.url.path.endswith(_DOC_SUFFIXES):
                headers.setdefault(
                    "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
                )


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Per-minute limits: one for the API (per credential or IP), a stricter one for login (per IP).

    Probes (`/health*`) and `/metrics` are exempt. A refused request gets 429 + Retry-After.
    """

    def __init__(self, app: ASGIApp, security: SecuritySection, api_prefix: str) -> None:
        super().__init__(app)
        self._security = security
        self._api_prefix = api_prefix
        self._exempt = (f"{api_prefix}/health", "/metrics")

    async def dispatch(self, request: Request, call_next: CallNext) -> Response:
        path = request.url.path
        if request.method == "OPTIONS" or path.startswith(self._exempt):
            return await call_next(request)
        limiter: ApiRateLimiter = _limiter(request)
        if is_login_path(request, self._api_prefix):
            key, limit = f"login:{_client_ip(request)}", self._security.login_rate_limit_per_minute
        else:
            if self._credential(request):
                # Whoever presents a credential is counted by it, but the credential is not yet
                # known to be valid: an unauthenticated client that sends a different random
                # cookie every time would get a fresh budget (and a fresh table entry) each time.
                # Its address has a budget of its own across all of them.
                by_ip = await limiter.hit(
                    f"api-ip:{_client_ip(request)}",
                    self._security.api_ip_rate_limit_per_minute,
                    RATE_LIMIT_WINDOW_SECONDS,
                )
                if not by_ip.allowed:
                    return self._refused(request, by_ip.retry_after_seconds)
            key, limit = f"api:{self._principal(request)}", self._security.api_rate_limit_per_minute
        decision = await limiter.hit(key, limit, RATE_LIMIT_WINDOW_SECONDS)
        if not decision.allowed:
            return self._refused(request, decision.retry_after_seconds)
        return await call_next(request)

    @staticmethod
    def _refused(request: Request, retry_after_seconds: int) -> Response:
        return problem_response(
            request,
            429,
            detail="Rate limit exceeded; retry later.",
            slug="rate-limited",
            headers={"Retry-After": str(retry_after_seconds)},
        )

    def _credential(self, request: Request) -> str | None:
        return _bearer(request) or request.cookies.get(self._security.session_cookie_name)

    def _principal(self, request: Request) -> str:
        """Who is counted: the bearer token, else the session cookie, else the client IP.
        Only a digest is kept, so credentials never reach Redis keys."""
        credential = self._credential(request)
        if credential:
            return "c:" + hashlib.sha256(credential.encode()).hexdigest()[:32]
        return "ip:" + _client_ip(request)


def _limiter(request: Request) -> ApiRateLimiter:
    limiter: ApiRateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        limiter = InMemoryApiRateLimiter(
            request.app.state.config.settings.security.api_rate_limit_max_tracked_keys
        )
        request.app.state.rate_limiter = limiter
    return limiter


class CsrfMiddleware(BaseHTTPMiddleware):
    """Cookie sessions need the CSRF header on unsafe methods (ADR-005).

    Requests authenticated with `Authorization: Bearer` are not subject to CSRF (a browser never
    attaches that header by itself), and neither are requests without a session cookie (they will
    fail authentication anyway). Login is exempt: there is no session to protect yet.
    """

    def __init__(self, app: ASGIApp, security: SecuritySection, api_prefix: str) -> None:
        super().__init__(app)
        self._security = security
        self._api_prefix = api_prefix

    async def dispatch(self, request: Request, call_next: CallNext) -> Response:
        if request.method in UNSAFE_METHODS and not is_login_path(request, self._api_prefix):
            session_token = request.cookies.get(self._security.session_cookie_name)
            if session_token and _bearer(request) is None:
                presented = request.headers.get(self._security.csrf_header_name, "")
                if not csrf_matches(session_token, presented):
                    return problem_response(
                        request,
                        403,
                        detail=f"Missing or invalid {self._security.csrf_header_name} header.",
                        slug="csrf",
                    )
        return await call_next(request)


def install_middleware(app: FastAPI, security: SecuritySection, api_prefix: str) -> None:
    """Add in reverse order of execution (Starlette wraps each new one around the previous)."""
    app.add_middleware(CsrfMiddleware, security=security, api_prefix=api_prefix)
    app.add_middleware(RateLimitMiddleware, security=security, api_prefix=api_prefix)
    app.add_middleware(RequestContextMiddleware, api_prefix=api_prefix)
