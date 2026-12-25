import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    literal_column,
)
from sqlalchemy.dialects.postgresql import to_tsvector
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> datetime:
    return datetime.now(UTC)


def uid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Owner(Base):
    __tablename__ = "owners"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    settings_revision: Mapped[int] = mapped_column(default=0)
    encrypted_llm_key: Mapped[str] = mapped_column(Text, default="")


class Connection(Base):
    __tablename__ = "business_connections"
    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), index=True)
    user_chat_id: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean)
    can_reply: Mapped[bool] = mapped_column(Boolean)
    rights: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_update_id: Mapped[int] = mapped_column(BigInteger, default=-1)
    __table_args__ = (UniqueConstraint("owner_id", "id"),)


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    connection_id: Mapped[str] = mapped_column(String(200))
    contact_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(300), default="")
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    revision: Mapped[int] = mapped_column(default=0)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    indicator_message_id: Mapped[int | None] = mapped_column(BigInteger)
    indicator_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_incoming: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sent: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "connection_id"],
            ["business_connections.owner_id", "business_connections.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("owner_id", "connection_id", "contact_id"),
    )


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    telegram_id: Mapped[int] = mapped_column(BigInteger)
    sender_id: Mapped[int | None] = mapped_column(BigInteger)
    direction: Mapped[str] = mapped_column(String(20))
    automation: Mapped[str] = mapped_column(String(20), default="unknown")
    text: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(30), default="text")
    source: Mapped[str] = mapped_column(String(30), default="business_update")
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted: Mapped[bool] = mapped_column(default=False)
    last_update_id: Mapped[int] = mapped_column(BigInteger, default=-1)
    __table_args__ = (
        UniqueConstraint("conversation_id", "telegram_id"),
        Index("ix_messages_timeline", "conversation_id", "sent_at", "telegram_id"),
        Index(
            "ix_messages_search",
            to_tsvector(literal_column("'russian'::regconfig"), text),
            postgresql_using="gin",
        ),
    )


class Summary(Base):
    __tablename__ = "conversation_summaries"
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer)
    # Extractive, source-attributed digest; never treated as verified model facts.
    entries: Mapped[list] = mapped_column(JSON)


class Fact(Base):
    __tablename__ = "memory_facts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    message_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), unique=True)
    speaker_id: Mapped[int] = mapped_column(BigInteger)
    quote: Mapped[str] = mapped_column(Text)


class UpdateReceipt(Base):
    __tablename__ = "update_receipts"
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Cursor(Base):
    __tablename__ = "poll_cursor"
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    offset: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Job(Base):
    __tablename__ = "background_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    settings_revision: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20), default="pending")
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(36))
    attempts: Mapped[int] = mapped_column(default=0)
    output: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(String(100), default="")
    approved: Mapped[bool] = mapped_column(default=False)
    notified: Mapped[bool] = mapped_column(default=False)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        UniqueConstraint("conversation_id", "revision"),
        Index("ix_jobs_due", "state", "due_at"),
    )
