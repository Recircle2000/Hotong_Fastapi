from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_db
from models import User
from models.holiday import Holiday
from routers.admin_v2 import get_admin_api_user
from routers.shuttle import resolve_schedule_type
from schemas.holiday import (
    AdminHolidayCreateRequest,
    AdminHolidayItem,
    AdminHolidaySyncResponse,
    AdminHolidayUpdateRequest,
)
from services.holiday import (
    SOURCE_KASI,
    SOURCE_MANUAL,
    HolidaySyncError,
    invalidate_holiday_caches,
    sync_holidays,
)


router = APIRouter(prefix="/api/admin-v2/holidays", tags=["Admin V2 Holiday"])


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _to_item(db: Session, holiday: Holiday) -> AdminHolidayItem:
    schedule_type = schedule_type_name = None
    try:
        schedule_type, schedule_type_name = resolve_schedule_type(db, holiday.holiday_date)
    except HTTPException:
        # 적용할 일정 유형이 꺼져 있으면 비워 두고 목록은 그대로 보여 준다.
        pass
    return AdminHolidayItem(
        id=holiday.id,
        date=holiday.holiday_date,
        name=holiday.name,
        source=holiday.source,
        is_active=holiday.is_active,
        schedule_type=schedule_type,
        schedule_type_name=schedule_type_name,
    )


def _get_holiday(db: Session, holiday_id: int) -> Holiday:
    holiday = db.get(Holiday, holiday_id)
    if holiday is None:
        raise _error(404, "HOLIDAY_NOT_FOUND", "공휴일을 찾을 수 없습니다.")
    return holiday


@router.get("", response_model=list[AdminHolidayItem])
def list_admin_holidays(
    year: int = Query(..., ge=2000, le=2100),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    holidays = (
        db.query(Holiday)
        .filter(Holiday.holiday_date >= date(year, 1, 1), Holiday.holiday_date <= date(year, 12, 31))
        .order_by(Holiday.holiday_date)
        .all()
    )
    return [_to_item(db, holiday) for holiday in holidays]


@router.post("", response_model=AdminHolidayItem, status_code=201)
def create_admin_holiday(
    payload: AdminHolidayCreateRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    holiday = Holiday(holiday_date=payload.date, name=payload.name.strip(), source=SOURCE_MANUAL, is_active=True)
    db.add(holiday)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _error(409, "HOLIDAY_EXISTS", "이미 등록된 날짜입니다. 목록에서 켜거나 이름을 바꿔 주세요.") from None
    db.refresh(holiday)
    invalidate_holiday_caches()
    return _to_item(db, holiday)


@router.patch("/{holiday_id}", response_model=AdminHolidayItem)
def update_admin_holiday(
    holiday_id: int,
    payload: AdminHolidayUpdateRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    holiday = _get_holiday(db, holiday_id)
    if payload.name is not None:
        if holiday.source == SOURCE_KASI:
            raise _error(409, "HOLIDAY_NAME_SYNCED", "API에서 받은 공휴일의 이름은 동기화 때 다시 덮어씁니다.")
        holiday.name = payload.name.strip()
    if payload.is_active is not None:
        holiday.is_active = payload.is_active
    db.commit()
    db.refresh(holiday)
    invalidate_holiday_caches()
    return _to_item(db, holiday)


@router.delete("/{holiday_id}", status_code=204)
def delete_admin_holiday(
    holiday_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    holiday = _get_holiday(db, holiday_id)
    if holiday.source == SOURCE_KASI:
        raise _error(409, "HOLIDAY_SYNCED", "API에서 받은 공휴일은 지워도 동기화 때 다시 생깁니다. 대신 꺼 주세요.")
    db.delete(holiday)
    db.commit()
    invalidate_holiday_caches()
    return Response(status_code=204)


@router.post("/sync", response_model=AdminHolidaySyncResponse)
def sync_admin_holidays(
    year: int = Query(..., ge=2000, le=2100),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        summary = sync_holidays(db, [year])
    except HolidaySyncError as exc:
        db.rollback()
        raise _error(502, "HOLIDAY_SYNC_FAILED", str(exc)) from None
    return AdminHolidaySyncResponse(year=year, **summary[year])
