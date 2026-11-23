"""User administration. The only caller outside the API is the bootstrap CLI (`osint admin`)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from email_validator import EmailNotValidError, validate_email

from app.core.config import SecuritySection
from app.core.security import hash_password
from app.db.uow import UnitOfWork
from app.domain.auth import User
from app.domain.enums import Role
from app.domain.records import AuditEvent
from app.services.auth import normalize_email
from app.services.errors import ServiceValidationError, UserExistsError

USER_CREATED = "user.created"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class UserService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        security: SecuritySection,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._uow_factory = uow_factory
        self._security = security
        self._clock = clock

    async def create(self, email: str, password: str, role: Role, *, actor: str = "system") -> User:
        normalized = normalize_email(email)
        try:
            validate_email(normalized, check_deliverability=False)
        except EmailNotValidError as exc:
            raise ServiceValidationError(f"invalid email: {exc}") from exc
        if len(password) < self._security.password_min_length:
            raise ServiceValidationError(
                f"password must have at least {self._security.password_min_length} characters"
            )
        password_hash = await asyncio.to_thread(hash_password, password)
        now = self._clock()
        user = User(email=normalized, password_hash=password_hash, role=role, created_at=now)
        async with self._uow_factory() as uow:
            if await uow.users.get_by_email(normalized) is not None:
                raise UserExistsError
            await uow.users.add(user)
            await uow.audit.add(
                AuditEvent(
                    actor=actor,
                    action=USER_CREATED,
                    entity_type="user",
                    entity_id=user.id,
                    details={"role": role.value},
                    created_at=now,
                )
            )
            await uow.commit()
        return user
