"""private evidence archive

Revision ID: 022
Revises: 021
Create Date: 2026-12-26 20:00:27.281849
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from pgvector.sqlalchemy import Vector

# revision identifiers, used by Alembic.
revision: str = "022"
down_revision: Union[str, None] = "021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "archive_audit",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("owner", sa.String(length=96), nullable=False),
        sa.Column("actor", sa.String(length=96), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_archive_audit_time", "archive_audit", ["owner", "at"], unique=False)
    op.create_table(
        "archive_blobs",
        sa.Column("owner", sa.String(length=96), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.PrimaryKeyConstraint("owner", "digest"),
    )
    op.create_table(
        "archive_versions",
        sa.Column("owner", sa.String(length=96), nullable=False),
        sa.Column("key", sa.String(length=160), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("position", sa.BigInteger(), nullable=False),
        sa.Column("batch", sa.String(length=64), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("latest", sa.Boolean(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=240), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state_key", sa.String(length=160), nullable=True),
        sa.Column("native_hash", sa.String(length=64), nullable=True),
        sa.Column("labels", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("sources", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("owner", "key", "revision"),
        sa.UniqueConstraint("owner", "position", name="uq_archive_position"),
    )
    op.create_index(
        "ix_archive_native",
        "archive_versions",
        ["owner", "native_hash"],
        unique=True,
        postgresql_where=sa.text("latest"),
    )
    op.create_index(
        "ix_archive_facets", "archive_versions", ["labels"], unique=False, postgresql_using="gin"
    )
    op.create_index(
        "ix_archive_fact", "archive_versions", ["owner", "state_key", "occurred_at"], unique=False
    )
    op.create_index(
        "ix_archive_refs", "archive_versions", ["sources"], unique=False, postgresql_using="gin"
    )
    op.create_index(
        "ix_archive_time", "archive_versions", ["owner", "kind", "occurred_at"], unique=False
    )
    op.create_index(
        "ix_archive_tip",
        "archive_versions",
        ["owner", "key"],
        unique=True,
        postgresql_where=sa.text("latest"),
    )
    op.create_table(
        "archive_notices",
        sa.Column("owner", sa.String(length=96), nullable=False),
        sa.Column("notice_id", sa.String(length=64), nullable=False),
        sa.Column("key", sa.String(length=160), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("recipient", sa.String(length=96), nullable=False),
        sa.Column("summary", sa.String(length=480), nullable=False),
        sa.Column("triggers", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner", "key", "revision"],
            ["archive_versions.owner", "archive_versions.key", "archive_versions.revision"],
        ),
        sa.PrimaryKeyConstraint("owner", "notice_id"),
    )
    op.create_index(
        "ix_archive_inbox", "archive_notices", ["owner", "recipient", "expires_at"], unique=False
    )
    op.create_table(
        "archive_passages",
        sa.Column("owner", sa.String(length=96), nullable=False),
        sa.Column("key", sa.String(length=160), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("entry", sa.Integer(), nullable=False),
        sa.Column("offset", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("author", sa.String(length=128), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tokens", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("embedding", Vector(1024), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner", "key", "revision"],
            ["archive_versions.owner", "archive_versions.key", "archive_versions.revision"],
        ),
        sa.PrimaryKeyConstraint("owner", "key", "revision", "entry", "offset"),
    )
    op.create_index(
        "ix_archive_lexical", "archive_passages", ["tokens"], unique=False, postgresql_using="gin"
    )
    op.create_index("ix_archive_speaker", "archive_passages", ["owner", "role", "at"], unique=False)


def downgrade() -> None:
    # Rolling the application back never requires deleting the archive.
    op.execute("""
        LOCK TABLE archive_versions, archive_blobs, archive_passages,
            archive_notices, archive_audit IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT 1 FROM archive_versions)
                OR EXISTS(SELECT 1 FROM archive_blobs)
                OR EXISTS(SELECT 1 FROM archive_passages)
                OR EXISTS(SELECT 1 FROM archive_notices)
                OR EXISTS(SELECT 1 FROM archive_audit) THEN
                RAISE EXCEPTION '022 contains data. Disable the archive and retain its tables.';
            END IF;
        END $$;
    """)
    for name in (
        "archive_passages",
        "archive_notices",
        "archive_versions",
        "archive_blobs",
        "archive_audit",
    ):
        op.drop_table(name)
