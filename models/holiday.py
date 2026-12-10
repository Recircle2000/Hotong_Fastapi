from sqlalchemy import Boolean, Column, Date, DateTime, Integer, String, func

from models import Base


class Holiday(Base):
    """셔틀 일정 판단에 쓰는 공휴일.

    source가 'kasi'인 행은 한국천문연구원 특일정보 API에서 받아 오고, 'manual'은 관리자가 직접 넣는다.
    동기화는 'kasi' 행의 이름만 고치고 is_active는 건드리지 않으므로, 관리자가 끈 공휴일은 꺼진 채로 남는다.
    """

    __tablename__ = "holidays"

    id = Column(Integer, primary_key=True, index=True)
    holiday_date = Column(Date, nullable=False, unique=True, index=True)
    name = Column(String(100), nullable=False)
    source = Column(String(10), nullable=False, default="kasi")
    is_active = Column(Boolean, nullable=False, default=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
