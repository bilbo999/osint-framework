"""API rate limiting: per credential/IP, a stricter limit for login, Retry-After on 429."""

from __future__ import annotations

from app.api.rate_limit import InMemoryApiRateLimiter, RedisApiRateLimiter
from app.core.config import AppConfig
from tests.fixtures.fakes import FakeClock
from tests.unit.api.conftest import PASSWORD, Api

ME = "/api/v1/auth/me"


def with_limits(
    api: Api,
    *,
    per_minute: int | None = None,
    login: int | None = None,
    per_ip: int | None = None,
) -> FakeClock:
    """Tighten the limits of the running app (middleware reads them at construction, so rebuild)."""
    from app.main import create_app

    security = api.config.settings.security.model_copy(
        update={
            **({"api_rate_limit_per_minute": per_minute} if per_minute else {}),
            **({"login_rate_limit_per_minute": login} if login else {}),
            **({"api_ip_rate_limit_per_minute": per_ip} if per_ip else {}),
        }
    )
    config: AppConfig = api.config.model_copy(
        update={"settings": api.config.settings.model_copy(update={"security": security})}
    )
    rebuilt = create_app(config)
    for name in (
        "session_factory",
        "clock",
        "registry",
        "job_queue",
        "graph_store",
        "env_provider",
    ):
        setattr(rebuilt.state, name, getattr(api.app.state, name))
    clock = FakeClock()
    rebuilt.state.rate_limiter = InMemoryApiRateLimiter(1000, clock)
    api.app = rebuilt
    return clock


async def test_exceeding_the_api_limit_returns_429_with_retry_after(api: Api) -> None:
    with_limits(api, per_minute=3)
    client = api.client()

    statuses = [(await client.get(ME)).status_code for _ in range(3)]
    blocked = await client.get(ME)

    assert statuses == [401, 401, 401]  # counted even when unauthenticated
    assert blocked.status_code == 429
    assert blocked.headers["content-type"].startswith("application/problem+json")
    assert blocked.json()["status"] == 429
    assert 1 <= int(blocked.headers["retry-after"]) <= 60


async def test_the_window_resets(api: Api) -> None:
    clock = with_limits(api, per_minute=2)
    client = api.client()
    for _ in range(2):
        await client.get(ME)
    assert (await client.get(ME)).status_code == 429

    clock.now += 61

    assert (await client.get(ME)).status_code == 401


async def test_limits_are_per_credential(api: Api) -> None:
    with_limits(api, per_minute=3)
    alice = await api.as_role()  # login does not consume the API budget of other principals
    bob = await api.as_role()
    for _ in range(3):
        assert (await alice.get(ME)).status_code == 200
    assert (await alice.get(ME)).status_code == 429
    assert (await bob.get(ME)).status_code == 200


async def test_rotating_random_cookies_does_not_buy_a_fresh_budget(api: Api) -> None:
    """B9: each invented cookie used to get its own counter, so nothing ever limited the client."""
    with_limits(api, per_minute=3, per_ip=5)
    client = api.client()
    name = api.config.settings.security.session_cookie_name

    statuses = []
    for i in range(7):
        client.cookies.clear()
        client.cookies.set(name, f"forged-{i}")
        statuses.append((await client.get(ME)).status_code)

    assert statuses == [401] * 5 + [429] * 2  # bounded by the address, not by the cookie
    limiter = api.app.state.rate_limiter
    forged = [k for k in limiter._windows if k.startswith("api:c:")]
    assert len(forged) == 5  # and the table only grew by what the address was allowed


async def test_a_real_user_keeps_their_own_budget_under_the_address_budget(api: Api) -> None:
    with_limits(api, per_minute=3, per_ip=50)
    alice = await api.as_role()
    for _ in range(3):
        assert (await alice.get(ME)).status_code == 200
    assert (await alice.get(ME)).status_code == 429  # her own limit still applies


async def test_requests_without_credentials_are_counted_once_per_address(api: Api) -> None:
    with_limits(api, per_minute=2, per_ip=50)
    client = api.client()
    assert [(await client.get(ME)).status_code for _ in range(3)] == [401, 401, 429]


async def test_login_has_its_own_stricter_limit(api: Api) -> None:
    with_limits(api, per_minute=100, login=2)
    user = await api.create_user()
    client = api.client()
    body = {"email": user.email, "password": "wrong password!!"}

    assert (await client.post("/api/v1/auth/login", json=body)).status_code == 401
    assert (await client.post("/api/v1/auth/login", json=body)).status_code == 401
    blocked = await client.post("/api/v1/auth/login", json={**body, "password": PASSWORD})

    assert blocked.status_code == 429
    assert "retry-after" in blocked.headers
    # Other endpoints are unaffected by the login counter.
    assert (await client.get(ME)).status_code == 401


async def test_health_probes_are_never_limited(api: Api) -> None:
    with_limits(api, per_minute=1)
    client = api.client()
    for _ in range(5):
        assert (await client.get("/api/v1/health")).status_code == 200


async def test_memory_limiter_reports_remaining_budget() -> None:
    clock = FakeClock()
    limiter = InMemoryApiRateLimiter(1000, clock)
    first = await limiter.hit("k", 2, 60)
    second = await limiter.hit("k", 2, 60)
    third = await limiter.hit("k", 2, 60)
    assert (first.allowed, first.remaining) == (True, 1)
    assert (second.allowed, second.remaining) == (True, 0)
    assert (third.allowed, third.retry_after_seconds) == (False, 60)


async def test_redis_limiter_counts_and_fails_open() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.counts: dict[str, int] = {}
            self.expiry: dict[str, int] = {}

        async def incr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

        async def expire(self, key: str, seconds: int) -> None:
            self.expiry[key] = seconds

        async def ttl(self, key: str) -> int:
            return self.expiry.get(key, -1)

    redis = FakeRedis()
    limiter = RedisApiRateLimiter(redis)  # type: ignore[arg-type]
    assert (await limiter.hit("a", 1, 60)).allowed
    blocked = await limiter.hit("a", 1, 60)
    assert not blocked.allowed
    assert blocked.retry_after_seconds == 60

    class BrokenRedis:
        async def incr(self, key: str) -> int:
            raise ConnectionError("redis down")

    assert (await RedisApiRateLimiter(BrokenRedis()).hit("a", 1, 60)).allowed  # type: ignore[arg-type]
