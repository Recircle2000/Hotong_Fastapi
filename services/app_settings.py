from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from models import AppSetting


logger = logging.getLogger(__name__)

TAXI_ENABLED_KEY = "taxi_enabled"

# 앱이 시작·복귀할 때마다 설정을 읽으므로 DB(Supabase) 왕복을 줄이려고 잠시 캐시한다.
# 워커가 여러 개여도 최대 이 시간 안에 새 값이 반영된다.
_CACHE_TTL_SECONDS = 10.0
_cache: dict[str, tuple[Any, float]] = {}


def clear_app_settings_cache() -> None:
    _cache.clear()


def _get_setting(db: Session, key: str, default: Any) -> Any:
    cached = _cache.get(key)
    if cached is not None and cached[1] > time.monotonic():
        return cached[0]
    try:
        row = db.get(AppSetting, key)
        value = default if row is None else json.loads(row.value)
    except SQLAlchemyError:
        # 배포 순서가 어긋나 테이블이 아직 없을 때도 기존 동작(기본값)으로 계속 서비스한다.
        # 호출하는 쪽은 잠금·쓰기 전에만 읽으므로 되돌려도 잃는 작업이 없다.
        logger.exception("Failed to read app setting %s; using default", key)
        db.rollback()
        value = default
    _cache[key] = (value, time.monotonic() + _CACHE_TTL_SECONDS)
    return value


def _set_setting(db: Session, key: str, value: Any, *, admin_id: int | None) -> AppSetting:
    row = db.get(AppSetting, key)
    encoded = json.dumps(value)
    if row is None:
        row = AppSetting(key=key, value=encoded, updated_by_admin_id=admin_id)
        db.add(row)
    else:
        row.value = encoded
        row.updated_by_admin_id = admin_id
        row.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    _cache.pop(key, None)
    return row


def is_taxi_enabled(db: Session) -> bool:
    """택시 서비스 운영 여부. 설정이 없으면 기존처럼 운영 중으로 본다."""
    return bool(_get_setting(db, TAXI_ENABLED_KEY, True))


def set_taxi_enabled(db: Session, enabled: bool, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, TAXI_ENABLED_KEY, bool(enabled), admin_id=admin_id)


SHUTTLE_DELAY_ENABLED_KEY = "shuttle_delay_report_enabled"
SHUTTLE_DELAY_MIN_REPORTERS_KEY = "shuttle_delay_min_reporters"
SHUTTLE_SKIP_PRONE_STOPS_KEY = "shuttle_skip_prone_stops"
DEFAULT_SHUTTLE_DELAY_MIN_REPORTERS = 2


def is_shuttle_delay_enabled(db: Session) -> bool:
    """셔틀 지연 제보 운영 여부. 앱 1.3.0 호환을 위해 기본은 꺼짐."""
    return bool(_get_setting(db, SHUTTLE_DELAY_ENABLED_KEY, False))


def set_shuttle_delay_enabled(db: Session, enabled: bool, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, SHUTTLE_DELAY_ENABLED_KEY, bool(enabled), admin_id=admin_id)


def get_shuttle_delay_min_reporters(db: Session) -> int:
    value = _get_setting(db, SHUTTLE_DELAY_MIN_REPORTERS_KEY, DEFAULT_SHUTTLE_DELAY_MIN_REPORTERS)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return DEFAULT_SHUTTLE_DELAY_MIN_REPORTERS


def set_shuttle_delay_min_reporters(db: Session, value: int, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, SHUTTLE_DELAY_MIN_REPORTERS_KEY, max(1, int(value)), admin_id=admin_id)


def get_shuttle_skip_prone_stops(db: Session) -> list[dict[str, Any]]:
    """만차로 직행해 건너뛰는 일이 잦은 정류장 목록 [{route_id, station_id, start, end}]."""
    value = _get_setting(db, SHUTTLE_SKIP_PRONE_STOPS_KEY, [])
    return value if isinstance(value, list) else []


def set_shuttle_skip_prone_stops(
    db: Session, stops: list[dict[str, Any]], *, admin_id: int | None
) -> AppSetting:
    return _set_setting(db, SHUTTLE_SKIP_PRONE_STOPS_KEY, list(stops), admin_id=admin_id)


WEATHER_ENABLED_KEY = "weather_enabled"


def is_weather_enabled(db: Session) -> bool:
    """캠퍼스 날씨 제공 여부. 앱 1.3.0 호환을 위해 기본은 꺼짐."""
    return bool(_get_setting(db, WEATHER_ENABLED_KEY, False))


def set_weather_enabled(db: Session, enabled: bool, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, WEATHER_ENABLED_KEY, bool(enabled), admin_id=admin_id)


AI_ENABLED_KEY = "ai_enabled"
AI_MONTHLY_BUDGET_KRW_KEY = "ai_monthly_budget_krw"
AI_DAILY_DEVICE_LIMIT_KEY = "ai_daily_device_limit"
AI_APP_CHECK_MODE_KEY = "ai_app_check_mode"

DEFAULT_AI_MONTHLY_BUDGET_KRW = 12000
DEFAULT_AI_DAILY_DEVICE_LIMIT = 30
DEFAULT_AI_APP_CHECK_MODE = "monitor"
VALID_AI_APP_CHECK_MODES = ("off", "monitor", "enforce")


def is_ai_enabled(db: Session) -> bool:
    """호통 AI 서버 API 제공 여부. 운영 전 기본은 꺼짐."""
    return bool(_get_setting(db, AI_ENABLED_KEY, False))


def set_ai_enabled(db: Session, enabled: bool, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, AI_ENABLED_KEY, bool(enabled), admin_id=admin_id)


def get_ai_monthly_budget_krw(db: Session) -> int:
    value = _get_setting(db, AI_MONTHLY_BUDGET_KRW_KEY, DEFAULT_AI_MONTHLY_BUDGET_KRW)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_AI_MONTHLY_BUDGET_KRW


def set_ai_monthly_budget_krw(db: Session, value: int, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, AI_MONTHLY_BUDGET_KRW_KEY, max(0, int(value)), admin_id=admin_id)


def get_ai_daily_device_limit(db: Session) -> int:
    value = _get_setting(db, AI_DAILY_DEVICE_LIMIT_KEY, DEFAULT_AI_DAILY_DEVICE_LIMIT)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return DEFAULT_AI_DAILY_DEVICE_LIMIT


def set_ai_daily_device_limit(db: Session, value: int, *, admin_id: int | None) -> AppSetting:
    return _set_setting(db, AI_DAILY_DEVICE_LIMIT_KEY, max(1, int(value)), admin_id=admin_id)


def get_ai_app_check_mode(db: Session) -> str:
    value = str(_get_setting(db, AI_APP_CHECK_MODE_KEY, DEFAULT_AI_APP_CHECK_MODE)).strip().lower()
    return value if value in VALID_AI_APP_CHECK_MODES else DEFAULT_AI_APP_CHECK_MODE


def set_ai_app_check_mode(db: Session, mode: str, *, admin_id: int | None) -> AppSetting:
    normalized = mode.strip().lower()
    if normalized not in VALID_AI_APP_CHECK_MODES:
        raise ValueError(f"Unsupported AI App Check mode: {mode}")
    return _set_setting(db, AI_APP_CHECK_MODE_KEY, normalized, admin_id=admin_id)


def get_taxi_setting_updated_at(db: Session) -> datetime | None:
    row = db.get(AppSetting, TAXI_ENABLED_KEY)
    return None if row is None else row.updated_at
