from datetime import datetime, timezone
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.security import OAuth2PasswordBearer
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from database import get_db
from models import AiErrorReport, AiGuide, AiGuideMiss, AiMonthlyUsage, User
from schemas.admin_v2 import (
    AdminAiErrorReportResponse,
    AdminAiErrorReportUpdatePayload,
    AdminAiGuideMissResponse,
    AdminAiGuidePayload,
    AdminAiGuideResponse,
    AdminAiHandlingCounts,
    AdminAiModelUsage,
    AdminAiUsageResponse,
    AdminAppSettingsResponse,
    AdminAppSettingsUpdateRequest,
    AdminEmergencyNoticePayload,
    AdminEmergencyNoticeResponse,
    AdminLoginRequest,
    AdminLogoutResponse,
    AdminNoticeImageResponse,
    AdminNoticePayload,
    AdminNoticeResponse,
    AdminSessionResponse,
    AdminSessionUser,
    AdminShuttleStationPayload,
    AdminShuttleStationResponse,
    AdminTaxiLocationPayload,
    AdminTaxiLocationResponse,
    AdminTaxiPartyCancelRequest,
    AdminTaxiPartyListResponse,
    AdminTaxiReportDetailResponse,
    AdminTaxiReportListResponse,
    AdminTaxiReportUpdateRequest,
    AdminTaxiSanctionCreateRequest,
    AdminTaxiSanctionListResponse,
    AdminTaxiSanctionResponse,
    AdminTaxiSanctionRevokeRequest,
    AdminShuttleTimetableSection,
)
from services.admin_taxi import (
    create_admin_taxi_location,
    delete_admin_taxi_location,
    list_admin_taxi_locations,
    list_admin_taxi_parties,
    update_admin_taxi_location,
)
from services.admin_taxi_report import (
    get_admin_taxi_report,
    list_admin_taxi_reports,
    list_admin_taxi_sanctions,
    serialize_admin_sanctions,
    update_admin_taxi_report,
)
from services.taxi_sanction import issue_sanction, revoke_sanction
from services.ai_decision import DECISION_MODEL
from services.ai_guard import estimate_cost_krw, estimate_decision_cost_krw
from services.ai_question_stats import read_monthly_details
from services.admin_auth import (
    AUTH_REQUIRED_MESSAGE,
    AdminAuthError,
    authenticate_admin_credentials,
    clear_admin_session,
    clear_login_failures,
    ensure_login_allowed,
    login_admin_session,
    record_login_failure,
    resolve_admin_user,
)
from services.admin_emergency_notice import (
    create_admin_emergency_notice,
    delete_admin_emergency_notice,
    list_admin_emergency_notices,
    serialize_emergency_notice,
    update_admin_emergency_notice,
)
from services.admin_notice import (
    create_admin_notice,
    delete_admin_notice,
    list_admin_notices,
    serialize_notice,
    update_admin_notice,
)
from services.notice_image import (
    MAX_UPLOAD_REQUEST_BYTES,
    TOO_LARGE_MESSAGE,
    NoticeImageError,
    cleanup_unused_notice_images,
    handle_notice_image_upload,
)
from services.supabase_storage import StorageError
from services.admin_shuttle_station import (
    SHUTTLE_STATION_NOT_FOUND_MESSAGE,
    create_admin_shuttle_station,
    delete_admin_shuttle_station,
    list_admin_shuttle_stations,
    serialize_shuttle_station,
    update_admin_shuttle_station,
)
from services.shuttle_timetable import build_admin_shuttle_timetable
from utils.redis_client import delete_pattern
from services.app_settings import (
    get_ai_app_check_mode,
    get_ai_daily_device_limit,
    get_ai_monthly_budget_krw,
    get_shuttle_delay_min_reporters,
    get_shuttle_skip_prone_stops,
    get_taxi_setting_updated_at,
    is_ai_enabled,
    is_shuttle_delay_enabled,
    is_taxi_enabled,
    is_weather_enabled,
    set_ai_app_check_mode,
    set_ai_daily_device_limit,
    set_ai_enabled,
    set_ai_monthly_budget_krw,
    set_shuttle_delay_enabled,
    set_shuttle_delay_min_reporters,
    set_shuttle_skip_prone_stops,
    set_taxi_enabled,
    set_weather_enabled,
)
from services.weather_kma import KST
from datetime import datetime
from services.shuttle_delay import invalidate_shuttle_delay_cache
from services.taxi import TaxiServiceError, cancel_party
from utils.taxi_realtime import publish_message, publish_party_updated


