"""Authentication: login/logout, opaque sessions with idle + absolute expiry, personal tokens.

Rules (ADR-005, phase-08):
* A failed login is indistinguishable from the outside (same error, comparable time): an unknown
  or inactive user is verified against a dummy hash, so the response time does not reveal it.
* Only SHA-256 digests of session and API tokens are stored. The plaintext exists once, in the
  response that creates it.
* Every login (success or failure) is audited; the audit never contains passwords, tokens or
  the typed email (only its digest, since a mistyped password often lands in the email field).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import JsonValue, SecretStr

from app.core.config import SecuritySection
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    generate_token,
    hash_token,
    verify_password,
)
from app.db.uow import UnitOfWork
from app.domain.auth import ApiToken, User, UserSession
from app.domain.enums import Role
from app.domain.records import AuditEvent
from app.services.errors import AuthenticationError, ResourceNotFoundError

LOGIN_SUCCEEDED = "auth.login_succeeded"
LOGIN_FAILED = "auth.login_failed"
LOGOUT = "auth.logout"
TOKEN_CREATED = "auth.token_created"  # noqa: S105 (audit action name)
TOKEN_REVOKED = "auth.token_revoked"  # noqa: S105 (audit action name)
EMAIL_DIGEST_CHARS = 16


def _utc_now() -> datetime:
    return datetime.now(UTC)


def normalize_email(email: str) -> str:
    return email.strip().lower()


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Who is calling and how. `session_token` is kept to derive the CSRF token."""

    user: User
    via: Literal["session", "token"]
    credential_id: UUID
    session_token: str | None = None

    @property
    def actor(self) -> str:
        """Identifier written to the audit trail (an id, never an email or a secret)."""
        return f"user:{self.user.id}"


@dataclass(frozen=True, slots=True)
class LoginResult:
    user: User
    session_token: str


@dataclass(frozen=True, slots=True)
class CreatedToken:
    token: ApiToken
    plaintext: str


