"""Auth DTOs. Passwords are SecretStr; tokens appear only in the response that creates them."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, StringConstraints

from app.domain.auth import ApiToken, User
from app.domain.enums import Role

MAX_PASSWORD_CHARS = 1024  # bounds the work an argon2 verification can be asked to do


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)]
    password: Annotated[SecretStr, Field(min_length=1, max_length=MAX_PASSWORD_CHARS)]


class UserRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    email: str
    role: Role
    is_active: bool
    created_at: AwareDatetime
    last_login_at: AwareDatetime | None

    @classmethod
    def from_domain(cls, user: User) -> UserRead:
        return cls(
            id=user.id,
            email=user.email,
            role=user.role,
            is_active=user.is_active,
            created_at=user.created_at,
            last_login_at=user.last_login_at,
        )


class LoginResponse(BaseModel):
    user: UserRead
    csrf_token: str = Field(description="Send it in the CSRF header on every unsafe request.")


class TokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    expires_in_days: Annotated[int, Field(ge=1, le=3650)] | None = None


class TokenRead(BaseModel):
    id: UUID
    name: str
    created_at: AwareDatetime
    expires_at: AwareDatetime | None
    revoked_at: AwareDatetime | None
    last_used_at: AwareDatetime | None

    @classmethod
    def from_domain(cls, token: ApiToken) -> TokenRead:
        return cls(
            id=token.id,
            name=token.name,
            created_at=token.created_at,
            expires_at=token.expires_at,
            revoked_at=token.revoked_at,
            last_used_at=token.last_used_at,
        )


class TokenCreated(TokenRead):
    token: str = Field(description="Shown ONCE: only its hash is stored.")
