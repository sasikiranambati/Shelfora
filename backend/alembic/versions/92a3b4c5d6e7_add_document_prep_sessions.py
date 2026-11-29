"""Add persistent document_prep_sessions and document_prep_pages tables

Revision ID: 92a3b4c5d6e7
Revises: 8192a3b4c5d6
Create Date: 2026-11-29 23:15:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision: str = "92a3b4c5d6e7"
down_revision: Union[str, None] = "8192a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())

    if "document_prep_sessions" not in tables:
        op.create_table(
            "document_prep_sessions",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("owner_key", sa.String(length=32), nullable=False),
            sa.Column("manifest_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Float(), nullable=False),
            sa.Column("updated_at", sa.Float(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_document_prep_sessions_id", "document_prep_sessions", ["id"], unique=False)
        op.create_index("ix_document_prep_sessions_owner_key", "document_prep_sessions", ["owner_key"], unique=False)
        op.create_index("ix_document_prep_sessions_updated_at", "document_prep_sessions", ["updated_at"], unique=False)
        op.create_index(
            "ix_doc_prep_sessions_owner_updated",
            "document_prep_sessions",
            ["owner_key", "updated_at"],
            unique=False,
        )

    if "document_prep_pages" not in tables:
        op.create_table(
            "document_prep_pages",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("session_id", sa.String(length=32), nullable=False),
            sa.Column("owner_key", sa.String(length=32), nullable=False),
            sa.Column("original_bytes", sa.LargeBinary(), nullable=False),
            sa.Column("created_at", sa.Float(), nullable=False),
            sa.ForeignKeyConstraint(["session_id"], ["document_prep_sessions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_document_prep_pages_id", "document_prep_pages", ["id"], unique=False)
        op.create_index("ix_document_prep_pages_session_id", "document_prep_pages", ["session_id"], unique=False)
        op.create_index("ix_document_prep_pages_owner_key", "document_prep_pages", ["owner_key"], unique=False)
        op.create_index(
            "ix_doc_prep_pages_session_owner",
            "document_prep_pages",
            ["session_id", "owner_key"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(inspect(bind).get_table_names())
    if "document_prep_pages" in tables:
        op.drop_table("document_prep_pages")
    if "document_prep_sessions" in tables:
        op.drop_table("document_prep_sessions")
