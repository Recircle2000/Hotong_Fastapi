"""Add stop-level fields to shuttle delay reports.

제보를 회차가 아니라 정류장 기준 사실로 쓰기 위한 값을 더한다.
- waited_minutes: "몇 분째 안 와요"의 기다린 시간
- is_full: 버스는 왔지만 만차라 못 탐
- client_report_id: 앱이 누를 때 만든 ID. 재전송 중복을 막고 취소 단위가 된다.
- received_at: 서버가 받은 시각. observed_at은 이제 앱이 누른 시각(받은 시각 − 경과)이다.

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-11-28 12:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b8c9d0e1f2a3"
down_revision: Union[str, None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.add_column("shuttle_delay_reports", sa.Column("waited_minutes", sa.SmallInteger(), nullable=True))
    op.add_column(
        "shuttle_delay_reports",
        sa.Column("is_full", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("shuttle_delay_reports", sa.Column("client_report_id", sa.String(length=36), nullable=True))
    op.add_column("shuttle_delay_reports", sa.Column("received_at", sa.DateTime(timezone=True), nullable=True))

    op.create_check_constraint(
        "ck_shuttle_delay_reports_waited_not_yet",
        "shuttle_delay_reports",
        "waited_minutes is null or (report_type = 'NOT_YET' and waited_minutes between 0 and 60)",
    )
    op.create_check_constraint(
        "ck_shuttle_delay_reports_full_arrived_waiting",
        "shuttle_delay_reports",
        "not is_full or (report_type = 'ARRIVED' and mode = 'WAITING')",
    )
    op.create_index(
        "ix_shuttle_delay_reports_device_client",
        "shuttle_delay_reports",
        ["device_id", "client_report_id"],
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index("ix_shuttle_delay_reports_device_client", table_name="shuttle_delay_reports")
    op.drop_constraint("ck_shuttle_delay_reports_full_arrived_waiting", "shuttle_delay_reports", type_="check")
    op.drop_constraint("ck_shuttle_delay_reports_waited_not_yet", "shuttle_delay_reports", type_="check")
    op.drop_column("shuttle_delay_reports", "received_at")
    op.drop_column("shuttle_delay_reports", "client_report_id")
    op.drop_column("shuttle_delay_reports", "is_full")
    op.drop_column("shuttle_delay_reports", "waited_minutes")
