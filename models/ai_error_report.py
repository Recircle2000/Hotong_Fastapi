from __future__ import annotations

from sqlalchemy import JSON, Column, DateTime, Integer, String, Text, func

from models import Base


AI_ERROR_REPORT_REASONS = (
    "wrong_timetable",
    "misunderstood",
    "wrong_guide",
    "other",
)

AI_ERROR_REPORT_STATUSES = (
    "open",
    "resolved",
    "dismissed",
)


class AiErrorReport(Base):
    """사용자 동의로 제보된 호통 AI 대화 오류 기록 테이블.

    개인 식별 정보(계정 ID·학번·이메일·기기 식별자·IP)는 저장하지 않고,
    오류 재현과 분류·프롬프트 개선에 필요한 대화·생각과정 정보만 보관한다.
    """

    __tablename__ = "ai_error_reports"

    id = Column(Integer, primary_key=True, index=True)
    reason = Column(String(40), nullable=False, index=True)
    comment = Column(Text, nullable=True)
    user_message = Column(Text, nullable=False)
    ai_answer = Column(Text, nullable=False)
    history = Column(JSON, nullable=False, default=list)
    steps = Column(JSON, nullable=False, default=list)
    cards = Column(JSON, nullable=False, default=list)
    campus = Column(String(16), nullable=True)
    app_version = Column(String(40), nullable=True)
    platform = Column(String(20), nullable=True)
    status = Column(String(20), nullable=False, default="open", server_default="open", index=True)
    admin_note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
