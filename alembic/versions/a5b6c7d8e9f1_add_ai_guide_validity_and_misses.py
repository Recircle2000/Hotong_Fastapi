"""Add validity period to ai_guides and create ai_guide_misses.

Revision ID: a5b6c7d8e9f1
Revises: f4a5b6c7d8e9
Create Date: 2026-12-24 21:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a5b6c7d8e9f1"
down_revision: Union[str, None] = "f4a5b6c7d8e9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.add_column("ai_guides", sa.Column("valid_from", sa.Date(), nullable=True))
    op.add_column("ai_guides", sa.Column("valid_until", sa.Date(), nullable=True))

    op.create_table(
        "ai_guide_misses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("query", sa.String(length=80), nullable=False, unique=True),
        sa.Column("topic", sa.String(length=40), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_ai_guide_misses_last_seen_at", "ai_guide_misses", ["last_seen_at"])
    # 다른 서버 전용 테이블처럼 Supabase 공개 API(PostgREST) 역할에서는 접근할 수 없게 한다.
    op.execute(
        "revoke all on table bus_service.ai_guide_misses from public, anon, authenticated"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index("ix_ai_guide_misses_last_seen_at", table_name="ai_guide_misses")
    op.drop_table("ai_guide_misses")
    op.drop_column("ai_guides", "valid_until")
    op.drop_column("ai_guides", "valid_from")
