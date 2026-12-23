from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import BigInteger, Column, DateTime, Integer, String

from models import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AiMonthlyUsage(Base):
    """호통 AI 월별 토큰·비용 누적 테이블 (월간 예산 하드캡 및 관리자 모니터링용)."""

    __tablename__ = "ai_monthly_usage"

    year_month = Column(String(7), primary_key=True)  # 예: "2026-12" (KST)
    request_count = Column(Integer, nullable=False, default=0)
    cache_hit_count = Column(Integer, nullable=False, default=0)
    input_tokens = Column(BigInteger, nullable=False, default=0)
    cached_input_tokens = Column(BigInteger, nullable=False, default=0)
    output_tokens = Column(BigInteger, nullable=False, default=0)
    estimated_cost_krw = Column(Integer, nullable=False, default=0)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
