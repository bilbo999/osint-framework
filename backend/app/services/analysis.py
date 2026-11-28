"""AnalysisPipeline: correlation -> confidence -> Exposure Score over what is already stored.

The orchestrator runs these three steps after the collectors. They are also needed when the stored
findings change without a collector run (removing a target deletes its findings): the derived
data (entities, relationships, confidences, score) must follow. Same rules as the orchestrator:
each step is best effort (the findings are already safe, so a failure only costs the analysis)
and the Exposure Score is skipped when the confidence step failed, since it reads its output.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

import structlog

from app.scoring.confidence import ConfidenceRunner
from app.scoring.exposure import ExposureRunner
from app.services.correlation import CorrelationRunner

log = structlog.get_logger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AnalysisPipeline:
    def __init__(
        self,
        correlation: CorrelationRunner,
        confidence: ConfidenceRunner,
        exposure: ExposureRunner,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._correlation = correlation
        self._confidence = confidence
        self._exposure = exposure
        self._clock = clock

    async def run(self, investigation_id: UUID) -> bool:
        """Re-derive everything; returns whether every step finished."""
        try:
            await self._correlation.run(investigation_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("correlation_failed", error=type(exc).__name__)
            return False
        reference_at = self._clock()  # ONE instant for freshness and the score (ADR-029 (8))
        try:
            await self._confidence.run(investigation_id, reference_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("confidence_failed", error=type(exc).__name__)
            return False
        try:
            await self._exposure.run(investigation_id, reference_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("exposure_failed", error=type(exc).__name__)
            return False
        return True
