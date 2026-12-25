"""Add ai_guides table and initial Hotong AI FAQ seed rows.

Revision ID: f4a5b6c7d8e9
Revises: e2f3a4b5c6d7
Create Date: 2026-12-24 18:25:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "f4a5b6c7d8e9"
down_revision: Union[str, None] = "e2f3a4b5c6d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


SEED_GUIDES = [
    {
        "category": "shuttle_fare",
        "title": "셔틀버스 요금 안내",
        "keywords": ["요금", "얼마", "가격", "비용", "무료", "유료", "결제", "카드", "현금", "셔틀"],
        "content": "교내 무료 셔틀은 없으며, 모든 호서대 셔틀버스 노선 요금은 1,300원입니다. 교통카드로 결제할 수 있습니다.",
        "is_active": True,
        "sort_order": 10,
    },
    {
        "category": "boarding_rules",
        "title": "셔틀버스 탑승 방법",
        "keywords": ["탑승", "조건", "어떻게", "타는", "방법", "교통카드", "태그", "예약", "셔틀"],
        "content": "별도 예약 없이 승차 시 교통카드만 태그하면 탑승할 수 있습니다.",
        "is_active": True,
        "sort_order": 20,
    },
    {
        "category": "shuttle_policy",
        "title": "셔틀 분실물 및 운영 문의처",
        "keywords": ["분실물", "두고", "잃어버", "문의", "전화", "연락처", "운영", "고객센터", "분실"],
        "content": "",
        "is_active": False,
        "sort_order": 30,
    },
    {
        "category": "academic_calendar",
        "title": "학사일정 및 개강·방학 셔틀 운행 일정",
        "keywords": ["학사일정", "개강", "종강", "방학", "학기", "계절학기", "언제부터", "운행", "일정", "셔틀"],
        "content": "",
        "is_active": False,
        "sort_order": 40,
    },
    {
        "category": "shuttle_policy",
        "title": "주말·공휴일·방학 셔틀 운행 안내",
        "keywords": ["주말", "토요일", "일요일", "공휴일", "휴일", "방학", "운행", "시간표", "원칙", "규정"],
        "content": "요일(평일·토요일·일요일/공휴일) 및 학기·방학 일정 유형에 따라 시간표가 달라지며, 호통 앱에서 날짜별 시간표와 최신 공지를 확인할 수 있습니다.",
        "is_active": True,
        "sort_order": 50,
    },
    {
        "category": "shuttle_policy",
        "title": "교내 셔틀과 수도권 통학버스 구분",
        "keywords": ["통학버스", "수도권", "광역", "시외", "교내", "차이", "구분", "예약"],
        "content": "호통 앱은 아산캠퍼스·천안캠퍼스와 천안·아산 주요 거점을 오가는 교내 셔틀버스 시간표를 제공합니다. 수도권 유료 통학버스는 별도 예약·운영 체계로 다릅니다.",
        "is_active": True,
        "sort_order": 60,
    },
    {
        "category": "city_bus_guide",
        "title": "아산캠퍼스 시내버스 주요 노선 안내",
        "keywords": ["아산", "아캠", "시내버스", "노선", "순환5", "1000", "810", "820", "821", "822", "뭐 타"],
        "content": "순환5·1000번은 천안아산역(KTX)·아산역·탕정 방면, 810·820·821·822번은 배방·온양온천역·아산터미널 방면으로 주로 이용합니다.",
        "is_active": True,
        "sort_order": 70,
    },
    {
        "category": "city_bus_guide",
        "title": "천안캠퍼스 시내버스 주요 노선 안내",
        "keywords": ["천안", "천캠", "시내버스", "노선", "24", "81", "각원사", "뭐 타"],
        "content": "24·81번 노선이 천안캠퍼스(각원사 방면)와 천안종합터미널·천안역·두정동 등을 연결합니다.",
        "is_active": True,
        "sort_order": 80,
    },
    {
        "category": "city_bus_guide",
        "title": "시내버스 요금 및 환승 안내",
        "keywords": ["시내버스", "환승", "하차", "태그", "무료환승", "요금", "카드"],
        "content": "천안·아산 시내버스는 교통카드 이용 시 하차 태그를 해야 무료 환승 혜택을 받을 수 있습니다.",
        "is_active": True,
        "sort_order": 90,
    },
    {
        "category": "transfer_guide",
        "title": "아산캠퍼스 ↔ 천안캠퍼스 이동 안내",
        "keywords": ["아캠", "천캠", "캠퍼스", "이동", "왕래", "셔틀", "방법", "대안"],
        "content": "두 캠퍼스 간 직통 셔틀을 이용할 수 있으며, 셔틀 운행이 없는 시간대에는 천안아산역/아산역·천안역을 경유하는 시내버스나 1호선을 이용하면 됩니다.",
        "is_active": True,
        "sort_order": 100,
    },
    {
        "category": "transfer_guide",
        "title": "천안아산역(KTX) ↔ 아산역(1호선) 환승 안내",
        "keywords": ["천안아산역", "ktx", "아산역", "1호선", "환승", "도보", "연결", "통로"],
        "content": "천안아산역(KTX)과 1호선 아산역은 연결 통로로 도보 이동이 가능하며, 1호선 시간표 조회 시 아산역을 선택하면 됩니다.",
        "is_active": True,
        "sort_order": 110,
    },
    {
        "category": "app_guide",
        "title": "호통 택시팟(동승) 이용 안내",
        "keywords": ["택시팟", "택시", "동승", "사용법", "이용", "정산", "채팅", "파티"],
        "content": "같은 방향으로 이동하는 학생끼리 택시팟을 만들거나 참여해 채팅으로 탑승 위치·정산을 조율할 수 있습니다.",
        "is_active": True,
        "sort_order": 120,
    },
    {
        "category": "app_guide",
        "title": "캠퍼스 기본 설정 변경 및 오류 제보",
        "keywords": ["설정", "캠퍼스", "변경", "오류", "제보", "틀려", "문의", "앱"],
        "content": "앱 설정에서 기본 캠퍼스(아산/천안)를 변경할 수 있으며, 시간표·정보 오류는 공지나 문의 경로를 통해 제보할 수 있습니다.",
        "is_active": True,
        "sort_order": 130,
    },
]


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    ai_guides_table = op.create_table(
        "ai_guides",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("category", sa.String(length=40), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("keywords", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_ai_guides_category", "ai_guides", ["category"])
    op.bulk_insert(ai_guides_table, SEED_GUIDES)
    # 다른 서버 전용 테이블처럼 Supabase 공개 API(PostgREST) 역할에서는 접근할 수 없게 한다.
    op.execute(
        "revoke all on table bus_service.ai_guides from public, anon, authenticated"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index("ix_ai_guides_category", table_name="ai_guides")
    op.drop_table("ai_guides")
