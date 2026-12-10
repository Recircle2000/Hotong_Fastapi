from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


HolidaySource = Literal["kasi", "manual"]


class AdminHolidayItem(BaseModel):
    id: int
    date: date
    name: str
    source: HolidaySource
    is_active: bool
    # 그날 실제로 적용되는 셔틀 일정. 공휴일이 예외 일정과 겹칠 때 결과를 바로 확인하려고 함께 준다.
    schedule_type: str | None = None
    schedule_type_name: str | None = None


class AdminHolidayCreateRequest(BaseModel):
    date: date
    name: str = Field(min_length=1, max_length=100)


class AdminHolidayUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None


class AdminHolidaySyncResponse(BaseModel):
    year: int
    added: int
    updated: int
    removed: int
