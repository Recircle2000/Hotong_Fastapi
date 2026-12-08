from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from database import get_db
from models import User
from routers.admin_v2 import get_admin_api_user
from schemas.shuttle_delay import (
    AdminShuttleDelayReportListResponse,
    AdminShuttleDelayReportUpdateRequest,
    AdminShuttleDeviceBlockRequest,
    AdminShuttleRunItem,
    AdminShuttleRunOverrideRequest,
)
from services.shuttle_delay import (
    ShuttleDelayError,
    list_admin_reports,
    list_admin_runs,
    set_device_blocked,
    set_report_hidden,
    set_run_override,
)


router = APIRouter(prefix="/api/admin-v2/shuttle-delays", tags=["Admin V2 Shuttle Delay"])


def _raise(exc: ShuttleDelayError) -> None:
    raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc


@router.get("/runs", response_model=list[AdminShuttleRunItem])
def get_admin_shuttle_runs(
    service_date: date = Query(..., alias="date"),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return list_admin_runs(db, service_date=service_date)


@router.put("/runs/{schedule_id}/override", response_model=list[AdminShuttleRunItem])
def put_admin_shuttle_run_override(
    schedule_id: int,
    payload: AdminShuttleRunOverrideRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        set_run_override(
            db,
            schedule_id=schedule_id,
            service_date=payload.date,
            status=payload.status,
            note=payload.note,
            admin_id=current_admin.id,
        )
    except ShuttleDelayError as exc:
        _raise(exc)
    return list_admin_runs(db, service_date=payload.date)


@router.get("/reports", response_model=AdminShuttleDelayReportListResponse)
def get_admin_shuttle_delay_reports(
    service_date: date = Query(..., alias="date"),
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        items, next_cursor = list_admin_reports(db, service_date=service_date, cursor=cursor, limit=limit)
    except ShuttleDelayError as exc:
        _raise(exc)
    return {"items": items, "next_cursor": next_cursor}


@router.patch("/reports/{report_id}", status_code=204)
def patch_admin_shuttle_delay_report(
    report_id: int,
    payload: AdminShuttleDelayReportUpdateRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        set_report_hidden(db, report_id, payload.is_hidden, admin_id=current_admin.id)
    except ShuttleDelayError as exc:
        _raise(exc)


@router.post("/devices/{device_id}/block", status_code=204)
def block_admin_shuttle_device(
    device_id: int,
    payload: AdminShuttleDeviceBlockRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        set_device_blocked(db, device_id, True, admin_id=current_admin.id, reason=payload.reason)
    except ShuttleDelayError as exc:
        _raise(exc)


@router.post("/devices/{device_id}/unblock", status_code=204)
def unblock_admin_shuttle_device(
    device_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        set_device_blocked(db, device_id, False, admin_id=current_admin.id)
    except ShuttleDelayError as exc:
        _raise(exc)