router = APIRouter(prefix="/api/admin-v2", tags=["Admin V2"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/admin-v2/auth/login", auto_error=False)


def serialize_session_user(user: User) -> AdminSessionUser:
    return AdminSessionUser(id=user.id, email=user.email, is_admin=bool(user.is_admin))


def invalidate_shuttle_station_cache() -> None:
    delete_pattern("stations:*")
    delete_pattern("station_schedules:*")
    delete_pattern("schedule_stops:*")
    delete_pattern("station_route_memberships:*")
    delete_pattern("route_stations:*")
    delete_pattern("shuttle_journey_destinations:*")
    delete_pattern("shuttle_journeys:*")


async def get_admin_api_user(
    request: Request,
    db: Session = Depends(get_db),
    token: str | None = Depends(oauth2_scheme),
) -> User:
    user = resolve_admin_user(request, db, token)
    if user:
        return user
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=AUTH_REQUIRED_MESSAGE)


@router.post("/auth/login", response_model=AdminSessionResponse)
async def login_admin_v2(
    payload: AdminLoginRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    try:
        ensure_login_allowed(request)
        user = authenticate_admin_credentials(db, payload.email, payload.password)
    except AdminAuthError as exc:
        if exc.status_code != status.HTTP_429_TOO_MANY_REQUESTS:
            record_login_failure(request)
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    clear_login_failures(request)
    login_admin_session(request, user)
    return AdminSessionResponse(authenticated=True, user=serialize_session_user(user))


@router.post("/auth/logout", response_model=AdminLogoutResponse)
async def logout_admin_v2(request: Request):
    clear_admin_session(request)
    return AdminLogoutResponse(success=True)


@router.get("/auth/session", response_model=AdminSessionResponse)
async def get_admin_v2_session(current_admin: User = Depends(get_admin_api_user)):
    return AdminSessionResponse(authenticated=True, user=serialize_session_user(current_admin))


@router.get("/notices", response_model=list[AdminNoticeResponse])
async def get_admin_v2_notices(
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return [serialize_notice(notice) for notice in list_admin_notices(db)]


@router.post("/notices", response_model=AdminNoticeResponse, status_code=status.HTTP_201_CREATED)
async def create_admin_v2_notice(
    payload: AdminNoticePayload,
    background_tasks: BackgroundTasks,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    notice = create_admin_notice(
        db,
        title=payload.title,
        content=payload.content,
        notice_type=payload.notice_type,
        is_pinned=payload.is_pinned,
    )
    background_tasks.add_task(cleanup_unused_notice_images)
    return serialize_notice(notice)


@router.put("/notices/{notice_id}", response_model=AdminNoticeResponse)
async def update_admin_v2_notice(
    notice_id: int,
    payload: AdminNoticePayload,
    background_tasks: BackgroundTasks,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    notice = update_admin_notice(
        db,
        notice_id=notice_id,
        title=payload.title,
        content=payload.content,
        notice_type=payload.notice_type,
        is_pinned=payload.is_pinned,
    )
    if not notice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="공지사항을 찾을 수 없습니다.")
    background_tasks.add_task(cleanup_unused_notice_images)
    return serialize_notice(notice)


@router.delete("/notices/{notice_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_v2_notice(
    notice_id: int,
    background_tasks: BackgroundTasks,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    if not delete_admin_notice(db, notice_id=notice_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="공지사항을 찾을 수 없습니다.")
    background_tasks.add_task(cleanup_unused_notice_images)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/notice-images",
    response_model=AdminNoticeImageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_admin_v2_notice_image(
    request: Request,
    current_admin: User = Depends(get_admin_api_user),
):
    """편집기에서 고른 이미지를 notice-images 버킷에 올리고 공개 URL을 돌려준다.

    요청 본문: multipart/form-data, `kind`(notice|emergency)와 `file`.
    File()/Form() 파라미터로 받으면 FastAPI가 인증보다 먼저 본문을 읽어 임시 파일에 쓰므로,
    인증을 통과한 뒤에 직접 읽는다.
    """
    del current_admin
    content_length = request.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > MAX_UPLOAD_REQUEST_BYTES:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=TOO_LARGE_MESSAGE)

    form = await request.form(max_files=1, max_fields=1, max_part_size=1024)
    try:
        uploaded = await run_in_threadpool(handle_notice_image_upload, form.get("kind"), form.get("file"))
    except NoticeImageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="이미지를 저장소에 올리지 못했습니다.",
        ) from exc
    finally:
        await form.close()
    return AdminNoticeImageResponse(**uploaded)


@router.get("/emergency-notices", response_model=list[AdminEmergencyNoticeResponse])
async def get_admin_v2_emergency_notices(
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return [
        serialize_emergency_notice(notice)
        for notice in list_admin_emergency_notices(db)
    ]


@router.post(
    "/emergency-notices",
    response_model=AdminEmergencyNoticeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_admin_v2_emergency_notice(
    payload: AdminEmergencyNoticePayload,
    background_tasks: BackgroundTasks,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    notice = create_admin_emergency_notice(
        db,
        category=payload.category,
        title=payload.title,
        content=payload.content,
        created_at=payload.created_at,
        end_at=payload.end_at,
    )
    background_tasks.add_task(cleanup_unused_notice_images)
    return serialize_emergency_notice(notice)


@router.put("/emergency-notices/{notice_id}", response_model=AdminEmergencyNoticeResponse)
async def update_admin_v2_emergency_notice(
    notice_id: int,
    payload: AdminEmergencyNoticePayload,
    background_tasks: BackgroundTasks,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    notice = update_admin_emergency_notice(
        db,
        notice_id=notice_id,
        category=payload.category,
        title=payload.title,
        content=payload.content,
        created_at=payload.created_at,
        end_at=payload.end_at,
    )
    background_tasks.add_task(cleanup_unused_notice_images)
    return serialize_emergency_notice(notice)


@router.delete("/emergency-notices/{notice_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_v2_emergency_notice(
    notice_id: int,
    background_tasks: BackgroundTasks,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    if not delete_admin_emergency_notice(db, notice_id=notice_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="긴급공지 정보를 찾을 수 없습니다.",
        )
    background_tasks.add_task(cleanup_unused_notice_images)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/shuttle-stations", response_model=list[AdminShuttleStationResponse])
async def get_admin_v2_shuttle_stations(
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return [
        serialize_shuttle_station(station)
        for station in list_admin_shuttle_stations(db)
    ]


@router.get(
    "/shuttle-timetable",
    response_model=list[AdminShuttleTimetableSection],
)
async def get_admin_v2_shuttle_timetable(
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return build_admin_shuttle_timetable(db)


@router.post(
    "/shuttle-stations",
    response_model=AdminShuttleStationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_admin_v2_shuttle_station(
    payload: AdminShuttleStationPayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    station = create_admin_shuttle_station(
        db,
        name=payload.name,
        latitude=payload.latitude,
        longitude=payload.longitude,
        description=payload.description,
        image_url=payload.image_url,
        is_active=payload.is_active,
    )
    invalidate_shuttle_station_cache()
    return serialize_shuttle_station(station)


@router.put("/shuttle-stations/{station_id}", response_model=AdminShuttleStationResponse)
async def update_admin_v2_shuttle_station(
    station_id: int,
    payload: AdminShuttleStationPayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    station = update_admin_shuttle_station(
        db,
        station_id=station_id,
        name=payload.name,
        latitude=payload.latitude,
        longitude=payload.longitude,
        description=payload.description,
        image_url=payload.image_url,
        is_active=payload.is_active,
    )
    if station is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=SHUTTLE_STATION_NOT_FOUND_MESSAGE,
        )
    invalidate_shuttle_station_cache()
    return serialize_shuttle_station(station)


@router.delete("/shuttle-stations/{station_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_v2_shuttle_station(
    station_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    if not delete_admin_shuttle_station(db, station_id=station_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=SHUTTLE_STATION_NOT_FOUND_MESSAGE,
        )
    invalidate_shuttle_station_cache()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def serialize_app_settings(db: Session) -> AdminAppSettingsResponse:
    return AdminAppSettingsResponse(
        taxi_enabled=is_taxi_enabled(db),
        taxi_updated_at=get_taxi_setting_updated_at(db),
        shuttle_delay_report_enabled=is_shuttle_delay_enabled(db),
        shuttle_delay_min_reporters=get_shuttle_delay_min_reporters(db),
        shuttle_skip_prone_stops=get_shuttle_skip_prone_stops(db),
        weather_enabled=is_weather_enabled(db),
        ai_enabled=is_ai_enabled(db),
        ai_monthly_budget_krw=get_ai_monthly_budget_krw(db),
        ai_daily_device_limit=get_ai_daily_device_limit(db),
        ai_app_check_mode=get_ai_app_check_mode(db),
    )


@router.get("/app-settings", response_model=AdminAppSettingsResponse)
def get_admin_app_settings(
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return serialize_app_settings(db)


@router.put("/app-settings", response_model=AdminAppSettingsResponse)
def update_admin_app_settings(
    payload: AdminAppSettingsUpdateRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    if payload.taxi_enabled is not None:
        set_taxi_enabled(db, payload.taxi_enabled, admin_id=current_admin.id)
    if payload.shuttle_delay_report_enabled is not None:
        set_shuttle_delay_enabled(db, payload.shuttle_delay_report_enabled, admin_id=current_admin.id)
    if payload.shuttle_delay_min_reporters is not None:
        set_shuttle_delay_min_reporters(db, payload.shuttle_delay_min_reporters, admin_id=current_admin.id)
    if payload.shuttle_skip_prone_stops is not None:
        set_shuttle_skip_prone_stops(
            db,
            [stop.model_dump() for stop in payload.shuttle_skip_prone_stops],
            admin_id=current_admin.id,
        )
    if payload.weather_enabled is not None:
        set_weather_enabled(db, payload.weather_enabled, admin_id=current_admin.id)
    if payload.ai_enabled is not None:
        set_ai_enabled(db, payload.ai_enabled, admin_id=current_admin.id)
    if payload.ai_monthly_budget_krw is not None:
        set_ai_monthly_budget_krw(db, payload.ai_monthly_budget_krw, admin_id=current_admin.id)
    if payload.ai_daily_device_limit is not None:
        set_ai_daily_device_limit(db, payload.ai_daily_device_limit, admin_id=current_admin.id)
    if payload.ai_app_check_mode is not None:
        set_ai_app_check_mode(db, payload.ai_app_check_mode, admin_id=current_admin.id)
    # 셔틀 지연 계산 결과는 설정에 따라 달라지므로 캐시를 비운다.
    invalidate_shuttle_delay_cache()
    return serialize_app_settings(db)


@router.get("/ai/usage", response_model=AdminAiUsageResponse)
def get_admin_ai_usage(
    year_month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    target_month = year_month or datetime.now(KST).strftime("%Y-%m")
    budget = get_ai_monthly_budget_krw(db)
    row = db.get(AiMonthlyUsage, target_month)
    cost = 0 if row is None else int(row.estimated_cost_krw or 0)
    details = read_monthly_details(target_month)
    return AdminAiUsageResponse(
        year_month=target_month,
        request_count=0 if row is None else int(row.request_count or 0),
        cache_hit_count=0 if row is None else int(row.cache_hit_count or 0),
        input_tokens=0 if row is None else int(row.input_tokens or 0),
        cached_input_tokens=0 if row is None else int(row.cached_input_tokens or 0),
        output_tokens=0 if row is None else int(row.output_tokens or 0),
        estimated_cost_krw=cost,
        monthly_budget_krw=budget,
        remaining_budget_krw=max(0, budget - cost),
        ai_enabled=is_ai_enabled(db),
        ai_app_check_mode=get_ai_app_check_mode(db),
        updated_at=None if row is None else row.updated_at,
        models=None if details is None else [_serialize_ai_model_usage(*item) for item in sorted(details[0].items())],
        handling=None if details is None else AdminAiHandlingCounts(**details[1]),
    )


def _serialize_ai_model_usage(model: str, amounts: dict[str, int]) -> AdminAiModelUsage:
    tokens = {name: amounts.get(name, 0) for name in ("input", "cached", "output")}
    if model == DECISION_MODEL:
        cost = estimate_decision_cost_krw(tokens["input"])
    else:
        cost = estimate_cost_krw(
            input_tokens=tokens["input"], cached_input_tokens=tokens["cached"], output_tokens=tokens["output"]
        )
    return AdminAiModelUsage(
        model=model,
        question_count=amounts.get("questions", 0),
        input_tokens=tokens["input"],
        cached_input_tokens=tokens["cached"],
        output_tokens=tokens["output"],
        estimated_cost_krw=round(cost, 2),
    )


def raise_taxi_admin_error(exc: TaxiServiceError) -> None:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": exc.message},
    ) from exc


@router.get("/taxi-locations", response_model=list[AdminTaxiLocationResponse])
async def get_admin_taxi_locations(
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    return list_admin_taxi_locations(db)


@router.post(
    "/taxi-locations",
    response_model=AdminTaxiLocationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_admin_taxi_location_endpoint(
    payload: AdminTaxiLocationPayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        return create_admin_taxi_location(db, **payload.model_dump())
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.put("/taxi-locations/{location_id}", response_model=AdminTaxiLocationResponse)
async def update_admin_taxi_location_endpoint(
    location_id: int,
    payload: AdminTaxiLocationPayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        return update_admin_taxi_location(db, location_id, **payload.model_dump())
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.delete("/taxi-locations/{location_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_taxi_location_endpoint(
    location_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        delete_admin_taxi_location(db, location_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.get("/taxi-parties", response_model=AdminTaxiPartyListResponse)
async def get_admin_taxi_parties(
    status_filter: str | None = Query(
        default=None,
        pattern="^(recruiting|full|closed|ended|cancelled)$",
    ),
    departure_location_id: int | None = None,
    destination_location_id: int | None = None,
    cursor: str | None = None,
    limit: int = 50,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit은 1 이상 100 이하여야 합니다.")
    try:
        items, next_cursor = list_admin_taxi_parties(
            db,
            status_filter=status_filter,
            departure_location_id=departure_location_id,
            destination_location_id=destination_location_id,
            cursor=cursor,
            limit=limit,
        )
        return AdminTaxiPartyListResponse(items=items, next_cursor=next_cursor)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.post("/taxi-parties/{party_id}/cancel")
async def cancel_admin_taxi_party(
    party_id: UUID,
    payload: AdminTaxiPartyCancelRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        message = cancel_party(
            db,
            party_id,
            user_id=None,
            reason=payload.reason,
            admin_id=current_admin.id,
        )
        if message is not None:
            await publish_message(db, message)
        await publish_party_updated(db, party_id)
        return {"success": True}
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.get("/taxi-reports", response_model=AdminTaxiReportListResponse)
def get_admin_taxi_reports(
    status_filter: str | None = Query(default=None, alias="status", pattern="^(pending|resolved|dismissed)$"),
    target: str | None = Query(default=None, pattern="^[0-9a-f]{6}$"),
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        items, next_cursor = list_admin_taxi_reports(
            db,
            status_filter=status_filter,
            target_key=target,
            cursor=cursor,
            limit=limit,
        )
        return AdminTaxiReportListResponse(items=items, next_cursor=next_cursor)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.get("/taxi-reports/{report_id}", response_model=AdminTaxiReportDetailResponse)
def get_admin_taxi_report_detail(
    report_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        return get_admin_taxi_report(db, report_id)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.patch("/taxi-reports/{report_id}", response_model=AdminTaxiReportDetailResponse)
def update_admin_taxi_report_status(
    report_id: int,
    payload: AdminTaxiReportUpdateRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        return update_admin_taxi_report(db, report_id, payload, admin_id=current_admin.id)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.post("/taxi-reports/{report_id}/sanction", response_model=AdminTaxiReportDetailResponse)
def create_admin_taxi_sanction(
    report_id: int,
    payload: AdminTaxiSanctionCreateRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    # 관리자는 user_id를 모르므로 신고를 통해 대상을 지정한다.
    try:
        issue_sanction(
            db,
            report_id,
            level=payload.level,
            reason=payload.reason,
            admin_note=payload.admin_note,
            resolve_pending_reports=payload.resolve_pending_reports,
            admin_id=current_admin.id,
        )
        return get_admin_taxi_report(db, report_id)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.get("/taxi-sanctions", response_model=AdminTaxiSanctionListResponse)
def get_admin_taxi_sanctions(
    active: bool = False,
    target: str | None = Query(default=None, pattern="^[0-9a-f]{6}$"),
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    try:
        items, next_cursor = list_admin_taxi_sanctions(
            db,
            active_only=active,
            target_key=target,
            cursor=cursor,
            limit=limit,
        )
        return AdminTaxiSanctionListResponse(items=items, next_cursor=next_cursor)
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


@router.post("/taxi-sanctions/{sanction_id}/revoke", response_model=AdminTaxiSanctionResponse)
def revoke_admin_taxi_sanction(
    sanction_id: int,
    payload: AdminTaxiSanctionRevokeRequest,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    try:
        sanction = revoke_sanction(db, sanction_id, reason=payload.reason, admin_id=current_admin.id)
        return serialize_admin_sanctions(db, [sanction])[0]
    except TaxiServiceError as exc:
        raise_taxi_admin_error(exc)


def _serialize_admin_ai_guide(row: AiGuide) -> AdminAiGuideResponse:
    return AdminAiGuideResponse(
        id=row.id,
        category=row.category,
        title=row.title,
        keywords=list(row.keywords or []),
        content=row.content or "",
        is_active=bool(row.is_active),
        sort_order=int(row.sort_order or 0),
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/ai/guides", response_model=list[AdminAiGuideResponse])
def list_admin_ai_guides(
    category: str | None = Query(default=None),
    q: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    query = db.query(AiGuide)
    if category and category != "all":
        query = query.filter(AiGuide.category == category)
    if is_active is not None:
        query = query.filter(AiGuide.is_active.is_(is_active))
    rows = query.order_by(AiGuide.sort_order.asc(), AiGuide.id.asc()).all()
    if q and q.strip():
        needle = q.strip().lower()
        rows = [
            r
            for r in rows
            if needle in (r.title or "").lower()
            or needle in (r.content or "").lower()
            or any(needle in str(k).lower() for k in (r.keywords or []))
        ]
    return [_serialize_admin_ai_guide(r) for r in rows]


@router.post("/ai/guides", response_model=AdminAiGuideResponse, status_code=status.HTTP_201_CREATED)
def create_admin_ai_guide(
    payload: AdminAiGuidePayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    effective_active = payload.is_active if payload.content else False
    row = AiGuide(
        category=payload.category,
        title=payload.title,
        keywords=payload.keywords,
        content=payload.content,
        is_active=effective_active,
        sort_order=payload.sort_order,
        valid_from=payload.valid_from,
        valid_until=payload.valid_until,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _serialize_admin_ai_guide(row)


@router.put("/ai/guides/{guide_id}", response_model=AdminAiGuideResponse)
def update_admin_ai_guide(
    guide_id: int,
    payload: AdminAiGuidePayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    row = db.get(AiGuide, guide_id)
    if row is None:
        raise HTTPException(status_code=404, detail="안내 항목을 찾을 수 없습니다.")
    row.category = payload.category
    row.title = payload.title
    row.keywords = payload.keywords
    row.content = payload.content
    row.is_active = payload.is_active if payload.content else False
    row.sort_order = payload.sort_order
    row.valid_from = payload.valid_from
    row.valid_until = payload.valid_until
    db.commit()
    db.refresh(row)
    return _serialize_admin_ai_guide(row)


@router.delete("/ai/guides/{guide_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_admin_ai_guide(
    guide_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    row = db.get(AiGuide, guide_id)
    if row is None:
        raise HTTPException(status_code=404, detail="안내 항목을 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/ai/guide-misses", response_model=list[AdminAiGuideMissResponse])
def list_admin_ai_guide_misses(
    limit: int = Query(default=50, ge=1, le=200),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    """등록된 안내가 없어 답하지 못한 검색어를 많이 나온 순서로 반환한다."""
    del current_admin
    rows = (
        db.query(AiGuideMiss)
        .order_by(AiGuideMiss.count.desc(), AiGuideMiss.last_seen_at.desc())
        .limit(limit)
        .all()
    )
    return [AdminAiGuideMissResponse.model_validate(r, from_attributes=True) for r in rows]


@router.delete("/ai/guide-misses/{miss_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_admin_ai_guide_miss(
    miss_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    row = db.get(AiGuideMiss, miss_id)
    if row is None:
        raise HTTPException(status_code=404, detail="검색어를 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _serialize_admin_ai_error_report(row: AiErrorReport) -> AdminAiErrorReportResponse:
    return AdminAiErrorReportResponse(
        id=row.id,
        reason=row.reason,
        comment=row.comment,
        user_message=row.user_message,
        ai_answer=row.ai_answer,
        history=list(row.history or []),
        steps=list(row.steps or []),
        cards=list(row.cards or []),
        campus=row.campus,
        app_version=row.app_version,
        platform=row.platform,
        status=row.status or "open",
        admin_note=row.admin_note,
        created_at=row.created_at,
        reviewed_at=row.reviewed_at,
    )


@router.get("/ai/reports", response_model=list[AdminAiErrorReportResponse])
def list_admin_ai_error_reports(
    report_status: str | None = Query(default=None, alias="status"),
    reason: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    """사용자 동의로 제보된 AI 대화 오류 목록을 최신순으로 반환한다."""
    del current_admin
    query = db.query(AiErrorReport)
    if report_status and report_status != "all":
        query = query.filter(AiErrorReport.status == report_status)
    if reason and reason != "all":
        query = query.filter(AiErrorReport.reason == reason)
    rows = (
        query.order_by(AiErrorReport.created_at.desc(), AiErrorReport.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [_serialize_admin_ai_error_report(r) for r in rows]


@router.get("/ai/reports/{report_id}", response_model=AdminAiErrorReportResponse)
def get_admin_ai_error_report(
    report_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    row = db.get(AiErrorReport, report_id)
    if row is None:
        raise HTTPException(status_code=404, detail="오류 제보를 찾을 수 없습니다.")
    return _serialize_admin_ai_error_report(row)


@router.patch("/ai/reports/{report_id}", response_model=AdminAiErrorReportResponse)
def update_admin_ai_error_report(
    report_id: int,
    payload: AdminAiErrorReportUpdatePayload,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    row = db.get(AiErrorReport, report_id)
    if row is None:
        raise HTTPException(status_code=404, detail="오류 제보를 찾을 수 없습니다.")
    if payload.status is not None:
        row.status = payload.status
        row.reviewed_at = datetime.now(timezone.utc) if payload.status != "open" else None
    if "admin_note" in payload.model_fields_set:
        row.admin_note = payload.admin_note
    db.commit()
    db.refresh(row)
    return _serialize_admin_ai_error_report(row)


@router.delete("/ai/reports/{report_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_admin_ai_error_report(
    report_id: int,
    current_admin: User = Depends(get_admin_api_user),
    db: Session = Depends(get_db),
):
    del current_admin
    row = db.get(AiErrorReport, report_id)
    if row is None:
        raise HTTPException(status_code=404, detail="오류 제보를 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
