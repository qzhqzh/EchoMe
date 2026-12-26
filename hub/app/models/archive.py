"""Private archive. The owner namespace never derives from a shared Hub account."""

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector  # type: ignore[import-untyped]
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.models.memory import Base

_REFERENCE = ["archive_versions.owner", "archive_versions.key", "archive_versions.revision"]


class ArchiveVersion(Base):
    """One immutable payload per revision. Only the materialized tip flag changes."""

    __tablename__ = "archive_versions"
    __table_args__ = (
        UniqueConstraint("owner", "position", name="uq_archive_position"),
        Index("ix_archive_tip", "owner", "key", unique=True, postgresql_where=text("latest")),
        Index(
            "ix_archive_native",
            "owner",
            "native_hash",
            unique=True,
            postgresql_where=text("latest"),
        ),
        Index("ix_archive_time", "owner", "kind", "occurred_at"),
        Index("ix_archive_fact", "owner", "state_key", "occurred_at"),
        Index("ix_archive_facets", "labels", postgresql_using="gin"),
        Index("ix_archive_refs", "sources", postgresql_using="gin"),
    )

    owner: Mapped[str] = mapped_column(String(96), primary_key=True)
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    position: Mapped[int] = mapped_column(BigInteger)
    batch: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    latest: Mapped[bool] = mapped_column(Boolean)
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(240))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state_key: Mapped[str | None] = mapped_column(String(160))
    native_hash: Mapped[str | None] = mapped_column(String(64))
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB)
    sources: Mapped[list[str]] = mapped_column(ARRAY(Text))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, deferred=True)


class ArchiveBlob(Base):
    """Opaque originals. Identical content is shared only within the same owner."""

    __tablename__ = "archive_blobs"
    owner: Mapped[str] = mapped_column(String(96), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)


class ArchivePassage(Base):
    """Rebuildable index. Offsets refer to the exact entry in ArchiveVersion."""

    __tablename__ = "archive_passages"
    __table_args__ = (
        ForeignKeyConstraint(["owner", "key", "revision"], _REFERENCE),
        Index("ix_archive_lexical", "lexemes", postgresql_using="gin"),
        Index("ix_archive_speaker", "owner", "role", "at"),
    )

    owner: Mapped[str] = mapped_column(String(96), primary_key=True)
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry: Mapped[int] = mapped_column(Integer, primary_key=True)
    offset: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(String(16))
    author: Mapped[str | None] = mapped_column(String(128))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lexemes: Mapped[str] = mapped_column(TSVECTOR)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024))


class ArchiveNotice(Base):
    """Individually addressed, expiring summaries. No implicit publication."""

    __tablename__ = "archive_notices"
    __table_args__ = (
        ForeignKeyConstraint(["owner", "key", "revision"], _REFERENCE),
        Index("ix_archive_inbox", "owner", "recipient", "expires_at"),
    )

    owner: Mapped[str] = mapped_column(String(96), primary_key=True)
    notice_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(160))
    revision: Mapped[int] = mapped_column(Integer)
    recipient: Mapped[str] = mapped_column(String(96))
    summary: Mapped[str] = mapped_column(String(480))
    triggers: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ArchiveAudit(Base):
    """Minimal local access journal. Never retain queries, bodies or credentials."""

    __tablename__ = "archive_audit"
    __table_args__ = (Index("ix_archive_audit_time", "owner", "at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner: Mapped[str] = mapped_column(String(96))
    actor: Mapped[str] = mapped_column(String(96))
    action: Mapped[str] = mapped_column(String(32))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
