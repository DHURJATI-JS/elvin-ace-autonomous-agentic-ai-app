"""News / scams / market data, visualizations (+ stored AI questions), price tracking and plans."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type

__all__ = [
    "MarketQuote",
    "MarketSymbol",
    "NewsItem",
    "Plan",
    "ProductPrice",
    "TrackedProduct",
    "Visualization",
    "VizQuestion",
]


class NewsItem(Base):
    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(12), index=True)  # news | scam | market
    feed: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(400))
    url: Mapped[str] = mapped_column(String(800), unique=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None, index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)

    __table_args__ = (
        Index("ix_news_items_embedding_hnsw", "embedding", postgresql_using="hnsw",
              postgresql_with=HNSW_WITH, postgresql_ops={"embedding": EMBED_OPS}),
    )


class MarketSymbol(Base):
    __tablename__ = "market_symbols"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    kind: Mapped[str] = mapped_column(String(12), default="stock")  # stock | index | crypto | fx
    last_price: Mapped[float | None] = mapped_column(Float, default=None)
    change_pct: Mapped[float | None] = mapped_column(Float, default=None)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class MarketQuote(Base):
    __tablename__ = "market_quotes"
    __table_args__ = (UniqueConstraint("symbol", "day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    day: Mapped[date] = mapped_column(Date)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float, default=0.0)


class Visualization(TimestampMixin, Base):
    """A chart shown in the app. Its AI Q&A (VizQuestion) lives exactly as long as the visualization."""

    __tablename__ = "visualizations"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    source_kind: Mapped[str] = mapped_column(String(24))  # excel | product | montecarlo | market | plan | data
    source_ref: Mapped[str | None] = mapped_column(String(300), default=None)
    chart: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # chart.js-like spec(s)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # the numbers behind the chart
    insight: Mapped[str] = mapped_column(Text, default="")
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)


class VizQuestion(Base):
    __tablename__ = "viz_questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    viz_id: Mapped[int] = mapped_column(ForeignKey("visualizations.id", ondelete="CASCADE"), index=True)
    question: Mapped[str] = mapped_column(EncryptedText("viz_questions.question"))
    answer: Mapped[str] = mapped_column(EncryptedText("viz_questions.answer"), default="")
    status: Mapped[str] = mapped_column(String(12), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TrackedProduct(TimestampMixin, Base):
    __tablename__ = "tracked_products"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(800))
    title: Mapped[str] = mapped_column(String(300), default="")
    store: Mapped[str] = mapped_column(String(120), default="")
    currency: Mapped[str] = mapped_column(String(8), default="")
    current_price: Mapped[float | None] = mapped_column(Float, default=None)
    target_price: Mapped[float | None] = mapped_column(Float, default=None)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # OCR/DOM extracted specs
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ProductPrice(Base):
    __tablename__ = "product_prices"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("tracked_products.id", ondelete="CASCADE"), index=True)
    price: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(8), default="")
    method: Mapped[str] = mapped_column(String(16), default="dom")  # dom | ocr | vision
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class Plan(TimestampMixin, Base):
    """Trip / day / business / study plans, rendered visually (timeline, budget chart, checklist)."""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="trip")
    title: Mapped[str] = mapped_column(String(200))
    plan: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    sources: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    chat_id: Mapped[int | None] = mapped_column(Integer, default=None)
