"""Who may see or change which investigation (ADR-005, phase-08 "Riesgos").

* admin   : everything.
* analyst : only the investigations it owns, to read and to write.
* viewer  : read-only access to every investigation (the role exists to review work).

A user who may not see an investigation gets the same "not found" as for one that does not
exist, so existence is never leaked (404, not 403).
"""

from __future__ import annotations

from app.domain.auth import User
from app.domain.enums import Role
from app.domain.records import Investigation
from app.services.errors import InvestigationNotFoundError, PermissionDeniedError


def can_read(user: User, investigation: Investigation) -> bool:
    if user.role in {Role.ADMIN, Role.VIEWER}:
        return True
    return investigation.owner_id == user.id


def can_write(user: User, investigation: Investigation) -> bool:
    if user.role is Role.ADMIN:
        return True
    return user.role is Role.ANALYST and investigation.owner_id == user.id


def ensure_read(user: User, investigation: Investigation) -> None:
    if not can_read(user, investigation):
        raise InvestigationNotFoundError(investigation.id)


def ensure_write(user: User, investigation: Investigation) -> None:
    """404 when the investigation is not visible; 403 only for a viewer on a visible one."""
    ensure_read(user, investigation)
    if not can_write(user, investigation):
        raise PermissionDeniedError("this role cannot modify the investigation")
