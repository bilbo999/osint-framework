"""Authentication records (Phase 8): users, sessions, personal API tokens, collector settings.

Pure data. Hashes only: no plaintext password, session token or API token is ever a field.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.domain.enums import Role
from app.domain.rate_limit import RateLimit
from app.domain.source import Slug


def _now() -> datetime:
    return datetime.now(UTC)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class User(_Record):
    id: UUID = Field(default_factory=uuid4)
    email: Annotated[str, StringConstraints(min_length=3, max_length=320)]
    password_hash: str = Field(repr=False)
    role: Role
    is_active: bool = True
    created_at: AwareDatetime = Field(default_factory=_now)
    last_login_at: AwareDatetime | None = None


class UserSession(_Record):
    """Server-side session; only the SHA-256 of the opaque cookie token is stored."""

    id: UUID = Field(default_factory=uuid4)
    user_id: UUID
    token_hash: str = Field(repr=False)
    created_at: AwareDatetime = Field(default_factory=_now)
    last_seen_at: AwareDatetime = Field(default_factory=_now)
    ip: str | None = None
    user_agent: Annotated[str, StringConstraints(max_length=256)] | None = None


class ApiToken(_Record):
    """Personal token (`osk_...`) for the CLI; only its SHA-256 is stored."""

    id: UUID = Field(default_factory=uuid4)
    user_id: UUID
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    token_hash: str = Field(repr=False)
    created_at: AwareDatetime = Field(default_factory=_now)
    expires_at: AwareDatetime | None = None
    revoked_at: AwareDatetime | None = None
    last_used_at: AwareDatetime | None = None


class CollectorOverrideRecord(_Record):
    """Runtime override merged over collectors.yaml. `None` = inherit."""

    collector: Slug
    enabled: bool | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    rate_limit: RateLimit | None = None
    updated_at: AwareDatetime = Field(default_factory=_now)


class CollectorSecretRecord(_Record):
    """An API key encrypted with Fernet. `last4` is all that is ever shown."""

    collector: Slug
    ciphertext: str = Field(repr=False)
    last4: Annotated[str, StringConstraints(max_length=4)]
    updated_at: AwareDatetime = Field(default_factory=_now)
