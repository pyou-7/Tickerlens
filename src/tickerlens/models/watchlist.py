import datetime as dt

from sqlalchemy import Float, String, DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from tickerlens.models.base import Base


class WatchlistEntry(Base):
    """A pinned company on the home screen. CIK is the canonical key."""

    __tablename__ = "watchlist"

    cik: Mapped[str] = mapped_column(String(10), primary_key=True)
    added_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    # Personal reminder of why the company is being watched (PRD §4.6).
    note: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Free-form tags, comma-separated (e.g. "dividend, ai"). Normalized at
    # write time: max 5 tags, 20 chars each (PRD §4.6, tags slice).
    tags: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Optional personal buy-zone target entry price (USD).
    target_price: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
