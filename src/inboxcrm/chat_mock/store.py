"""Storage of the mock chat: channel messages (with Block Kit), issued triggers and modals."""

from __future__ import annotations

import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Engine,
    MetaData,
    Table,
    Text,
    delete,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB

SCHEMA = "chat"
metadata = MetaData(schema=SCHEMA)
messages = Table(
    "messages",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("channel", Text, nullable=False),
    Column("ts", Text, nullable=False, unique=True),
    Column("text", Text, nullable=False, server_default=""),
    Column("blocks", JSONB, nullable=False, server_default="[]"),
    Column("version", BigInteger, nullable=False, server_default="1"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
triggers = Table(
    "triggers",
    metadata,
    Column("trigger_id", Text, primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
views = Table(
    "views",
    metadata,
    Column("id", Text, primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("view", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default="open"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
TRIGGER_TTL = timedelta(seconds=30)  # Slack: 3 s; relaxed for a person clicking in a demo


class ChatStore:
    """Messages, triggers and views of the mock chat."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def create_schema(self) -> None:
        """Create the mock's tables."""
        metadata.create_all(self.engine)

    def post(self, channel: str, text: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
        """Store a new message; `ts` is a Slack-style "seconds.micros" id."""
        ts = f"{time.time():.6f}"
        with self.engine.begin() as conn:
            row = conn.execute(
                insert(messages)
                .values(channel=channel, ts=ts, text=text, blocks=blocks)
                .returning(messages)
            ).one()
        return dict(row._mapping)

    def update(
        self, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Replace a message's content."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(messages)
                .where(messages.c.channel == channel, messages.c.ts == ts)
                .values(
                    text=text, blocks=blocks, version=messages.c.version + 1, updated_at=func.now()
                )
                .returning(messages)
            ).first()
        return dict(row._mapping) if row else None

    def get(self, channel: str, ts: str) -> dict[str, Any] | None:
        """One message."""
        with self.engine.connect() as conn:
            row = conn.execute(
                select(messages).where(messages.c.channel == channel, messages.c.ts == ts)
            ).first()
        return dict(row._mapping) if row else None

    def history(self, channel: str, limit: int = 100) -> list[dict[str, Any]]:
        """Newest messages first (like conversations.history)."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(messages)
                .where(messages.c.channel == channel)
                .order_by(messages.c.id.desc())
                .limit(limit)
            ).all()
        return [dict(r._mapping) for r in rows]

    def counts(self) -> dict[str, int]:
        """Messages per channel."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(messages.c.channel, func.count()).group_by(messages.c.channel)
            ).all()
        return {r[0]: int(r[1]) for r in rows}

    def issue_trigger(self, user_id: str) -> str:
        """Issue a short-lived trigger id that a following views.open must present."""
        trigger_id = f"{int(time.time())}.{secrets.token_hex(8)}"
        with self.engine.begin() as conn:
            conn.execute(insert(triggers).values(trigger_id=trigger_id, user_id=user_id))
        return trigger_id

    def open_view(self, trigger_id: str, view: dict[str, Any]) -> dict[str, Any] | None:
        """Consume a fresh trigger and open a modal for its user; None if expired/unknown."""
        cutoff = datetime.now(UTC) - TRIGGER_TTL
        with self.engine.begin() as conn:
            trig = conn.execute(
                delete(triggers)
                .where(triggers.c.trigger_id == trigger_id, triggers.c.created_at >= cutoff)
                .returning(triggers.c.user_id)
            ).first()
            if trig is None:
                return None
            view_id = "V" + secrets.token_hex(5).upper()
            conn.execute(insert(views).values(id=view_id, user_id=trig.user_id, view=view))
        return {"id": view_id, **view}

    def open_views(self, user_id: str) -> list[dict[str, Any]]:
        """Modals currently open for a user."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(views)
                .where(views.c.user_id == user_id, views.c.status == "open")
                .order_by(views.c.created_at)
            ).all()
        return [dict(r._mapping) for r in rows]

    def close_view(self, view_id: str, status: str) -> dict[str, Any] | None:
        """Mark a modal submitted or cancelled."""
        with self.engine.begin() as conn:
            row = conn.execute(
                update(views)
                .where(views.c.id == view_id, views.c.status == "open")
                .values(status=status)
                .returning(views)
            ).first()
        return dict(row._mapping) if row else None

    def reset(self) -> None:
        """Delete everything (tests and demo)."""
        with self.engine.begin() as conn:
            for table in (views, triggers, messages):
                conn.execute(delete(table))
