"""캠퍼스 날씨 저장과 백그라운드 동기화.

- 예보는 다시 받을 수 있는 값이라 DB에 넣지 않고 프로세스 메모리와 Redis에만 둔다.
  사용자 요청은 get_state()로 저장된 값만 읽고 기상청을 부르지 않는다.
- 동기화는 고정 간격이 아니라 다음 발표분(또는 재시도)이 나올 시각까지 잔다. 이미 받은 발표분은 다시 받지 않는다.
- API 하나가 실패해도 나머지는 갱신한다. 실패한 쪽은 마지막 정상값을 그대로 둔다.
- 프로세스가 여럿이면 Redis 잠금을 잡은 하나만 호출하고 나머지는 Redis에서 읽는다.
  재시도 횟수도 Redis에 함께 저장한다. Redis가 없으면 프로세스마다 따로 갱신한다.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

from services import weather_kma as kma
from services.weather_kma import KST, WeatherFetchError, WeatherNoDataError
from utils.redis_client import acquire_lock, get_cache, release_lock, set_cache

logger = logging.getLogger(__name__)

STATE_VERSION = 1
STATE_CACHE_KEY = f"weather:v{STATE_VERSION}:state"
LOCK_KEY = f"weather:v{STATE_VERSION}:sync-lock"
# 중기예보를 가장 오래(72시간) 쓰므로 그보다 조금 길게 둔다.
STATE_TTL_SECONDS = 4 * 24 * 60 * 60
# 다른 프로세스가 받아 온 값을 요청 쪽에서 다시 읽는 간격.
STATE_RELOAD_SECONDS = 30.0

SYNC_START_DELAY_SECONDS = 5
# 잠금이 만료되기 전에 끝나도록, 이 시간이 지나면 남은 작업은 다음 차례로 넘긴다.
SYNC_BUDGET_SECONDS = 200
LOCK_TTL_SECONDS = 300
LOCK_BUSY_RETRY_SECONDS = 30
MIN_SLEEP_SECONDS = 5
MAX_SLEEP_SECONDS = 60 * 60

BACKFILL = "backfill"

# 한 발표분을 받지 못했을 때 다시 시도할 간격(분). 최대 시도 횟수는 길이 + 1이다.
# 매시간 나오는 자료는 다음 발표 전에 끝낸다. 하루 한 번인 중기예보는 다음 발표 직전까지 4시간마다 이어 가,
# 활용신청이나 키를 뒤늦게 바로잡아도 하루를 기다리지 않게 한다.
_MID_RETRY_DELAYS = (5, 15, 30, 60, 120, 240, 240, 240, 240, 240)
RETRY_DELAYS_MINUTES: dict[str, tuple[int, ...]] = {
    kma.OBSERVATION: (3, 7, 15),
    kma.ULTRA: (3, 7, 15),
    kma.SHORT: (3, 7, 15, 40),
    kma.MID_LAND: _MID_RETRY_DELAYS,
    kma.MID_TEMPERATURE: _MID_RETRY_DELAYS,
    BACKFILL: (5, 30),
}

JOBS: tuple[tuple[str, str], ...] = (
    *((product, campus) for campus in kma.CAMPUSES for product in (kma.OBSERVATION, kma.ULTRA, kma.SHORT)),
    (kma.MID_LAND, kma.MID_LAND_REGION),
    *((kma.MID_TEMPERATURE, campus) for campus in kma.CAMPUSES),
)


def entry_key(product: str, target: str) -> str:
    return f"{product}:{target}"


def empty_state() -> dict:
    return {"version": STATE_VERSION, "data": {}, "attempts": {}}


_state: dict = empty_state()
_state_checked_at: float | None = None
_state_lock = threading.Lock()
# 서버가 내려갈 때 켠다. 진행 중인 작업 하나만 마치고 잠금을 푼 뒤 끝낸다.
_stopping = threading.Event()


def reset_state() -> None:
    """테스트용. 메모리 값을 비운다."""
    global _state, _state_checked_at
    with _state_lock:
        _state, _state_checked_at = empty_state(), None


def _combine(mine: dict, shared: object) -> dict:
    """메모리와 Redis 중 항목마다 더 새로운 쪽을 고른다. Redis가 잠시 끊겼다 돌아와도 값이 뒤로 가지 않는다."""
    if not isinstance(shared, dict) or shared.get("version") != STATE_VERSION:
        return mine
    result = empty_state()
    for section, rank in (
        ("data", lambda entry: (entry["issued_at"], entry["fetched_at"])),
        ("attempts", lambda entry: (entry["issue"], entry["count"])),
    ):
        ours, theirs = mine[section], shared.get(section) or {}
        for key in ours.keys() | theirs.keys():
            # 같은 발표분이면 Redis 쪽을 쓴다. 다른 프로세스가 오늘 최저·최고기온을 채워 뒀을 수 있다.
            candidates = [entry for entry in (theirs.get(key), ours.get(key)) if entry]
            # 시각은 모두 +09:00 ISO 문자열이라 문자열 비교가 시간 순서와 같다.
            result[section][key] = max(candidates, key=rank)
    return result


def get_state(*, force_reload: bool = False) -> dict:
    """저장된 날씨 값. 돌려준 값은 고치지 않는다."""
    global _state, _state_checked_at
    now = time.monotonic()
    if not force_reload and _state_checked_at is not None and now - _state_checked_at < STATE_RELOAD_SECONDS:
        return _state
    shared = get_cache(STATE_CACHE_KEY)
    with _state_lock:
        _state = _combine(_state, shared)
        _state_checked_at = now
        return _state


def _save_state(state: dict) -> None:
    global _state, _state_checked_at
    with _state_lock:
        _state = copy.deepcopy(state)
        _state_checked_at = time.monotonic()
    set_cache(STATE_CACHE_KEY, state, expire=STATE_TTL_SECONDS)


# ── 합치기 ────────────────────────────────────────────────────────────────


def _fill(primary: dict, secondary: dict) -> dict:
    """primary를 우선하고, 없는 값만 secondary로 채운다."""
    return {
        key: primary.get(key) if primary.get(key) is not None else secondary.get(key)
        for key in primary.keys() | secondary.keys()
    }


def merge_entry(product: str, newer: dict, older: dict | None, now: datetime) -> dict:
    """새 발표분에서 빠진 값을 이전 발표분으로 이어 간다.

    - 단기예보: 늦은 발표분에는 지난 시각과 오늘 최저·최고기온이 없어 앞서 받은 값을 유지한다.
    - 초단기예보: 30분 발표분은 다음 정시부터라 지금 시각의 값은 앞 발표분에 있다.
    - 중기예보: 새 발표분은 하루 뒤부터 시작한다. 단기예보가 늦어져도 날짜가 비지 않게 앞 날짜를 남긴다.
    """
    local = now.astimezone(KST)
    today = local.date().isoformat()
    older = older or {}
    result = dict(newer)
    if product in (kma.SHORT, kma.ULTRA):
        since = f"{today}T00:00:00+09:00" if product == kma.SHORT else (
            local.replace(minute=0, second=0, microsecond=0).isoformat()
        )
        slots = {**older.get("slots", {}), **newer["slots"]}
        result["slots"] = {at: slots[at] for at in sorted(slots) if at >= since}
    for name in ("temperatures", "days"):
        if name in newer:
            old_days = older.get(name, {})
            result[name] = {
                day: _fill(newer[name].get(day, {}), old_days.get(day, {}))
                for day in sorted(newer[name].keys() | old_days.keys())
                if day >= today
            }
    return result


# ── 동기화 ────────────────────────────────────────────────────────────────


def _attempt_allowed(state: dict, key: str, issue: datetime, now: datetime) -> bool:
    attempt = state["attempts"].get(key)
    if not attempt or attempt["issue"] != issue.isoformat():
        return True
    return attempt["next_at"] is not None and datetime.fromisoformat(attempt["next_at"]) <= now


def _record_failure(state: dict, product: str, key: str, issue: datetime, now: datetime) -> bool:
    """실패를 적고, 다시 시도할 횟수가 남았는지 돌려준다."""
    previous = state["attempts"].get(key)
    count = previous["count"] + 1 if previous and previous["issue"] == issue.isoformat() else 1
    delays = RETRY_DELAYS_MINUTES[product]
    next_at = now + timedelta(minutes=delays[count - 1]) if count <= len(delays) else None
    state["attempts"][key] = {
        "issue": issue.isoformat(),
        "count": count,
        "next_at": next_at.astimezone(KST).isoformat() if next_at else None,
    }
    return next_at is not None


def _is_current(state: dict, product: str, target: str, issue: datetime) -> bool:
    entry = state["data"].get(entry_key(product, target))
    return entry is not None and entry["issued_at"] >= issue.isoformat()


def _needs_backfill(state: dict, campus: str, now: datetime) -> bool:
    """오늘 최저·최고기온을 잃었는지. 단기예보를 한 번도 못 받았으면 본 작업이 먼저다."""
    entry = state["data"].get(entry_key(kma.SHORT, campus))
    if entry is None:
        return False
    today = entry["temperatures"].get(now.astimezone(KST).date().isoformat(), {})
    return today.get("min") is None or today.get("max") is None


def _today_issue(now: datetime) -> datetime:
    return now.astimezone(KST).replace(hour=2, minute=0, second=0, microsecond=0)


def due_jobs(state: dict, now: datetime) -> list[tuple[str, str, datetime]]:
    """지금 받아야 할 (자료, 대상, 발표 시각)."""
    due = []
    for product, target in JOBS:
        issue = kma.latest_issue(product, now)
        if not _is_current(state, product, target, issue) and _attempt_allowed(
            state, entry_key(product, target), issue, now
        ):
            due.append((product, target, issue))
    for campus in kma.CAMPUSES:
        issue = _today_issue(now)
        if _needs_backfill(state, campus, now) and _attempt_allowed(state, entry_key(BACKFILL, campus), issue, now):
            due.append((BACKFILL, campus, issue))
    return due


def _store(state: dict, product: str, target: str, issue: datetime, payload: dict, now: datetime) -> None:
    key = entry_key(product, target)
    state["data"][key] = {
        **merge_entry(product, payload, state["data"].get(key), now),
        "issued_at": issue.isoformat(),
        "fetched_at": now.astimezone(KST).replace(microsecond=0).isoformat(),
    }


def _run_backfill(state: dict, campus: str, now: datetime) -> None:
    """오늘 최저·최고가 들어 있는 이전 발표분을 다시 받아 빈 값만 채운다.

    활용가이드: 오늘 최저는 02시 발표분에만, 오늘 최고는 02~11시 발표분에 있다.
    전날 23시 발표분에는 '내일' 값으로 둘 다 있다.
    """
    key = entry_key(kma.SHORT, campus)
    today_issue = _today_issue(now)
    error: WeatherFetchError = WeatherNoDataError("오늘 최저·최고기온이 든 발표분이 없습니다.")
    for issue in (today_issue, today_issue - timedelta(hours=3)):
        entry = state["data"][key]
        if issue > kma.latest_issue(kma.SHORT, now) or issue.isoformat() == entry["issued_at"]:
            continue
        try:
            payload = kma.fetch(kma.SHORT, campus, issue)
        except WeatherFetchError as exc:
            error = exc
            continue
        # 이미 있는 값이 더 새로우므로 받은 값을 '이전' 쪽에 둔다.
        state["data"][key] = merge_entry(kma.SHORT, entry, payload, now)
        if not _needs_backfill(state, campus, now):
            return
    raise error


def _run_job(state: dict, product: str, target: str, issue: datetime, now: datetime) -> None:
    if product == BACKFILL:
        _run_backfill(state, target, now)
        return
    try:
        payload = kma.fetch(product, target, issue)
    except WeatherNoDataError:
        # 최신 발표분이 아직 없고 가진 값도 없거나 더 오래됐으면, 바로 앞 발표분이라도 받아 둔다.
        previous = kma.previous_issue(product, issue)
        if not _is_current(state, product, target, previous):
            try:
                _store(state, product, target, previous, kma.fetch(product, target, previous), now)
            except WeatherFetchError:
                pass
        raise
    _store(state, product, target, issue, payload, now)


def sync_weather(now: datetime | None = None) -> bool:
    """받을 것이 있으면 받는다. 다른 프로세스가 받는 중이면 False를 돌려준다."""
    now = now or datetime.now(KST)
    if not due_jobs(get_state(force_reload=True), now):
        return True

    token = uuid.uuid4().hex
    locked = acquire_lock(LOCK_KEY, token, LOCK_TTL_SECONDS)
    if locked is False:
        return False
    try:
        # 잠금을 기다리는 사이 다른 프로세스가 받아 뒀을 수 있어 다시 읽는다.
        state = copy.deepcopy(get_state(force_reload=True))
        deadline = time.monotonic() + SYNC_BUDGET_SECONDS
        handled: set[str] = set()
        while time.monotonic() < deadline and not _stopping.is_set():
            # 단기예보를 처음 받은 뒤에야 오늘 최저·최고를 채울지 알 수 있어 매번 다시 고른다.
            job = next((item for item in due_jobs(state, now) if entry_key(*item[:2]) not in handled), None)
            if job is None:
                break
            product, target, issue = job
            key = entry_key(product, target)
            handled.add(key)
            try:
                _run_job(state, product, target, issue, now)
                state["attempts"].pop(key, None)
            except Exception as exc:
                # 예상하지 못한 예외는 문구에 무엇이 들었는지 모르므로 종류만 남긴다.
                reason = str(exc) if isinstance(exc, WeatherFetchError) else type(exc).__name__
                retry = _record_failure(state, product, key, issue, now)
                logger.warning(
                    "날씨 갱신 실패, 기존 값을 유지합니다: %s %s 발표분 - %s (%s)",
                    key, f"{issue:%m-%d %H:%M}", reason, "재시도 예정" if retry else "이 발표분은 더 시도하지 않음",
                )
            _save_state(state)
        return True
    finally:
        if locked:
            release_lock(LOCK_KEY, token)


def seconds_until_next_sync(state: dict, now: datetime) -> float:
    """다음 발표분이 올라오거나 재시도할 때까지 남은 시간."""
    if due_jobs(state, now):
        return MIN_SLEEP_SECONDS
    wake_times = [kma.next_issue_available_at(product, now) for product in kma.SCHEDULES]
    for attempt in state["attempts"].values():
        if attempt["next_at"]:
            retry_at = datetime.fromisoformat(attempt["next_at"])
            if retry_at > now:
                wake_times.append(retry_at)
    seconds = (min(wake_times) - now).total_seconds()
    return min(max(seconds, MIN_SLEEP_SECONDS), MAX_SLEEP_SECONDS)


async def weather_sync_loop() -> None:
    """앱 기동을 막지 않도록 잠시 뒤 시작해 발표 시각에 맞춰 갱신한다."""
    _stopping.clear()
    await asyncio.sleep(SYNC_START_DELAY_SECONDS)
    while True:
        delay: float = LOCK_BUSY_RETRY_SECONDS
        try:
            if await asyncio.to_thread(sync_weather):
                delay = seconds_until_next_sync(get_state(), datetime.now(KST))
        except asyncio.CancelledError:
            # 작업 스레드는 취소되지 않고 서버 종료가 그 스레드를 기다리므로, 남은 작업을 건너뛰게 한다.
            _stopping.set()
            raise
        except Exception as exc:
            logger.error("날씨 동기화 중 예상하지 못한 오류: %s", type(exc).__name__)
        await asyncio.sleep(delay)


def weather_sync_enabled() -> bool:
    return os.getenv("WEATHER_SYNC_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
