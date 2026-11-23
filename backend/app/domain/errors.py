"""Domain errors: the expected, user-facing failures (mapped to RFC 9457 problem responses by `app.api.errors`).

They live in the domain so every layer (scoring, graph, services, API) can raise or catch them without
an upward import (review B7, ADR-021)."""

from __future__ import annotations

from uuid import UUID


class ServiceError(Exception):
    """Base class for expected, user-facing service failures."""


class InvestigationNotFoundError(ServiceError):
    def __init__(self, investigation_id: UUID) -> None:
        super().__init__(f"investigation {investigation_id} not found")
        self.investigation_id = investigation_id


class InvestigationClosedError(ServiceError):
    """Raised on any write to a CLOSED investigation (read-only until reopened)."""

    def __init__(self, investigation_id: UUID) -> None:
        super().__init__(f"investigation {investigation_id} is closed (read-only)")
        self.investigation_id = investigation_id


class PersistenceError(ServiceError):
    """Collector output cannot be persisted consistently (nothing is written)."""


class TargetNotFoundError(PersistenceError):
    def __init__(self, target_id: UUID) -> None:
        super().__init__(f"target {target_id} not found")
        self.target_id = target_id


class MissingEvidenceError(PersistenceError):
    """A finding references evidence that is neither attached nor already stored."""


class MissingFindingError(PersistenceError):
    """A finding derives from a finding that is neither in the same batch nor stored in the same
    investigation (provenance would point nowhere: SPECS.md rule 8)."""


class MissingSourceError(PersistenceError):
    """A finding/evidence references a source that was not provided nor stored."""


# ----------------------------------------------------------------------------- Phase 8 (API)
class ResourceNotFoundError(ServiceError):
    """A resource does not exist *or the caller may not know it exists* (always HTTP 404)."""

    def __init__(self, kind: str, resource_id: object = None) -> None:
        super().__init__(f"{kind} not found")
        self.kind = kind
        self.resource_id = resource_id


class AuthenticationError(ServiceError):
    """Credentials missing, wrong, expired or revoked. The message is always generic."""


class PermissionDeniedError(ServiceError):
    """Authenticated, but the role does not allow the operation."""


class ConflictError(ServiceError):
    """The request is valid but clashes with the current state (HTTP 409)."""


class InvestigationBusyError(ConflictError):
    def __init__(self, investigation_id: UUID) -> None:
        super().__init__(f"investigation {investigation_id} is already queued or running")
        self.investigation_id = investigation_id


class UserExistsError(ConflictError):
    def __init__(self) -> None:
        super().__init__("a user with that email already exists")


class UnknownCollectorError(ServiceError):
    """A collector name is not registered. Used for path lookups (404) and bodies (422)."""

    def __init__(self, names: list[str]) -> None:
        super().__init__(f"unknown collector(s): {', '.join(sorted(names))}")
        self.names = names


class ServiceValidationError(ServiceError):
    """A value is well-formed but not acceptable (HTTP 422)."""


class NothingToRunError(ServiceValidationError):
    """The requested scan would run no collector at all: none of the selected collectors is
    enabled, or none supports any target of the investigation (HTTP 422)."""


class FeatureUnavailableError(ServiceError):
    """The feature depends on something not configured (encryption key, renderer): HTTP 503/501."""

    def __init__(self, message: str, *, not_implemented: bool = False) -> None:
        super().__init__(message)
        self.not_implemented = not_implemented
