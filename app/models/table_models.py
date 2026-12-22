"""The user's own data tables (app/services/data_tables.py): "store my monthly budget", "save this sheet as a table".

One row per table in ``data_tables`` and one per record in ``data_table_rows``. Names, columns and values are encrypted
like other personal data, so filters and totals run in Python on the decrypted rows of ONE table (bounded by
``LIMIT_DATA_TABLE_ROWS``). The embedding of a row's short text gives search by meaning; it is compared exactly inside
the table (index on ``table_id``) - an HNSW index would filter after its approximate scan and could miss the rows of a
small table."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.crypto import EncryptedJSON, EncryptedText
from app.db.base import Base, TimestampMixin
from app.models.document import embedding_type

__all__ = ["DataTable", "DataTableRow"]


class DataTable(TimestampMixin, Base):
    __tablename__ = "data_tables"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(EncryptedText("data_tables.name"))
    description: Mapped[str] = mapped_column(EncryptedText("data_tables.description"), default="")
    source: Mapped[str] = mapped_column(String(8), default="ai")  # ai (made in a chat) | upload (a file of the user)
    source_name: Mapped[str | None] = mapped_column(EncryptedText("data_tables.source_name"), default=None)
    # [{"name": "Amount", "type": "text|number|date|currency|yes/no", "currency": "EUR" (currency columns only)}]
    columns: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON("data_tables.columns"), default=list)
    # the chat it was made in; the table outlives the chat
    chat_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("chats.id", ondelete="SET NULL"), index=True,
                                                default=None)
    # made in the chat of an API key: only that key's chat sees it. None = the user's own table (every chat)
    api_key_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("api_keys.id", ondelete="CASCADE"), index=True,
                                                   default=None)


class DataTableRow(TimestampMixin, Base):
    __tablename__ = "data_table_rows"

    id: Mapped[int] = mapped_column(primary_key=True)
    table_id: Mapped[int] = mapped_column(Integer, ForeignKey("data_tables.id", ondelete="CASCADE"), index=True)
    # one value per column, in the table's column order (None = empty)
    cells: Mapped[list[Any]] = mapped_column(EncryptedJSON("data_table_rows.cells"), default=list)
    # "Category: food; Amount: EUR 300.00" - what the embedding is made from (also by embed_backfill.text_of)
    text: Mapped[str] = mapped_column(EncryptedText("data_table_rows.text"), default="")
    embedding: Mapped[list[float] | None] = mapped_column(embedding_type(), nullable=True, deferred=True)
