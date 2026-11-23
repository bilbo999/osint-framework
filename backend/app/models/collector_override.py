"""collector_overrides table: runtime settings merged over config/collectors.yaml."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import NullableJSONType, UTCDateTime


class CollectorOverrideRow(Base):
    __tablename__ = "collector_overrides"

    collector: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    enabled: Mapped[bool | None] = mapped_column(sa.Boolean)
    timeout_seconds: Mapped[float | None] = mapped_column(sa.Float)
    rate_limit: Mapped[dict[str, Any] | None] = mapped_column(NullableJSONType)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