class AuthService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        security: SecuritySection,
        clock: Callable[[], datetime] = _utc_now,
        email_digest_key: SecretStr | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._security = security
        self._clock = clock
        self._digest_key = email_digest_key

    # ------------------------------------------------------------------------- login
    async def login(
        self, email: str, password: str, *, ip: str | None = None, user_agent: str | None = None
    ) -> LoginResult:
        normalized = normalize_email(email)
        async with self._uow_factory() as uow:
            user = await uow.users.get_by_email(normalized)
            # Always run exactly one argon2 verification: against the real hash only when the
            # user exists and is active, against a dummy otherwise (constant-ish time).
            usable = user is not None and user.is_active
            stored = user.password_hash if user is not None and usable else DUMMY_PASSWORD_HASH
            valid = await asyncio.to_thread(verify_password, password, stored)
            if user is None or not (usable and valid):
                await self._audit(
                    uow,
                    LOGIN_FAILED,
                    actor="anonymous",
                    details=self._failed_login_details(normalized),
                    ip=ip,
                )
                await uow.commit()  # the failure is recorded even though we raise
                raise AuthenticationError("invalid credentials")
            now = self._clock()
            token = generate_token()
            await uow.sessions.add(
                UserSession(
                    user_id=user.id,
                    token_hash=hash_token(token),
                    created_at=now,
                    last_seen_at=now,
                    ip=ip,
                    user_agent=(user_agent or "")[:256] or None,
                )
            )
            await uow.users.set_last_login(user.id, now)
            await self._audit(uow, LOGIN_SUCCEEDED, actor=f"user:{user.id}", ip=ip)
            await uow.commit()
        return LoginResult(user=user, session_token=token)

    def _failed_login_details(self, typed_email: str) -> dict[str, str]:
        """A keyed digest of what was typed (a mistyped password often lands in the email field,
        so a plain hash could be brute-forced offline). Without a key nothing is recorded."""
        key = self._digest_key.get_secret_value() if self._digest_key else ""
        if not key:
            return {}
        digest = hmac.new(key.encode(), typed_email.encode(), hashlib.sha256).hexdigest()
        return {"email_hmac": digest[:EMAIL_DIGEST_CHARS]}

    async def logout(self, context: AuthContext) -> None:
        if context.via != "session":
            return
        async with self._uow_factory() as uow:
            await uow.sessions.delete(context.credential_id)
            await self._audit(uow, LOGOUT, actor=context.actor)
            await uow.commit()

    # ------------------------------------------------------------- authentication
    async def authenticate_session(self, token: str) -> AuthContext:
        """Resolve a session cookie. Expired sessions are deleted and refused."""
        async with self._uow_factory() as uow:
            session = await uow.sessions.get_by_token_hash(hash_token(token))
            if session is None:
                raise AuthenticationError("invalid session")
            now = self._clock()
            idle = timedelta(minutes=self._security.session_idle_timeout_minutes)
            absolute = timedelta(hours=self._security.session_absolute_timeout_hours)
            if now - session.last_seen_at > idle or now - session.created_at > absolute:
                await uow.sessions.delete(session.id)
                await uow.commit()
                raise AuthenticationError("session expired")
            user = await uow.users.get(session.user_id)
            if user is None or not user.is_active:
                await uow.sessions.delete(session.id)
                await uow.commit()
                raise AuthenticationError("invalid session")
            await uow.sessions.touch(session.id, now)
            await uow.commit()
        return AuthContext(user=user, via="session", credential_id=session.id, session_token=token)

    async def authenticate_token(self, token: str) -> AuthContext:
        """Resolve a personal `osk_` token (revoked, expired or unknown ones are refused)."""
        async with self._uow_factory() as uow:
            record = await uow.api_tokens.get_by_token_hash(hash_token(token))
            now = self._clock()
            if (
                record is None
                or record.revoked_at is not None
                or (record.expires_at is not None and record.expires_at <= now)
            ):
                raise AuthenticationError("invalid token")
            user = await uow.users.get(record.user_id)
            if user is None or not user.is_active:
                raise AuthenticationError("invalid token")
            await uow.api_tokens.touch(record.id, now)
            await uow.commit()
        return AuthContext(user=user, via="token", credential_id=record.id)

    # -------------------------------------------------------------------- tokens
    async def create_token(
        self, context: AuthContext, name: str, *, expires_in_days: int | None = None
    ) -> CreatedToken:
        now = self._clock()
        plaintext = generate_token(self._security.api_token_prefix)
        record = ApiToken(
            user_id=context.user.id,
            name=name,
            token_hash=hash_token(plaintext),
            created_at=now,
            expires_at=now + timedelta(days=expires_in_days) if expires_in_days else None,
        )
        async with self._uow_factory() as uow:
            await uow.api_tokens.add(record)
            await self._audit(
                uow,
                TOKEN_CREATED,
                actor=context.actor,
                entity_type="api_token",
                entity_id=record.id,
            )
            await uow.commit()
        return CreatedToken(token=record, plaintext=plaintext)

    async def list_tokens(self, context: AuthContext) -> list[ApiToken]:
        async with self._uow_factory() as uow:
            return await uow.api_tokens.list_for_user(context.user.id)

    async def revoke_token(self, context: AuthContext, token_id: UUID) -> None:
        """Owners revoke their own tokens; admins any. Others get 'not found'."""
        async with self._uow_factory() as uow:
            record = await uow.api_tokens.get(token_id)
            if record is None or (
                record.user_id != context.user.id and context.user.role is not Role.ADMIN
            ):
                raise ResourceNotFoundError("token", token_id)
            await uow.api_tokens.revoke(token_id, self._clock())
            await self._audit(
                uow, TOKEN_REVOKED, actor=context.actor, entity_type="api_token", entity_id=token_id
            )
            await uow.commit()

    # ------------------------------------------------------------------- helpers
    async def _audit(
        self,
        uow: UnitOfWork,
        action: str,
        *,
        actor: str,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        details: dict[str, str] | None = None,
        ip: str | None = None,
    ) -> None:
        payload: dict[str, JsonValue] = dict(details or {})
        if ip:
            payload["ip"] = ip
        await uow.audit.add(
            AuditEvent(
                actor=actor,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                details=payload,
                created_at=self._clock(),
            )
        )
