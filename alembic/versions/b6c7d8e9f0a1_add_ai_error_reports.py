"""Create ai_error_reports table for user-consented AI error reports.

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f1
Create Date: 2026-12-31 03:20:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b6c7d8e9f0a1"
down_revision: Union[str, None] = "a5b6c7d8e9f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.create_table(
        "ai_error_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("reason", sa.String(length=40), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("user_message", sa.Text(), nullable=False),
        sa.Column("ai_answer", sa.Text(), nullable=False),
        sa.Column("history", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("steps", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("cards", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("campus", sa.String(length=16), nullable=True),
        sa.Column("app_version", sa.String(length=40), nullable=True),
        sa.Column("platform", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="open"),
        sa.Column("admin_note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_ai_error_reports_reason", "ai_error_reports", ["reason"])
    op.create_index("ix_ai_error_reports_status", "ai_error_reports", ["status"])
    op.create_index("ix_ai_error_reports_created_at", "ai_error_reports", ["created_at"])
    op.execute(
        "revoke all on table bus_service.ai_error_reports from public, anon, authenticated"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index("ix_ai_error_reports_created_at", table_name="ai_error_reports")
    op.drop_index("ix_ai_error_reports_status", table_name="ai_error_reports")
    op.drop_index("ix_ai_error_reports_reason", table_name="ai_error_reports")
    op.drop_table("ai_error_reports")
