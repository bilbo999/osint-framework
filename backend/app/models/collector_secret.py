"""collector_secrets table: API keys entered from the UI, encrypted with Fernet (ADR-005)."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import UTCDateTime


class CollectorSecretRow(Base):
    __tablename__ = "collector_secrets"

    collector: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(sa.Text)
    last4: Mapped[str] = mapped_column(sa.String(4))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
