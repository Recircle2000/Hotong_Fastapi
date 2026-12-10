"""공휴일 판단과 한국천문연구원 특일정보 API 동기화.

셔틀 일정은 공휴일인지에 따라 달라진다. 예전에는 holidayskr 라이브러리를 썼는데,
앱이 켜질 때 GitHub에서 데이터를 받아 와 기동이 외부 사이트에 묶였고 대체공휴일이
작성자가 직접 넣어 줘야만 반영됐다. 이제 공휴일은 holidays 테이블에서만 읽는다.

- 판단: is_holiday(db, day). 연도별 공휴일 날짜를 Redis에 하루 동안 둔다.
- 동기화: 하루에 한 번 올해와 다음 해를 getRestDeInfo로 받아 'kasi' 행을 맞춘다.
  대체·임시공휴일은 관보 공포 뒤에야 API에 올라오므로 한 번 받고 끝내면 안 된다.
  API가 실패하면 기존 행을 그대로 두므로 판단은 계속 된다.
- 관리자: 'manual' 행을 넣거나 아무 행이나 끌 수 있다. 동기화는 is_active와 'manual' 행을 건드리지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from models.holiday import Holiday
from utils.redis_client import delete_pattern, get_cache, set_cache

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
KASI_REST_DE_URL = "https://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getRestDeInfo"
KASI_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
HOLIDAY_CACHE_KEY_PREFIX = "holidays:v1"
SYNC_INTERVAL_SECONDS = 24 * 60 * 60
SYNC_START_DELAY_SECONDS = 30
SOURCE_KASI = "kasi"
SOURCE_MANUAL = "manual"


class HolidaySyncError(Exception):
    """특일정보 API에서 공휴일을 받지 못했다."""


def _is_missing_holidays_table(exc: Exception) -> bool:
    return "holidays" in str(getattr(exc, "orig", exc)).lower()


def get_active_holiday_dates(db: Session, year: int) -> set[date]:
    """그해의 켜진 공휴일 날짜. 마이그레이션 전이라 테이블이 없으면 빈 집합을 돌려준다."""
    cache_key = f"{HOLIDAY_CACHE_KEY_PREFIX}:{year}"
    cached = get_cache(cache_key)
    if isinstance(cached, list):
        return {date.fromisoformat(value) for value in cached}

    try:
        rows = db.query(Holiday.holiday_date).filter(
            Holiday.holiday_date >= date(year, 1, 1),
            Holiday.holiday_date <= date(year, 12, 31),
            Holiday.is_active.is_(True),
        ).all()
    except (ProgrammingError, OperationalError) as exc:
        db.rollback()
        if not _is_missing_holidays_table(exc):
            raise
        logger.warning("holidays 테이블이 없어 공휴일 없이 판단합니다. alembic upgrade head가 필요합니다.")
        return set()

    dates = {row[0] for row in rows}
    set_cache(cache_key, sorted(day.isoformat() for day in dates))
    return dates


def is_holiday(db: Session, day: date) -> bool:
    return day in get_active_holiday_dates(db, day.year)


def invalidate_holiday_caches() -> None:
    """공휴일이 바뀌면 공휴일 캐시와 날짜별 일정 판단 캐시를 함께 지운다."""
    from routers.shuttle import invalidate_date_resolution_cache

    delete_pattern(f"{HOLIDAY_CACHE_KEY_PREFIX}:*")
    invalidate_date_resolution_cache()


def parse_kasi_response(payload: dict) -> dict[date, str]:
    """getRestDeInfo JSON에서 쉬는 날(isHoliday=Y)만 뽑는다.

    이 API는 결과가 하나면 item을 목록이 아닌 객체로, 없으면 items를 빈 문자열로 준다.
    같은 날 공휴일이 둘이면(예: 어린이날과 부처님오신날) 이름을 이어 붙인다.
    """
    try:
        response = payload["response"]
        header = response["header"]
    except (KeyError, TypeError) as exc:
        raise HolidaySyncError("특일정보 API 응답 형식이 예상과 다릅니다.") from exc
    if str(header.get("resultCode")) != "00":
        raise HolidaySyncError(f"특일정보 API 오류: {header.get('resultCode')} {header.get('resultMsg')}")

    items = (response.get("body") or {}).get("items")
    item = items.get("item") if isinstance(items, dict) else None
    if item is None:
        item_list = []
    elif isinstance(item, dict):
        item_list = [item]
    else:
        item_list = list(item)

    holidays: dict[date, str] = {}
    for entry in item_list:
        if str(entry.get("isHoliday", "")).upper() != "Y":
            continue
        day = datetime.strptime(str(entry["locdate"]), "%Y%m%d").date()
        name = str(entry.get("dateName") or "공휴일").strip()
        if day in holidays and name not in holidays[day].split(", "):
            holidays[day] = f"{holidays[day]}, {name}"
        else:
            holidays.setdefault(day, name)
    return holidays


def fetch_kasi_holidays(year: int, api_key: str | None = None) -> dict[date, str]:
    # 시내버스 API와 같은 공공데이터포털 키를 쓴다. 키는 이미 URL 인코딩된 값이라 그대로 붙인다.
    api_key = api_key or os.getenv("API_KEY")
    if not api_key:
        raise HolidaySyncError("API_KEY가 설정되지 않아 공휴일을 받을 수 없습니다.")
    url = f"{KASI_REST_DE_URL}?solYear={year}&numOfRows=100&_type=json&ServiceKey={api_key}"
    try:
        response = httpx.get(url, timeout=KASI_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        # 예외 메시지에 키가 든 URL이 섞이지 않도록 종류만 남긴다.
        raise HolidaySyncError(f"특일정보 API 호출 실패({type(exc).__name__})") from None
    return parse_kasi_response(payload)


def apply_kasi_holidays(db: Session, year: int, fetched: dict[date, str]) -> dict[str, int]:
    """받아 온 그해 공휴일로 'kasi' 행을 맞춘다. 커밋은 하지 않는다."""
    if not fetched:
        # 정상 응답인데 비어 있으면 아직 발표 전일 수 있다. 있는 행을 지우지 않는다.
        return {"added": 0, "updated": 0, "removed": 0}

    existing = {
        row.holiday_date: row
        for row in db.query(Holiday).filter(
            Holiday.holiday_date >= date(year, 1, 1),
            Holiday.holiday_date <= date(year, 12, 31),
        )
    }
    added = updated = removed = 0
    for day, name in fetched.items():
        row = existing.get(day)
        if row is None:
            db.add(Holiday(holiday_date=day, name=name, source=SOURCE_KASI, is_active=True))
            added += 1
        elif row.source == SOURCE_KASI and row.name != name:
            row.name = name
            updated += 1
    for day, row in existing.items():
        # 취소된 임시공휴일처럼 API에서 사라진 날은 지운다. 관리자가 넣은 행은 남긴다.
        if row.source == SOURCE_KASI and day not in fetched:
            db.delete(row)
            removed += 1
    return {"added": added, "updated": updated, "removed": removed}


def sync_holidays(db: Session, years: list[int]) -> dict[int, dict[str, int]]:
    """여러 해를 받아 반영한다. 한 해라도 받지 못하면 아무것도 바꾸지 않고 HolidaySyncError를 낸다."""
    fetched_by_year = {year: fetch_kasi_holidays(year) for year in years}
    summary = {year: apply_kasi_holidays(db, year, fetched) for year, fetched in fetched_by_year.items()}
    db.commit()
    if any(sum(counts.values()) for counts in summary.values()):
        invalidate_holiday_caches()
    return summary


def sync_upcoming_holidays() -> None:
    """올해와 다음 해를 동기화한다. 실패는 로그만 남긴다(기존 공휴일로 계속 판단)."""
    from database import SessionLocal

    this_year = datetime.now(KST).year
    db = SessionLocal()
    try:
        summary = sync_holidays(db, [this_year, this_year + 1])
        logger.info("공휴일 동기화 완료: %s", summary)
    except HolidaySyncError as exc:
        db.rollback()
        logger.warning("공휴일 동기화 실패, 기존 데이터를 유지합니다: %s", exc)
    except Exception:
        db.rollback()
        logger.exception("공휴일 동기화 중 예상하지 못한 오류")
    finally:
        db.close()


async def holiday_sync_loop() -> None:
    """앱 기동을 막지 않도록 잠시 뒤 시작해 하루에 한 번 동기화한다."""
    # 배포로 판단 규칙이 바뀌었을 수 있으니, 이전 버전이 Redis에 남긴 날짜별 판단 결과를 먼저 비운다.
    # 동기화 결과가 기존과 같으면 캐시를 지우지 않으므로 여기서 한 번은 지워야 한다.
    try:
        await asyncio.to_thread(invalidate_holiday_caches)
    except Exception:
        logger.exception("기동 시 날짜별 일정 캐시 정리 실패")
    await asyncio.sleep(SYNC_START_DELAY_SECONDS)
    while True:
        await asyncio.to_thread(sync_upcoming_holidays)
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


def holiday_sync_enabled() -> bool:
    return os.getenv("HOLIDAY_SYNC_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
