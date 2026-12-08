"""셔틀 지연 제보 접수·조회·관리.

제보는 로그인 없이 익명 기기 ID로 받는다. 위치는 앱이 기기 안에서만 확인하고 서버에는 보내지 않는다.
회차 매칭과 지연 계산은 services.shuttle_delay_matching의 순수 함수가 맡는다.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time as time_module
import uuid
from collections import OrderedDict, defaultdict, deque
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import ShuttleDelayReport, ShuttleReportDevice, ShuttleRunOverride
from models.shuttle import Schedule, ScheduleStop, ShuttleRoute, ShuttleStation
from services.app_settings import (
    get_shuttle_delay_min_reporters,
    get_shuttle_skip_prone_stops,
    is_shuttle_delay_enabled,
)
from services.shuttle_delay_matching import (
    ARRIVED,
    NOT_YET,
    PASSED_BY,
    RIDING,
    WAITING,
    Observation,
    ReportMatch,
    RouteDelayResult,
    Run,
    RunStop,
    SkipProneStop,
    compute_route_delays,
    is_public_item,
)
from utils.redis_client import delete_pattern, get_cache, set_cache


logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")

# 응답 모양이 바뀌면 버전을 올려 예전 캐시를 읽지 않게 한다.
DELAYS_CACHE_KEY_PREFIX = "shuttle_delays:v3"
DELAYS_CACHE_TTL_SECONDS = 30
LOCAL_CACHE_TTL_SECONDS = 10.0

DEVICE_RATE_LIMIT = 6
IP_RATE_LIMIT = 300
RATE_LIMIT_WINDOW_SECONDS = 600
_MAX_TRACKED_KEYS = 20000

ARRIVED_WINDOW_BEFORE = timedelta(minutes=60)
ARRIVED_WINDOW_AFTER = timedelta(minutes=10)
SKIP_WINDOW_AFTER = timedelta(minutes=30)
# "n분째 안 와요"는 기다리기 시작한 시각 앞 이 시간 안에 예정된 회차가 있어야 받는다.
NOT_YET_LOOKBACK = timedelta(minutes=20)
ARRIVED_DUPLICATE_WINDOW = timedelta(minutes=3)
# 더 오래 기다렸으면 다시 낼 수 있게 짧게 둔다.
NOT_YET_DUPLICATE_WINDOW = timedelta(minutes=5)
PASSED_BY_DUPLICATE_WINDOW = timedelta(minutes=20)
# 앱이 위치 확인·재전송으로 늦게 보내도 이 시간까지는 누른 시각으로 받는다.
MAX_ELAPSED_SECONDS = 600
UNDO_WINDOW = timedelta(minutes=2)
# 앱이 2분 직전에 누른 취소가 네트워크에서 늦게 와도 받는다.
UNDO_GRACE = timedelta(seconds=30)


class ShuttleDelayError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def now_kst() -> datetime:
    return datetime.now(KST)


def _as_kst(value: datetime) -> datetime:
    # SQLite 테스트에서는 tz 정보 없이 돌아오므로 UTC로 본다.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(KST)


def _secret() -> bytes:
    secret = os.getenv("SECRET_KEY") or os.getenv("SESSION_SECRET_KEY") or "hotong-shuttle-delay"
    return secret.encode("utf-8")


def hash_identifier(value: str) -> str:
    return hmac.new(_secret(), value.encode("utf-8"), hashlib.sha256).hexdigest()


# --- 레이트 리밋 -----------------------------------------------------------
# 통신사 CGNAT·캠퍼스 Wi-Fi로 IP를 여럿이 함께 쓰므로 IP 한도는 폭주 방지용으로만 크게 둔다.
# 최근에 쓴 키가 뒤로 가도록 순서를 유지하고, 키가 너무 많아지면 가장 오래 안 쓴 키부터 버린다.
# (기기 ID는 앱이 만드는 값이라 새 ID를 계속 보내면 키가 끝없이 늘 수 있다.)
_rate_buckets: OrderedDict[str, deque[float]] = OrderedDict()


def clear_rate_limits() -> None:
    _rate_buckets.clear()


def _hit(key: str, limit: int, now: float) -> bool:
    bucket = _rate_buckets.get(key)
    if bucket is None:
        bucket = _rate_buckets[key] = deque()
    else:
        _rate_buckets.move_to_end(key)
    while bucket and bucket[0] <= now - RATE_LIMIT_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    while len(_rate_buckets) > _MAX_TRACKED_KEYS:
        _rate_buckets.popitem(last=False)
    return True


def _check_rate_limit(device_hash: str, ip_hash: str | None) -> None:
    now = time_module.monotonic()
    if ip_hash and not _hit(f"ip:{ip_hash}", IP_RATE_LIMIT, now):
        raise ShuttleDelayError(429, "RATE_LIMITED", "제보가 너무 많아요. 잠시 후 다시 시도해 주세요.")
    if not _hit(f"device:{device_hash}", DEVICE_RATE_LIMIT, now):
        raise ShuttleDelayError(429, "RATE_LIMITED", "제보가 너무 많아요. 잠시 후 다시 시도해 주세요.")


# --- 캐시 ------------------------------------------------------------------
_local_cache: dict[str, tuple[Any, float]] = {}


def _cache_key(service_date: date) -> str:
    return f"{DELAYS_CACHE_KEY_PREFIX}:{service_date.isoformat()}"


def invalidate_shuttle_delay_cache(service_date: date | None = None) -> None:
    if service_date is None:
        _local_cache.clear()
        delete_pattern(f"{DELAYS_CACHE_KEY_PREFIX}:*")
        return
    key = _cache_key(service_date)
    _local_cache.pop(key, None)
    delete_pattern(key)


# --- 회차 데이터 -------------------------------------------------------------
def _resolve_schedule_type(db: Session, service_date: date) -> str | None:
    # routers.shuttle이 이 모듈을 import하므로 순환을 피하려고 함수 안에서 가져온다.
    from routers.shuttle import resolve_schedule_type

    try:
        schedule_type, _ = resolve_schedule_type(db, service_date)
    except HTTPException:
        return None
    return schedule_type


def load_runs(
    db: Session,
    service_date: date,
    *,
    route_id: int | None = None,
    route_ids: list[int] | None = None,
) -> dict[int, list[Run]]:
    """그날 운행하는 회차를 노선별로 돌려준다."""
    schedule_type = _resolve_schedule_type(db, service_date)
    if schedule_type is None:
        return {}
    query = (
        db.query(Schedule.id, Schedule.route_id, ScheduleStop.stop_order, ScheduleStop.station_id, ScheduleStop.arrival_time)
        .join(ScheduleStop, ScheduleStop.schedule_id == Schedule.id)
        .filter(Schedule.schedule_type == schedule_type)
    )
    if route_id is not None:
        query = query.filter(Schedule.route_id == route_id)
    if route_ids is not None:
        query = query.filter(Schedule.route_id.in_(route_ids))

    stops: dict[tuple[int, int], list[RunStop]] = defaultdict(list)
    for schedule_id, run_route_id, stop_order, station_id, arrival_time in query.all():
        scheduled = datetime.combine(service_date, arrival_time, KST)
        stops[(run_route_id, schedule_id)].append(RunStop(stop_order, station_id, scheduled))

    runs: dict[int, list[Run]] = defaultdict(list)
    for (run_route_id, schedule_id), items in stops.items():
        items.sort(key=lambda stop: stop.stop_order)
        runs[run_route_id].append(Run(schedule_id=schedule_id, route_id=run_route_id, stops=tuple(items)))
    for items in runs.values():
        items.sort(key=lambda run: run.stops[0].scheduled)
    return runs


def _load_observations(db: Session, service_date: date, *, route_id: int | None = None) -> dict[int, list[Observation]]:
    query = (
        db.query(ShuttleDelayReport)
        .join(ShuttleReportDevice, ShuttleReportDevice.id == ShuttleDelayReport.device_id)
        .filter(
            ShuttleDelayReport.service_date == service_date,
            ShuttleDelayReport.is_hidden.is_(False),
            ShuttleReportDevice.blocked_at.is_(None),
        )
    )
    if route_id is not None:
        query = query.filter(ShuttleDelayReport.route_id == route_id)
    result: dict[int, list[Observation]] = defaultdict(list)
    for report in query.all():
        result[report.route_id].append(_to_observation(report))
    return result


def _to_observation(report: ShuttleDelayReport) -> Observation:
    return Observation(
        report_id=report.id,
        device_id=report.device_id,
        station_id=report.station_id,
        report_type=report.report_type,
        mode=report.mode,
        observed_at=_as_kst(report.observed_at),
        hint_schedule_id=report.hint_schedule_id,
        waited_minutes=report.waited_minutes,
        full=bool(report.is_full),
    )


def _load_overrides(db: Session, service_date: date) -> dict[int, str]:
    rows = db.query(ShuttleRunOverride).filter(ShuttleRunOverride.service_date == service_date).all()
    return {row.schedule_id: row.status for row in rows}


def _skip_prone_entries(db: Session) -> list[tuple[int, SkipProneStop]]:
    """설정의 직행 가능 정류장 중 형식이 맞는 것만 (노선, 정류장·시간대)로 돌려준다."""
    result: list[tuple[int, SkipProneStop]] = []
    for item in get_shuttle_skip_prone_stops(db):
        try:
            result.append(
                (
                    int(item["route_id"]),
                    SkipProneStop(
                        station_id=int(item["station_id"]),
                        start=time.fromisoformat(item["start"]),
                        end=time.fromisoformat(item["end"]),
                    ),
                )
            )
        except (KeyError, TypeError, ValueError):
            logger.warning("Ignoring invalid shuttle skip-prone stop setting: %s", item)
    return result


def _skip_prone_by_route(db: Session) -> dict[int, list[SkipProneStop]]:
    result: dict[int, list[SkipProneStop]] = defaultdict(list)
    for route_id, stop in _skip_prone_entries(db):
        result[route_id].append(stop)
    return result


def _skip_prone_payload(db: Session) -> list[dict]:
    """앱이 탑승 중 바에서 '안 섰어요'를 보여 줄 정류장과 시간대"""
    return [
        {
            "route_id": route_id,
            "station_id": stop.station_id,
            "start": stop.start.strftime("%H:%M"),
            "end": stop.end.strftime("%H:%M"),
        }
        for route_id, stop in _skip_prone_entries(db)
    ]


def compute_delays_for_date(
    db: Session, service_date: date, *, now: datetime | None = None, route_id: int | None = None
) -> dict[int, RouteDelayResult]:
    """노선별 계산 결과. 지난 날짜는 그날 끝 시각을 기준으로 계산한다."""
    now = now or now_kst()
    day_end = datetime.combine(service_date, time(23, 59, 59), KST)
    reference = min(now, day_end)
    runs_by_route = load_runs(db, service_date, route_id=route_id)
    observations = _load_observations(db, service_date, route_id=route_id)
    overrides = _load_overrides(db, service_date)
    skip_prone = _skip_prone_by_route(db)
    min_reporters = get_shuttle_delay_min_reporters(db)

    results: dict[int, RouteDelayResult] = {}
    for rid, runs in runs_by_route.items():
        route_overrides = {
            schedule_id: status
            for schedule_id, status in overrides.items()
            if any(run.schedule_id == schedule_id for run in runs)
        }
        route_observations = observations.get(rid, [])
        if not route_observations and not route_overrides:
            continue
        results[rid] = compute_route_delays(
            runs,
            route_observations,
            now=reference,
            min_reporters=min_reporters,
            overrides=route_overrides,
            skip_prone=skip_prone.get(rid, []),
        )
    return results


_PUBLIC_ITEM_FIELDS = (
    "schedule_id",
    "route_id",
    "status",
    "delay_minutes",
    "as_of",
    "confirmed",
    "reporter_count",
    "stop_delays",
    "cancel_reporter_count",
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize_item(item: dict) -> dict:
    """앱에 보내는 회차 상태. 미도착·직행 같은 내부 값은 빼고 보낸다."""
    data = {field: item.get(field) for field in _PUBLIC_ITEM_FIELDS}
    data["as_of"] = _iso(item.get("as_of"))
    data["stop_delays"] = list(item.get("stop_delays") or [])
    data["cancel_reporter_count"] = item.get("cancel_reporter_count") or 0
    return data


def _serialize_stop(stop: dict) -> dict:
    def times(value: dict | None, *fields: str) -> dict | None:
        if value is None:
            return None
        return {key: (_iso(val) if key in fields else val) for key, val in value.items()}

    return {
        "route_id": stop["route_id"],
        "station_id": stop["station_id"],
        "last_bus": times(stop.get("last_bus"), "at"),
        "passed_estimate": times(stop.get("passed_estimate"), "at", "seen_at"),
        "not_yet": times(stop.get("not_yet"), "since", "as_of"),
        "approaching": times(stop.get("approaching"), "seen_at", "eta"),
        "upstream_not_yet": times(stop.get("upstream_not_yet"), "since", "as_of"),
        "skipped": times(stop.get("skipped"), "at"),
        "skip_possible": bool(stop.get("skip_possible")),
    }


def _override_only_items(db: Session, service_date: date) -> list[dict]:
    rows = (
        db.query(ShuttleRunOverride, Schedule.route_id)
        .join(Schedule, Schedule.id == ShuttleRunOverride.schedule_id)
        .filter(
            ShuttleRunOverride.service_date == service_date,
            ShuttleRunOverride.status == "CANCELLED",
        )
        .all()
    )
    return [
        {
            "schedule_id": row.schedule_id,
            "route_id": route_id,
            "status": "cancelled",
            "delay_minutes": None,
            "as_of": None,
            "confirmed": True,
            "reporter_count": 0,
            "stop_delays": [],
            "cancel_reporter_count": 0,
        }
        for row, route_id in rows
    ]


def _compute_public_payload(db: Session, service_date: date, now: datetime) -> dict:
    if service_date == now.date():
        results = compute_delays_for_date(db, service_date, now=now).values()
        return {
            "items": [_serialize_item(item) for result in results for item in result.items if is_public_item(item)],
            "stops": [_serialize_stop(stop) for result in results for stop in result.stops],
        }
    # 오늘이 아니면 제보는 의미가 없고, 관리자가 미리 지정한 결행만 보여 준다.
    return {"items": _override_only_items(db, service_date), "stops": []}


def _store_local_cache(key: str, payload: dict) -> None:
    now = time_module.monotonic()
    # 날짜는 앱이 마음대로 보낼 수 있으므로 만료된 날짜 키는 쓸 때마다 치운다.
    for stale in [k for k, (_, expires) in _local_cache.items() if expires <= now]:
        _local_cache.pop(stale, None)
    _local_cache[key] = (payload, now + LOCAL_CACHE_TTL_SECONDS)


def get_delays_for_date(db: Session, service_date: date) -> dict:
    """앱이 폴링하는 회차 상태와 정류장 실시간. 기능이 꺼져 있으면 빈 목록."""
    now = now_kst()
    enabled = is_shuttle_delay_enabled(db)
    if not enabled:
        return {
            "date": service_date.isoformat(),
            "enabled": False,
            "server_time": now.isoformat(),
            "items": [],
            "stops": [],
        }

    key = _cache_key(service_date)
    cached = _local_cache.get(key)
    payload: dict | None = None
    if cached is not None and cached[1] > time_module.monotonic():
        payload = cached[0]
    else:
        # 로컬 캐시에서 읽었을 때는 만료 시각을 늘리지 않는다. 늘리면 계속 폴링되는 동안
        # 결행 의심처럼 시간이 지나며 바뀌는 상태가 새로 계산되지 않는다.
        payload = get_cache(key)
        if payload is None:
            payload = _compute_public_payload(db, service_date, now)
            set_cache(key, payload, expire=DELAYS_CACHE_TTL_SECONDS)
        _store_local_cache(key, payload)
    return {
        "date": service_date.isoformat(),
        "enabled": True,
        "server_time": now.isoformat(),
        "items": payload["items"],
        "stops": payload["stops"],
        "skip_prone_stops": _skip_prone_payload(db),
    }


# --- 제보 접수 ---------------------------------------------------------------
def _parse_device_id(raw: str | None) -> str:
    if not raw:
        raise ShuttleDelayError(400, "DEVICE_ID_REQUIRED", "기기 정보를 확인할 수 없어요.")
    try:
        return str(uuid.UUID(raw.strip()))
    except ValueError as exc:
        raise ShuttleDelayError(400, "DEVICE_ID_INVALID", "기기 정보를 확인할 수 없어요.") from exc


def _get_or_create_device(db: Session, device_hash: str) -> ShuttleReportDevice:
    device = db.query(ShuttleReportDevice).filter(ShuttleReportDevice.device_hash == device_hash).first()
    if device is None:
        device = ShuttleReportDevice(device_hash=device_hash)
        db.add(device)
        try:
            db.flush()
        except IntegrityError:
            # 같은 기기의 첫 제보가 동시에 두 번 오면(재전송·두 번 누름) 한쪽이 먼저 만든다.
            # 이 시점까지 세션에는 조회만 있었으므로 되돌리고 만들어진 행을 다시 읽는다.
            db.rollback()
            device = db.query(ShuttleReportDevice).filter(ShuttleReportDevice.device_hash == device_hash).one()
    return device


def _parse_client_report_id(raw: str | None, *, required: bool = False) -> str:
    """앱이 만든 제보 ID. 예전 빌드처럼 없으면 서버가 만든다."""
    if not raw:
        if required:
            raise ShuttleDelayError(404, "REPORT_NOT_FOUND", "취소할 제보를 찾을 수 없어요.")
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(raw.strip()))
    except ValueError as exc:
        if required:
            raise ShuttleDelayError(404, "REPORT_NOT_FOUND", "취소할 제보를 찾을 수 없어요.") from exc
        raise ShuttleDelayError(400, "INVALID_REPORT", "제보 내용을 확인해 주세요.") from exc


def _validate_report_shape(
    *, route_ids: list[int], report_type: str, mode: str, waited_minutes: int | None, full: bool, elapsed_seconds: int
) -> None:
    if report_type not in (ARRIVED, NOT_YET, PASSED_BY) or mode not in (WAITING, RIDING):
        raise ShuttleDelayError(400, "INVALID_REPORT", "제보 내용을 확인해 주세요.")
    if not route_ids:
        raise ShuttleDelayError(400, "INVALID_REPORT", "노선을 골라 주세요.")
    if report_type == PASSED_BY and mode != RIDING:
        raise ShuttleDelayError(400, "INVALID_REPORT", "직행 제보는 버스에 타고 있을 때만 할 수 있어요.")
    if report_type == NOT_YET and mode != WAITING:
        # 버스에 타고 있으면 그 회차는 운행 중이다. 미도착으로 세면 결행 의심이 잘못 뜬다.
        raise ShuttleDelayError(400, "INVALID_REPORT", "아직 안 왔다는 제보는 기다리고 있을 때만 할 수 있어요.")
    # 버스를 봤다는 제보는 그 버스 노선 하나에만 해당한다.
    if report_type != NOT_YET and len(route_ids) != 1:
        raise ShuttleDelayError(400, "INVALID_REPORT", "노선을 하나만 골라 주세요.")
    if waited_minutes is not None and (report_type != NOT_YET or not 0 <= waited_minutes <= 60):
        raise ShuttleDelayError(400, "INVALID_REPORT", "제보 내용을 확인해 주세요.")
    if full and not (report_type == ARRIVED and mode == WAITING):
        raise ShuttleDelayError(400, "INVALID_REPORT", "제보 내용을 확인해 주세요.")
    if elapsed_seconds < 0:
        raise ShuttleDelayError(400, "INVALID_REPORT", "제보 내용을 확인해 주세요.")
    if elapsed_seconds > MAX_ELAPSED_SECONDS:
        raise ShuttleDelayError(400, "REPORT_TOO_OLD", "시간이 많이 지나 제보를 보내지 못했어요.")


def _in_report_window(
    report_type: str, observed: datetime, station_times: list[datetime], waited_minutes: int | None
) -> bool:
    if report_type == NOT_YET:
        # 기다리는 동안이나 그 직전에 예정된 회차가 있어야 "안 왔다"가 뜻이 있다.
        start = observed - timedelta(minutes=waited_minutes or 0) - NOT_YET_LOOKBACK
        return any(start <= scheduled <= observed for scheduled in station_times)
    if report_type == PASSED_BY:
        # 탑승자는 그 정류장에 닿기 전에도 직행을 알린다.
        return any(observed - ARRIVED_WINDOW_BEFORE <= scheduled <= observed + SKIP_WINDOW_AFTER for scheduled in station_times)
    return any(observed - ARRIVED_WINDOW_BEFORE <= scheduled <= observed + ARRIVED_WINDOW_AFTER for scheduled in station_times)


_DUPLICATE_RULES = {
    ARRIVED: ARRIVED_DUPLICATE_WINDOW,
    NOT_YET: NOT_YET_DUPLICATE_WINDOW,
    PASSED_BY: PASSED_BY_DUPLICATE_WINDOW,
}


def _submit_response(client_report_id: str, rows: list[ShuttleDelayReport], now: datetime) -> dict:
    rows = sorted(rows, key=lambda row: row.id)
    return {
        "client_report_id": client_report_id,
        "report_ids": [row.id for row in rows],
        "route_ids": [row.route_id for row in rows],
        "server_time": now.isoformat(),
    }


def submit_report(
    db: Session,
    *,
    route_ids: list[int],
    station_id: int,
    report_type: str,
    mode: str,
    device_id_raw: str | None,
    ip: str | None,
    waited_minutes: int | None = None,
    full: bool = False,
    elapsed_seconds: int = 0,
    client_report_id: str | None = None,
    stop_order_hint: int | None = None,
    hint_schedule_id: int | None = None,
    now: datetime | None = None,
) -> dict:
    """정류장에서 본 사실 하나를 받는다. "안 와요"는 노선 여러 개를 한 번에 받아 노선마다 한 행씩 저장한다."""
    now = now or now_kst()
    if not is_shuttle_delay_enabled(db):
        raise ShuttleDelayError(503, "SHUTTLE_DELAY_DISABLED", "지금은 지연 제보를 받지 않아요.")
    route_ids = list(dict.fromkeys(int(item) for item in route_ids))
    _validate_report_shape(
        route_ids=route_ids,
        report_type=report_type,
        mode=mode,
        waited_minutes=waited_minutes,
        full=full,
        elapsed_seconds=elapsed_seconds,
    )

    device_hash = hash_identifier(_parse_device_id(device_id_raw))
    ip_hash = hash_identifier(ip) if ip else None
    existing_device = db.query(ShuttleReportDevice).filter(ShuttleReportDevice.device_hash == device_hash).first()
    if existing_device is not None and existing_device.blocked_at is not None:
        raise ShuttleDelayError(403, "DEVICE_BLOCKED", "이 기기에서는 제보할 수 없어요.")

    client_id = _parse_client_report_id(client_report_id)
    # 응답을 못 받고 다시 보낸 제보는 레이트 리밋에 세지 않고 처음 결과를 돌려준다.
    if existing_device is not None:
        previous = (
            db.query(ShuttleDelayReport)
            .filter(
                ShuttleDelayReport.device_id == existing_device.id,
                ShuttleDelayReport.client_report_id == client_id,
            )
            .all()
        )
        if previous:
            return _submit_response(client_id, previous, now)
    _check_rate_limit(device_hash, ip_hash)

    # 위치 확인·재전송으로 늦게 왔어도 앱에서 누른 시각을 기준으로 본다.
    observed = now - timedelta(seconds=elapsed_seconds)
    service_date = observed.date()
    runs_by_route = load_runs(db, service_date, route_ids=route_ids)
    eligible: list[int] = []
    on_route = False
    for rid in route_ids:
        station_times = [stop.scheduled for run in runs_by_route.get(rid, []) for stop in run.stops_at(station_id)]
        if not station_times:
            continue
        on_route = True
        if _in_report_window(report_type, observed, station_times, waited_minutes):
            eligible.append(rid)
    if not on_route:
        raise ShuttleDelayError(400, "STATION_NOT_ON_ROUTE", "오늘 이 노선이 지나지 않는 정류장이에요.")
    if not eligible:
        raise ShuttleDelayError(400, "NO_RUN_NEARBY", "지금 이 정류장을 지나는 셔틀이 없어요.")

    device = existing_device or _get_or_create_device(db, device_hash)
    duplicate_window = _DUPLICATE_RULES[report_type]
    recent = (
        db.query(ShuttleDelayReport.observed_at)
        .filter(
            ShuttleDelayReport.device_id == device.id,
            ShuttleDelayReport.service_date == service_date,
            ShuttleDelayReport.station_id == station_id,
            ShuttleDelayReport.report_type == report_type,
        )
        .all()
    )
    if any(abs(_as_kst(observed_at) - observed) < duplicate_window for (observed_at,) in recent):
        raise ShuttleDelayError(409, "ALREADY_REPORTED", "이미 제보했어요. 잠시 후 다시 시도해 주세요.")

    rows: list[ShuttleDelayReport] = []
    for rid in eligible:
        valid_hint = (
            hint_schedule_id
            if hint_schedule_id is not None and any(run.schedule_id == hint_schedule_id for run in runs_by_route.get(rid, []))
            else None
        )
        row = ShuttleDelayReport(
            service_date=service_date,
            route_id=rid,
            station_id=station_id,
            stop_order_hint=stop_order_hint,
            hint_schedule_id=valid_hint,
            report_type=report_type,
            mode=mode,
            observed_at=observed.astimezone(timezone.utc),
            device_id=device.id,
            ip_hash=ip_hash,
            waited_minutes=waited_minutes if report_type == NOT_YET else None,
            is_full=bool(full),
            client_report_id=client_id,
            received_at=now.astimezone(timezone.utc),
        )
        db.add(row)
        rows.append(row)
    db.commit()
    for row in rows:
        db.refresh(row)
    invalidate_shuttle_delay_cache(service_date)
    return _submit_response(client_id, rows, now)


def withdraw_report(
    db: Session, *, client_report_id: str, device_id_raw: str | None, now: datetime | None = None
) -> None:
    """방금 낸 제보를 지운다. 같은 기기가 낸 것만, 받은 뒤 2분 안에만 지울 수 있다."""
    now = now or now_kst()
    device_hash = hash_identifier(_parse_device_id(device_id_raw))
    client_id = _parse_client_report_id(client_report_id, required=True)
    device = db.query(ShuttleReportDevice).filter(ShuttleReportDevice.device_hash == device_hash).first()
    rows = (
        db.query(ShuttleDelayReport)
        .filter(ShuttleDelayReport.device_id == device.id, ShuttleDelayReport.client_report_id == client_id)
        .all()
        if device is not None
        else []
    )
    if not rows:
        raise ShuttleDelayError(404, "REPORT_NOT_FOUND", "취소할 제보를 찾을 수 없어요.")
    received = min(_as_kst(row.received_at or row.observed_at) for row in rows)
    if now - received > UNDO_WINDOW + UNDO_GRACE:
        raise ShuttleDelayError(409, "UNDO_EXPIRED", "제보한 지 2분이 지나 취소할 수 없어요.")
    service_dates = {row.service_date for row in rows}
    for row in rows:
        db.delete(row)
    db.commit()
    for service_date in service_dates:
        invalidate_shuttle_delay_cache(service_date)


# --- 관리자 -----------------------------------------------------------------
def list_admin_reports(
    db: Session, *, service_date: date, cursor: str | None, limit: int
) -> tuple[list[dict], str | None]:
    query = (
        db.query(ShuttleDelayReport, ShuttleReportDevice, ShuttleRoute.route_name, ShuttleStation.name)
        .join(ShuttleReportDevice, ShuttleReportDevice.id == ShuttleDelayReport.device_id)
        .join(ShuttleRoute, ShuttleRoute.id == ShuttleDelayReport.route_id)
        .join(ShuttleStation, ShuttleStation.id == ShuttleDelayReport.station_id)
        .filter(ShuttleDelayReport.service_date == service_date)
    )
    if cursor:
        try:
            before_id = int(cursor)
        except ValueError as exc:
            raise ShuttleDelayError(400, "INVALID_CURSOR", "잘못된 페이지 정보예요.") from exc
        query = query.filter(ShuttleDelayReport.id < before_id)
    rows = query.order_by(ShuttleDelayReport.id.desc()).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    matches: dict[int, ReportMatch] = {}
    for result in compute_delays_for_date(db, service_date).values():
        matches.update(result.report_matches)
    matched_ids = sorted({m.schedule_id for m in matches.values() if m.schedule_id is not None})
    start_times = (
        dict(db.query(Schedule.id, Schedule.start_time).filter(Schedule.id.in_(matched_ids)).all())
        if matched_ids
        else {}
    )

    items = []
    for report, device, route_name, station_name in rows:
        match = matches.get(report.id)
        matched_id = match.schedule_id if match else None
        items.append(
            {
                "id": report.id,
                "route_id": report.route_id,
                "route_name": route_name,
                "station_id": report.station_id,
                "station_name": station_name,
                "report_type": report.report_type,
                "mode": report.mode,
                "observed_at": _as_kst(report.observed_at),
                "hint_schedule_id": report.hint_schedule_id,
                "matched_schedule_id": matched_id,
                "matched_start_time": start_times.get(matched_id).strftime("%H:%M") if matched_id in start_times else None,
                "ambiguous": bool(match and match.ambiguous),
                "delay_minutes": match.delay_minutes if match else None,
                "waited_minutes": report.waited_minutes,
                "is_full": bool(report.is_full),
                "is_hidden": report.is_hidden,
                "device_id": device.id,
                "device_label": device.device_hash[:8],
                "device_blocked": device.blocked_at is not None,
            }
        )
    next_cursor = str(rows[-1][0].id) if has_more and rows else None
    return items, next_cursor


def set_report_hidden(db: Session, report_id: int, hidden: bool, *, admin_id: int) -> ShuttleDelayReport:
    report = db.get(ShuttleDelayReport, report_id)
    if report is None:
        raise ShuttleDelayError(404, "REPORT_NOT_FOUND", "제보를 찾을 수 없어요.")
    report.is_hidden = hidden
    report.hidden_by_admin_id = admin_id if hidden else None
    report.hidden_at = datetime.now(timezone.utc) if hidden else None
    db.commit()
    invalidate_shuttle_delay_cache(report.service_date)
    return report


def set_device_blocked(
    db: Session, device_id: int, blocked: bool, *, admin_id: int, reason: str | None = None
) -> ShuttleReportDevice:
    device = db.get(ShuttleReportDevice, device_id)
    if device is None:
        raise ShuttleDelayError(404, "DEVICE_NOT_FOUND", "기기를 찾을 수 없어요.")
    device.blocked_at = datetime.now(timezone.utc) if blocked else None
    device.blocked_by_admin_id = admin_id if blocked else None
    device.block_reason = reason if blocked else None
    db.commit()
    invalidate_shuttle_delay_cache()
    return device


def list_admin_runs(db: Session, *, service_date: date) -> list[dict]:
    runs_by_route = load_runs(db, service_date)
    results = compute_delays_for_date(db, service_date)
    overrides = {
        row.schedule_id: row
        for row in db.query(ShuttleRunOverride).filter(ShuttleRunOverride.service_date == service_date).all()
    }
    route_names = dict(db.query(ShuttleRoute.id, ShuttleRoute.route_name).all())

    items = []
    for rid, runs in sorted(runs_by_route.items()):
        computed = {item["schedule_id"]: item for item in (results[rid].items if rid in results else [])}
        for run in runs:
            item = computed.get(run.schedule_id)
            override = overrides.get(run.schedule_id)
            items.append(
                {
                    "schedule_id": run.schedule_id,
                    "route_id": rid,
                    "route_name": route_names.get(rid, ""),
                    "start_time": run.stops[0].scheduled.strftime("%H:%M"),
                    "end_time": run.stops[-1].scheduled.strftime("%H:%M"),
                    "status": item["status"] if item else None,
                    "delay_minutes": item["delay_minutes"] if item else None,
                    "confirmed": item["confirmed"] if item else False,
                    "reporter_count": item["reporter_count"] if item else 0,
                    "not_yet_count": item["not_yet"]["count"] if item and item["not_yet"] else 0,
                    "cancel_reporter_count": item["cancel_reporter_count"] if item else 0,
                    "skipped_stops": item["skipped_stops"] if item else [],
                    "override_status": override.status if override else None,
                    "override_note": override.note if override else None,
                }
            )
    return items


def set_run_override(
    db: Session, *, schedule_id: int, service_date: date, status: str | None, note: str | None, admin_id: int
) -> None:
    if db.get(Schedule, schedule_id) is None:
        raise ShuttleDelayError(404, "SCHEDULE_NOT_FOUND", "회차를 찾을 수 없어요.")
    row = (
        db.query(ShuttleRunOverride)
        .filter(ShuttleRunOverride.schedule_id == schedule_id, ShuttleRunOverride.service_date == service_date)
        .first()
    )
    if status is None:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(
            ShuttleRunOverride(
                schedule_id=schedule_id, service_date=service_date, status=status, note=note, admin_id=admin_id
            )
        )
    else:
        row.status = status
        row.note = note
        row.admin_id = admin_id
    db.commit()
    invalidate_shuttle_delay_cache(service_date)
