"""Add anonymous shuttle delay reports, report devices and admin run overrides.

Revision ID: a7b8c9d0e1f2
Revises: f3a4b5c6d7e8
Create Date: 2026-11-07 12:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    op.create_table(
        "shuttle_report_devices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("device_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("blocked_by_admin_id", sa.Integer(), nullable=True),
        sa.Column("block_reason", sa.String(length=200), nullable=True),
        sa.ForeignKeyConstraint(["blocked_by_admin_id"], ["users.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("device_hash", name="uq_shuttle_report_devices_hash"),
    )

    op.create_table(
        "shuttle_delay_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("service_date", sa.Date(), nullable=False),
        sa.Column("route_id", sa.Integer(), nullable=False),
        sa.Column("station_id", sa.Integer(), nullable=False),
        sa.Column("stop_order_hint", sa.Integer(), nullable=True),
        sa.Column("hint_schedule_id", sa.Integer(), nullable=True),
        sa.Column("report_type", sa.String(length=16), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("ip_hash", sa.String(length=64), nullable=True),
        sa.Column("is_hidden", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("hidden_by_admin_id", sa.Integer(), nullable=True),
        sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["route_id"], ["shuttle_routes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["station_id"], ["shuttle_stations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["hint_schedule_id"], ["schedules.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["device_id"], ["shuttle_report_devices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["hidden_by_admin_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "report_type in ('ARRIVED', 'NOT_YET', 'PASSED_BY')",
            name="ck_shuttle_delay_reports_type",
        ),
        sa.CheckConstraint("mode in ('WAITING', 'RIDING')", name="ck_shuttle_delay_reports_mode"),
        sa.CheckConstraint(
            "report_type <> 'PASSED_BY' or mode = 'RIDING'",
            name="ck_shuttle_delay_reports_passed_by_riding",
        ),
    )
    op.create_index(
        "ix_shuttle_delay_reports_date_route", "shuttle_delay_reports", ["service_date", "route_id"]
    )
    op.create_index(
        "ix_shuttle_delay_reports_device_date", "shuttle_delay_reports", ["device_id", "service_date"]
    )

    op.create_table(
        "shuttle_run_overrides",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("schedule_id", sa.Integer(), nullable=False),
        sa.Column("service_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("admin_id", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["schedule_id"], ["schedules.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["admin_id"], ["users.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("schedule_id", "service_date", name="uq_shuttle_run_overrides_run"),
        sa.CheckConstraint("status in ('CANCELLED', 'NORMAL')", name="ck_shuttle_run_overrides_status"),
    )

    # Supabase 공개 API(PostgREST) 역할에서는 접근할 수 없게 한다.
    for table in ("shuttle_report_devices", "shuttle_delay_reports", "shuttle_run_overrides"):
        op.execute(f"revoke all on table bus_service.{table} from public, anon, authenticated")

    # 원시 제보는 개인정보 최소 보관을 위해 30일 뒤 지운다.
    op.execute(
        """
        create or replace procedure public.purge_expired_shuttle_delay_reports()
        language plpgsql
        security invoker
        as $$
        begin
            delete from bus_service.shuttle_delay_reports
             where service_date < (pg_catalog.now() at time zone 'Asia/Seoul')::date - 30;
        end;
        $$;
        revoke execute on procedure public.purge_expired_shuttle_delay_reports()
        from public, anon, authenticated;
        """
    )
    op.execute(
        """
        do $$
        declare job_id bigint;
        begin
            for job_id in select jobid from cron.job where jobname = 'purge-shuttle-delay-reports'
            loop
                perform cron.unschedule(job_id);
            end loop;
            perform cron.schedule(
                'purge-shuttle-delay-reports',
                '20 19 * * *',
                'call public.purge_expired_shuttle_delay_reports();'
            );
        end;
        $$;
        """
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        """
        do $$
        declare job_id bigint;
        begin
            for job_id in select jobid from cron.job where jobname = 'purge-shuttle-delay-reports'
            loop
                perform cron.unschedule(job_id);
            end loop;
        end;
        $$;
        """
    )
    op.execute("drop procedure if exists public.purge_expired_shuttle_delay_reports()")
    op.drop_table("shuttle_run_overrides")
    op.drop_table("shuttle_delay_reports")
    op.drop_table("shuttle_report_devices")
