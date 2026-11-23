"""Users, sessions and personal API tokens."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from app.domain.auth import ApiToken, User, UserSession
from app.models import ApiTokenRow, UserRow, UserSessionRow
from app.repositories.base import BaseRepository


def _user(row: UserRow) -> User:
    return User.model_validate(row, from_attributes=True)


def _session(row: UserSessionRow) -> UserSession:
    return UserSession.model_validate(row, from_attributes=True)


def _token(row: ApiTokenRow) -> ApiToken:
    return ApiToken.model_validate(row, from_attributes=True)


class UserRepository(BaseRepository):
    async def add(self, user: User) -> None:
        self._session.add(UserRow(**user.model_dump()))
        await self._session.flush()

    async def get(self, user_id: UUID) -> User | None:
        row = await self._session.get(UserRow, user_id)
        return _user(row) if row else None

    async def get_by_email(self, email: str) -> User | None:
        row = await self._session.scalar(sa.select(UserRow).where(UserRow.email == email))
        return _user(row) if row else None

    async def list_all(self) -> list[User]:
        result = await self._session.scalars(
            sa.select(UserRow).order_by(UserRow.created_at, UserRow.id)
        )
        return [_user(r) for r in result]

    async def count_active_admins(self) -> int:
        result = await self._session.scalar(
            sa.select(sa.func.count())
            .select_from(UserRow)
            .where(UserRow.role == "admin", UserRow.is_active.is_(True))
        )
        return int(result or 0)

    async def set_last_login(self, user_id: UUID, when: datetime) -> None:
        await self._session.execute(
            sa.update(UserRow).where(UserRow.id == user_id).values(last_login_at=when)
        )

    async def set_active(self, user_id: UUID, active: bool) -> None:
        await self._session.execute(
            sa.update(UserRow).where(UserRow.id == user_id).values(is_active=active)
        )

    async def update_password(self, user_id: UUID, password_hash: str) -> None:
        await self._session.execute(
            sa.update(UserRow).where(UserRow.id == user_id).values(password_hash=password_hash)
        )


class SessionRepository(BaseRepository):
    async def add(self, session: UserSession) -> None:
        self._session.add(UserSessionRow(**session.model_dump()))
        await self._session.flush()

    async def get_by_token_hash(self, token_hash: str) -> UserSession | None:
        row = await self._session.scalar(
            sa.select(UserSessionRow).where(UserSessionRow.token_hash == token_hash)
        )
        return _session(row) if row else None

    async def touch(self, session_id: UUID, when: datetime) -> None:
        await self._session.execute(
            sa.update(UserSessionRow)
            .where(UserSessionRow.id == session_id)
            .values(last_seen_at=when)
        )

    async def delete(self, session_id: UUID) -> None:
        await self._session.execute(
            sa.delete(UserSessionRow).where(UserSessionRow.id == session_id)
        )

    async def delete_for_user(self, user_id: UUID) -> None:
        await self._session.execute(
            sa.delete(UserSessionRow).where(UserSessionRow.user_id == user_id)
        )


class ApiTokenRepository(BaseRepository):
    async def add(self, token: ApiToken) -> None:
        self._session.add(ApiTokenRow(**token.model_dump()))
        await self._session.flush()

    async def get(self, token_id: UUID) -> ApiToken | None:
        row = await self._session.get(ApiTokenRow, token_id)
        return _token(row) if row else None

    async def get_by_token_hash(self, token_hash: str) -> ApiToken | None:
        row = await self._session.scalar(
            sa.select(ApiTokenRow).where(ApiTokenRow.token_hash == token_hash)
        )
        return _token(row) if row else None

    async def list_for_user(self, user_id: UUID) -> list[ApiToken]:
        result = await self._session.scalars(
            sa.select(ApiTokenRow)
            .where(ApiTokenRow.user_id == user_id)
            .order_by(ApiTokenRow.created_at, ApiTokenRow.id)
        )
        return [_token(r) for r in result]

    async def revoke(self, token_id: UUID, when: datetime) -> None:
        await self._session.execute(
            sa.update(ApiTokenRow)
            .where(ApiTokenRow.id == token_id, ApiTokenRow.revoked_at.is_(None))
            .values(revoked_at=when)
        )

    async def touch(self, token_id: UUID, when: datetime) -> None:
        await self._session.execute(
            sa.update(ApiTokenRow).where(ApiTokenRow.id == token_id).values(last_used_at=when)
        )
