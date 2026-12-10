"""Add the holidays table that replaces the holidayskr library.

셔틀 일정 판단에 쓰던 holidayskr는 앱이 켜질 때 GitHub에서 공휴일 JSON을 받아 왔고,
대체공휴일이 작성자가 손으로 넣어야만 반영돼 2027년 대체공휴일이 빠져 있었다.
이제 공휴일은 이 테이블에서만 읽는다. 한국천문연구원 특일정보 API(getRestDeInfo)를
매일 동기화하고(services/holiday.py), 관리자가 직접 넣거나 끌 수도 있다.

배포 직후 동기화가 아직 안 돌아도 판단이 맞도록 2026·2027년 공휴일을 넣어 둔다.
값은 2026-12-10에 같은 API에서 받은 응답 그대로다.

Revision ID: d1e2f3a4b5c6
Revises: c0d1e2f3a4b5
Create Date: 2026-12-10 00:00:00.000000
"""

from datetime import date
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "d1e2f3a4b5c6"
down_revision: Union[str, None] = "c0d1e2f3a4b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


SEED_HOLIDAYS = [
    ("2026-01-01", "1월1일"),
    ("2026-02-16", "설날"),
    ("2026-02-17", "설날"),
    ("2026-02-18", "설날"),
    ("2026-03-01", "삼일절"),
    ("2026-03-02", "대체공휴일(삼일절)"),
    ("2026-05-01", "노동절"),
    ("2026-05-05", "어린이날"),
    ("2026-05-24", "부처님오신날"),
    ("2026-05-25", "대체공휴일(부처님오신날)"),
    ("2026-06-03", "전국동시지방선거"),
    ("2026-06-06", "현충일"),
    ("2026-07-17", "제헌절"),
    ("2026-08-15", "광복절"),
    ("2026-08-17", "대체공휴일(광복절)"),
    ("2026-09-24", "추석"),
    ("2026-09-25", "추석"),
    ("2026-09-26", "추석"),
    ("2026-10-03", "개천절"),
    ("2026-10-05", "대체공휴일(개천절)"),
    ("2026-10-09", "한글날"),
    ("2026-12-25", "기독탄신일"),
    ("2027-01-01", "1월1일"),
    ("2027-02-06", "설날"),
    ("2027-02-07", "설날"),
    ("2027-02-08", "설날"),
    ("2027-02-09", "대체공휴일(설날)"),
    ("2027-03-01", "삼일절"),
    ("2027-05-01", "노동절"),
    ("2027-05-03", "대체공휴일(노동절)"),
    ("2027-05-05", "어린이날"),
    ("2027-05-13", "부처님오신날"),
    ("2027-06-06", "현충일"),
    ("2027-07-17", "제헌절"),
    ("2027-07-19", "대체공휴일(제헌절)"),
    ("2027-08-15", "광복절"),
    ("2027-08-16", "대체공휴일(광복절)"),
    ("2027-09-14", "추석"),
    ("2027-09-15", "추석"),
    ("2027-09-16", "추석"),
    ("2027-10-03", "개천절"),
    ("2027-10-04", "대체공휴일(개천절)"),
    ("2027-10-09", "한글날"),
    ("2027-10-11", "대체공휴일(한글날)"),
    ("2027-12-25", "기독탄신일"),
    ("2027-12-27", "대체공휴일(기독탄신일)"),
]


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    holidays = op.create_table(
        "holidays",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("holiday_date", sa.Date(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("source", sa.String(length=10), server_default="kasi", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("source in ('kasi', 'manual')", name="ck_holidays_source"),
    )
    op.create_index("ix_holidays_holiday_date", "holidays", ["holiday_date"], unique=True)
    # 다른 서버 전용 테이블처럼 Supabase 공개 API(PostgREST) 역할에서는 접근할 수 없게 한다.
    op.execute("revoke all on table bus_service.holidays from public, anon, authenticated")

    op.bulk_insert(
        holidays,
        [
            {"holiday_date": date.fromisoformat(day), "name": name, "source": "kasi", "is_active": True}
            for day, name in SEED_HOLIDAYS
        ],
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index("ix_holidays_holiday_date", table_name="holidays")
    op.drop_table("holidays")
