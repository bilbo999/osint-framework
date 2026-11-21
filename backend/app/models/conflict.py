"""conflicts table: a functional attribute reported with different values by different sources."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import JSONType, UTCDateTime


class ConflictRow(Base):
    __tablename__ = "conflicts"

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    investigation_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("investigations.id", ondelete="CASCADE"), index=True
    )
    entity_id: Mapped[UUID] = mapped_column(sa.ForeignKey("entities.id", ondelete="CASCADE"))
    attribute: Mapped[str] = mapped_column(sa.String(64))
    #: {value: [finding ids]}: every reported value stays, with the findings that reported it
    values: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)

    __table_args__ = (
        sa.UniqueConstraint("investigation_id", "entity_id", "attribute", name="entity_attribute"),
    )
