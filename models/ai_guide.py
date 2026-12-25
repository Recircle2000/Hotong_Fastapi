from __future__ import annotations

from sqlalchemy import JSON, Boolean, Column, Date, DateTime, Integer, String, Text, func, text

from models import Base


AI_GUIDE_CATEGORIES = (
    "shuttle_fare",
    "boarding_rules",
    "academic_calendar",
    "shuttle_policy",
    "city_bus_guide",
    "transfer_guide",
    "app_guide",
)


class AiGuide(Base):
    """호통 AI 질문성 안내(FAQ) 및 학사일정 관리 테이블."""

    __tablename__ = "ai_guides"

    id = Column(Integer, primary_key=True, index=True)
    category = Column(String(40), nullable=False, index=True)
    title = Column(String(120), nullable=False)
    keywords = Column(JSON, nullable=False, default=list)
    content = Column(Text, nullable=False, default="", server_default="")
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    sort_order = Column(Integer, nullable=False, default=0, server_default="0")
    # 노출 기간(KST 날짜, 양 끝 포함). 비어 있으면 제한 없음.
    valid_from = Column(Date, nullable=True)
    valid_until = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiGuideMiss(Base):
    """등록된 안내가 없어 답하지 못한 검색어 집계.

    질문 원문·기기 식별자·IP는 저장하지 않고, 모델이 뽑은 짧은 검색어와 횟수만 남긴다.
    """

    __tablename__ = "ai_guide_misses"

    id = Column(Integer, primary_key=True, index=True)
    query = Column(String(80), nullable=False, unique=True)
    topic = Column(String(40), nullable=True)
    count = Column(Integer, nullable=False, default=1, server_default="1")
    first_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
