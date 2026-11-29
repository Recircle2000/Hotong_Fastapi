from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)

from models import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


SHUTTLE_DELAY_REPORT_TYPES = ("ARRIVED", "NOT_YET", "PASSED_BY")
SHUTTLE_DELAY_REPORT_MODES = ("WAITING", "RIDING")
SHUTTLE_RUN_OVERRIDE_STATUSES = ("CANCELLED", "NORMAL")


class ShuttleReportDevice(Base):
    """익명 제보 기기. 앱이 만든 UUID를 서버 비밀키로 해시한 값만 저장한다."""

    __tablename__ = "shuttle_report_devices"

    id = Column(Integer, primary_key=True)
    device_hash = Column(String(64), nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    blocked_at = Column(DateTime(timezone=True), nullable=True)
    blocked_by_admin_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    block_reason = Column(String(200), nullable=True)


class ShuttleDelayReport(Base):
    """이용자가 본 사실(원시 관측). 어느 회차인지는 저장하지 않고 조회할 때 서버가 매칭한다."""

    __tablename__ = "shuttle_delay_reports"

    id = Column(Integer, primary_key=True)
    service_date = Column(Date, nullable=False)
    route_id = Column(Integer, ForeignKey("shuttle_routes.id", ondelete="CASCADE"), nullable=False)
    station_id = Column(Integer, ForeignKey("shuttle_stations.id", ondelete="CASCADE"), nullable=False)
    # 사용자가 열어 둔 회차·정류장 순서는 매칭 동점 처리용 힌트로만 쓴다.
    stop_order_hint = Column(Integer, nullable=True)
    hint_schedule_id = Column(Integer, ForeignKey("schedules.id", ondelete="SET NULL"), nullable=True)
    report_type = Column(String(16), nullable=False)
    mode = Column(String(16), nullable=False)
    # 앱에서 누른 시각(서버가 받은 시각 − 앱이 보낸 경과 시간)
    observed_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    device_id = Column(Integer, ForeignKey("shuttle_report_devices.id", ondelete="CASCADE"), nullable=False)
    ip_hash = Column(String(64), nullable=True)
    is_hidden = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    hidden_by_admin_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    hidden_at = Column(DateTime(timezone=True), nullable=True)
    # "n분째 안 와요"에서 고른 기다린 시간(분). 그 시간 동안 이 노선 버스가 없었다는 뜻이다.
    waited_minutes = Column(SmallInteger, nullable=True)
    # 버스는 왔지만 만차라 못 탔다.
    is_full = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # 앱이 누를 때 만든 ID. 여러 노선에 낸 "안 와요"는 이 ID 하나로 묶이고, 재전송·취소 단위가 된다.
    client_report_id = Column(String(36), nullable=True)
    # 서버가 받은 시각. 취소 가능 시간을 이 값으로 잰다.
    received_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "report_type in ('ARRIVED', 'NOT_YET', 'PASSED_BY')",
            name="ck_shuttle_delay_reports_type",
        ),
        CheckConstraint("mode in ('WAITING', 'RIDING')", name="ck_shuttle_delay_reports_mode"),
        # 만차 직행은 정류장에서 볼 수 없으므로 탑승자 예고만 받는다.
        CheckConstraint(
            "report_type <> 'PASSED_BY' or mode = 'RIDING'",
            name="ck_shuttle_delay_reports_passed_by_riding",
        ),
        CheckConstraint(
            "waited_minutes is null or (report_type = 'NOT_YET' and waited_minutes between 0 and 60)",
            name="ck_shuttle_delay_reports_waited_not_yet",
        ),
        CheckConstraint(
            "not is_full or (report_type = 'ARRIVED' and mode = 'WAITING')",
            name="ck_shuttle_delay_reports_full_arrived_waiting",
        ),
        Index("ix_shuttle_delay_reports_date_route", "service_date", "route_id"),
        Index("ix_shuttle_delay_reports_device_date", "device_id", "service_date"),
        Index("ix_shuttle_delay_reports_device_client", "device_id", "client_report_id"),
    )


class ShuttleRunOverride(Base):
    """관리자가 확정한 회차 운행 상태(결행/정상). 자동 판단보다 우선한다."""

    __tablename__ = "shuttle_run_overrides"

    id = Column(Integer, primary_key=True)
    schedule_id = Column(Integer, ForeignKey("schedules.id", ondelete="CASCADE"), nullable=False)
    service_date = Column(Date, nullable=False)
    status = Column(String(16), nullable=False)
    note = Column(Text, nullable=True)
    admin_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)

    __table_args__ = (
        UniqueConstraint("schedule_id", "service_date", name="uq_shuttle_run_overrides_run"),
        CheckConstraint("status in ('CANCELLED', 'NORMAL')", name="ck_shuttle_run_overrides_status"),
    )
