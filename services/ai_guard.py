from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from models.ai_usage import AiMonthlyUsage
from services.ai_app_check import verify_app_check_token
from services.app_settings import (
    get_ai_app_check_mode,
    get_ai_daily_device_limit,
    get_ai_monthly_budget_krw,
    is_ai_enabled,
)
from services.weather_kma import KST
from utils.redis_client import redis_available, redis_client


logger = logging.getLogger(__name__)

# Gemini 3.1 Flash-Lite 기준 단가 (환경변수로 조정 가능)
DEFAULT_INPUT_USD_PER_1M = 0.25
DEFAULT_CACHED_INPUT_USD_PER_1M = 0.025
DEFAULT_OUTPUT_USD_PER_1M = 1.50
DEFAULT_DECISION_USD_PER_1M = 0.10  # Gemini Decision 2 입력. 출력은 무료다.
DEFAULT_USD_TO_KRW = 1450.0

# 기본 레이트 리밋 (캠퍼스 공용 Wi-Fi를 고려해 IP 한도는 넉넉하게, 기기 한도는 합리적으로)
DEFAULT_DEVICE_PER_MINUTE_LIMIT = 10
DEFAULT_IP_PER_MINUTE_LIMIT = 200
DEFAULT_IP_PER_HOUR_LIMIT = 2000
DEFAULT_IP_PER_DAY_LIMIT = 1500

_mem_rl_lock = threading.Lock()
_mem_rl_buckets: dict[str, tuple[int, float]] = {}


class AiGuardError(Exception):
    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        fallback_hint: str = "none",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.fallback_hint = fallback_hint


@dataclass(frozen=True)
class AiCostBreakdown:
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_krw: float


def clear_memory_rate_limits() -> None:
    with _mem_rl_lock:
        _mem_rl_buckets.clear()


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def estimate_cost_krw(
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
) -> float:
    """실측 토큰 수로 원화(KRW) 추정 비용을 계산한다."""
    safe_in = max(0, int(input_tokens))
    safe_cached = min(safe_in, max(0, int(cached_input_tokens)))
    billable_in = safe_in - safe_cached
    safe_out = max(0, int(output_tokens))

    in_rate = _env_float("AI_INPUT_USD_PER_1M", DEFAULT_INPUT_USD_PER_1M)
    cached_rate = _env_float("AI_CACHED_INPUT_USD_PER_1M", DEFAULT_CACHED_INPUT_USD_PER_1M)
    out_rate = _env_float("AI_OUTPUT_USD_PER_1M", DEFAULT_OUTPUT_USD_PER_1M)
    fx = _env_float("AI_USD_TO_KRW", DEFAULT_USD_TO_KRW)

    usd = (
        (billable_in * in_rate)
        + (safe_cached * cached_rate)
        + (safe_out * out_rate)
    ) / 1_000_000.0
    return usd * fx


def decision_tokens_as_input(tokens: int) -> int:
    """Decision 2 토큰을 같은 값의 Gemini 입력 토큰 수로 바꾼다. 월별 비용을 누적 토큰으로 계산하기 때문이다."""
    in_rate = _env_float("AI_INPUT_USD_PER_1M", DEFAULT_INPUT_USD_PER_1M)
    decision_rate = _env_float("AI_DECISION_USD_PER_1M", DEFAULT_DECISION_USD_PER_1M)
    return math.ceil(max(0, tokens) * decision_rate / in_rate) if in_rate > 0 else 0


def estimate_decision_cost_krw(tokens: int) -> float:
    decision_rate = _env_float("AI_DECISION_USD_PER_1M", DEFAULT_DECISION_USD_PER_1M)
    return max(0, tokens) * decision_rate / 1_000_000.0 * _env_float("AI_USD_TO_KRW", DEFAULT_USD_TO_KRW)


def current_year_month(now: datetime | None = None) -> str:
    dt = now or datetime.now(KST)
    return dt.astimezone(KST).strftime("%Y-%m")


def _incr_counter(key: str, ttl_seconds: int) -> int:
    if redis_available() and redis_client is not None:
        try:
            count = int(redis_client.incr(key))
            if count == 1:
                redis_client.expire(key, ttl_seconds)
            return count
        except Exception as exc:
            logger.warning("Redis rate limit fallback to memory for %s: %s", key, exc)

    now = time.monotonic()
    with _mem_rl_lock:
        # 만료된 키가 너무 쌓이지 않도록 가볍게 청소
        if len(_mem_rl_buckets) > 4096:
            expired = [k for k, (_, exp) in _mem_rl_buckets.items() if exp <= now]
            for k in expired:
                _mem_rl_buckets.pop(k, None)

        current = _mem_rl_buckets.get(key)
        if current is None or current[1] <= now:
            _mem_rl_buckets[key] = (1, now + ttl_seconds)
            return 1
        new_val = current[0] + 1
        _mem_rl_buckets[key] = (new_val, current[1])
        return new_val


def _decr_counter(key: str) -> None:
    if redis_available() and redis_client is not None:
        try:
            new_val = int(redis_client.decr(key))
            if new_val < 0:
                redis_client.set(key, 0)
            return
        except Exception as exc:
            logger.warning("Redis rate limit decr fallback to memory for %s: %s", key, exc)

    now = time.monotonic()
    with _mem_rl_lock:
        current = _mem_rl_buckets.get(key)
        if current is None or current[1] <= now:
            return
        _mem_rl_buckets[key] = (max(0, current[0] - 1), current[1])


def _get_counter(key: str) -> int:
    if redis_available() and redis_client is not None:
        try:
            raw = redis_client.get(key)
            return max(0, int(raw)) if raw is not None else 0
        except Exception as exc:
            logger.warning("Redis rate limit read fallback to memory for %s: %s", key, exc)

    now = time.monotonic()
    with _mem_rl_lock:
        current = _mem_rl_buckets.get(key)
        if current is None or current[1] <= now:
            return 0
        return max(0, int(current[0]))


def resolve_device_key(install_id: str | None, client_ip: str) -> str:
    safe_ip = (client_ip or "unknown").strip()[:64]
    return (install_id or f"ip:{safe_ip}").strip()[:128]


def get_device_daily_quota(
    db: Session,
    *,
    install_id: str | None,
    client_ip: str,
    now: datetime | None = None,
) -> tuple[int, int, int]:
    """기기의 오늘 일일 호출 한도·사용 횟수·남은 횟수를 반환한다 (카운터 미증가)."""
    dt = (now or datetime.now(KST)).astimezone(KST)
    day_bucket = dt.strftime("%Y%m%d")
    device_key = resolve_device_key(install_id, client_ip)
    daily_limit = get_ai_daily_device_limit(db)
    raw_used = _get_counter(f"ai:rl:dev_d:{device_key}:{day_bucket}")
    daily_used = min(raw_used, daily_limit)
    daily_remaining = max(0, daily_limit - raw_used)
    return daily_limit, daily_used, daily_remaining


def check_rate_limits(
    *,
    db: Session,
    device_key: str,
    client_ip: str,
    now: datetime | None = None,
) -> None:
    dt = (now or datetime.now(KST)).astimezone(KST)
    minute_bucket = dt.strftime("%Y%m%d%H%M")
    hour_bucket = dt.strftime("%Y%m%d%H")
    day_bucket = dt.strftime("%Y%m%d")

    dev_per_min = _env_int("AI_DEVICE_PER_MINUTE_LIMIT", DEFAULT_DEVICE_PER_MINUTE_LIMIT)
    dev_per_day = get_ai_daily_device_limit(db)
    ip_per_min = _env_int("AI_IP_PER_MINUTE_LIMIT", DEFAULT_IP_PER_MINUTE_LIMIT)
    ip_per_hour = _env_int("AI_IP_PER_HOUR_LIMIT", DEFAULT_IP_PER_HOUR_LIMIT)
    ip_per_day = _env_int("AI_IP_DAILY_LIMIT", DEFAULT_IP_PER_DAY_LIMIT)

    dev_d_key = f"ai:rl:dev_d:{device_key}:{day_bucket}"
    if _incr_counter(f"ai:rl:dev_m:{device_key}:{minute_bucket}", 90) > dev_per_min:
        raise AiGuardError(
            status_code=429,
            code="rate_limit_exceeded",
            message="잠시 요청이 너무 많아요. 1분 뒤 다시 시도해 주세요.",
            fallback_hint="on_device",
        )

    if _get_counter(dev_d_key) >= dev_per_day:
        raise AiGuardError(
            status_code=429,
            code="daily_limit_exceeded",
            message=f"오늘 AI 질문 한도({dev_per_day}회)를 모두 사용했어요. 내일 다시 이용해 주세요.",
            fallback_hint="on_device",
        )

    if _incr_counter(f"ai:rl:ip_m:{client_ip}:{minute_bucket}", 90) > ip_per_min:
        raise AiGuardError(
            status_code=429,
            code="ip_rate_limit_exceeded",
            message="현재 네트워크에서 AI 요청이 집중되고 있어요. 잠시 후 다시 시도해 주세요.",
            fallback_hint="on_device",
        )

    if _incr_counter(f"ai:rl:ip_h:{client_ip}:{hour_bucket}", 4000) > ip_per_hour:
        raise AiGuardError(
            status_code=429,
            code="ip_rate_limit_exceeded",
            message="현재 네트워크에서 AI 요청이 집중되고 있어요. 잠시 후 다시 시도해 주세요.",
            fallback_hint="on_device",
        )

    if _incr_counter(f"ai:rl:ip_d:{client_ip}:{day_bucket}", 90000) > ip_per_day:
        raise AiGuardError(
            status_code=429,
            code="ip_rate_limit_exceeded",
            message="현재 네트워크의 오늘 AI 요청 한도에 도달했어요. 내일 다시 이용해 주세요.",
            fallback_hint="on_device",
        )

    if _incr_counter(dev_d_key, 90000) > dev_per_day:
        _decr_counter(dev_d_key)
        raise AiGuardError(
            status_code=429,
            code="daily_limit_exceeded",
            message=f"오늘 AI 질문 한도({dev_per_day}회)를 모두 사용했어요. 내일 다시 이용해 주세요.",
            fallback_hint="on_device",
        )


def get_monthly_usage(db: Session, year_month: str | None = None) -> AiMonthlyUsage | None:
    ym = year_month or current_year_month()
    return db.get(AiMonthlyUsage, ym)


def check_monthly_budget(db: Session, now: datetime | None = None) -> None:
    budget_krw = get_ai_monthly_budget_krw(db)
    if budget_krw <= 0:
        raise AiGuardError(
            status_code=429,
            code="monthly_budget_exceeded",
            message="이번 달 호통 AI 사용 한도에 도달했어요. 다음 달에 다시 열려요.",
            fallback_hint="on_device",
        )
    row = get_monthly_usage(db, current_year_month(now))
    spent = 0 if row is None else int(row.estimated_cost_krw or 0)
    if spent >= budget_krw:
        raise AiGuardError(
            status_code=429,
            code="monthly_budget_exceeded",
            message="이번 달 호통 AI 사용 한도에 도달했어요. 다음 달에 다시 열려요.",
            fallback_hint="on_device",
        )


def record_ai_usage(
    db: Session,
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    cache_hit: bool = False,
    now: datetime | None = None,
) -> float:
    """월별 누적 토큰·비용을 DB에 기록하고 이번 턴 추정 비용(원)을 반환한다."""
    ym = current_year_month(now)
    safe_in = max(0, int(input_tokens))
    safe_cached = min(safe_in, max(0, int(cached_input_tokens)))
    safe_out = max(0, int(output_tokens))
    turn_cost_krw = (
        0.0
        if cache_hit
        else estimate_cost_krw(
            input_tokens=safe_in,
            cached_input_tokens=safe_cached,
            output_tokens=safe_out,
        )
    )
    now_utc = datetime.now(timezone.utc)
    dialect = db.bind.dialect.name if db.bind is not None else ""

    if dialect == "postgresql":
        # 누적 토큰 기준으로 총 비용을 다시 계산해 반올림 오차 누적을 막는다.
        stmt = pg_insert(AiMonthlyUsage).values(
            year_month=ym,
            request_count=1,
            cache_hit_count=1 if cache_hit else 0,
            input_tokens=safe_in,
            cached_input_tokens=safe_cached,
            output_tokens=safe_out,
            estimated_cost_krw=int(math.ceil(turn_cost_krw)) if turn_cost_krw > 0 else 0,
            updated_at=now_utc,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[AiMonthlyUsage.year_month],
            set_={
                "request_count": AiMonthlyUsage.request_count + 1,
                "cache_hit_count": AiMonthlyUsage.cache_hit_count + (1 if cache_hit else 0),
                "input_tokens": AiMonthlyUsage.input_tokens + safe_in,
                "cached_input_tokens": AiMonthlyUsage.cached_input_tokens + safe_cached,
                "output_tokens": AiMonthlyUsage.output_tokens + safe_out,
                "updated_at": now_utc,
            },
        )
        db.execute(stmt)
        db.flush()
        row = db.get(AiMonthlyUsage, ym)
        if row is not None:
            row.estimated_cost_krw = int(
                math.ceil(
                    estimate_cost_krw(
                        input_tokens=int(row.input_tokens or 0),
                        cached_input_tokens=int(row.cached_input_tokens or 0),
                        output_tokens=int(row.output_tokens or 0),
                    )
                )
            )
        db.commit()
        return turn_cost_krw

    row = db.get(AiMonthlyUsage, ym)
    if row is None:
        row = AiMonthlyUsage(
            year_month=ym,
            request_count=1,
            cache_hit_count=1 if cache_hit else 0,
            input_tokens=safe_in,
            cached_input_tokens=safe_cached,
            output_tokens=safe_out,
            estimated_cost_krw=0,
            updated_at=now_utc,
        )
        db.add(row)
    else:
        row.request_count = int(row.request_count or 0) + 1
        row.cache_hit_count = int(row.cache_hit_count or 0) + (1 if cache_hit else 0)
        row.input_tokens = int(row.input_tokens or 0) + safe_in
        row.cached_input_tokens = int(row.cached_input_tokens or 0) + safe_cached
        row.output_tokens = int(row.output_tokens or 0) + safe_out
        row.updated_at = now_utc

    total_cost = estimate_cost_krw(
        input_tokens=int(row.input_tokens or 0),
        cached_input_tokens=int(row.cached_input_tokens or 0),
        output_tokens=int(row.output_tokens or 0),
    )
    row.estimated_cost_krw = int(math.ceil(total_cost)) if total_cost > 0 else 0
    db.commit()
    return turn_cost_krw


async def check_ai_access(
    *,
    db: Session,
    install_id: str | None,
    client_ip: str,
    app_check_token: str | None,
    gemini_api_key: str | None = None,
    app_check_jwks_override: dict | None = None,
    now: datetime | None = None,
) -> None:
    """AI 채팅 요청 전 모든 보안·예산 가드레일을 순서대로 검증한다."""
    if not is_ai_enabled(db):
        raise AiGuardError(
            status_code=503,
            code="ai_disabled",
            message="현재 호통 AI 서버 기능이 비활성화되어 있어요.",
            fallback_hint="on_device",
        )

    api_key = (gemini_api_key if gemini_api_key is not None else os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise AiGuardError(
            status_code=503,
            code="ai_not_configured",
            message="AI 서비스 설정이 아직 완료되지 않았어요.",
            fallback_hint="on_device",
        )

    app_check_mode = get_ai_app_check_mode(db)
    # 외부 JWKS 네트워크 호출 동안 DB 커넥션을 점유하지 않도록 먼저 반납한다.
    db.rollback()
    app_check_res = await verify_app_check_token(
        app_check_token,
        mode=app_check_mode,
        jwks_override=app_check_jwks_override,
    )
    if not app_check_res.ok:
        raise AiGuardError(
            status_code=401,
            code="app_check_required",
            message="앱 무결성 인증에 실패했어요. 최신 호통 앱에서 다시 시도해 주세요.",
            fallback_hint="none",
        )

    check_monthly_budget(db, now=now)

    safe_ip = (client_ip or "unknown").strip()[:64]
    device_key = resolve_device_key(install_id, safe_ip)
    check_rate_limits(db=db, device_key=device_key, client_ip=safe_ip, now=now)


DEFAULT_REPORT_DEVICE_PER_10MIN_LIMIT = 3
DEFAULT_REPORT_DEVICE_PER_DAY_LIMIT = 10
DEFAULT_REPORT_IP_PER_HOUR_LIMIT = 30
DEFAULT_REPORT_IP_PER_DAY_LIMIT = 100


def check_report_rate_limits(
    *,
    device_key: str,
    client_ip: str,
    now: datetime | None = None,
) -> None:
    """AI 오류 제보 전용 레이트 리밋 (채팅 일일 한도·월간 LLM 예산과 분리)."""
    current = (now or datetime.now(timezone.utc)).astimezone(KST)
    ten_min_bucket = int(current.timestamp() // 600)
    hour_bucket = current.strftime("%Y%m%d%H")
    day_bucket = current.strftime("%Y%m%d")

    dev_per_10m = _env_int("AI_REPORT_DEVICE_PER_10MIN_LIMIT", DEFAULT_REPORT_DEVICE_PER_10MIN_LIMIT)
    dev_per_day = _env_int("AI_REPORT_DEVICE_PER_DAY_LIMIT", DEFAULT_REPORT_DEVICE_PER_DAY_LIMIT)
    ip_per_hour = _env_int("AI_REPORT_IP_PER_HOUR_LIMIT", DEFAULT_REPORT_IP_PER_HOUR_LIMIT)
    ip_per_day = _env_int("AI_REPORT_IP_PER_DAY_LIMIT", DEFAULT_REPORT_IP_PER_DAY_LIMIT)

    dev_d_key = f"ai:report:rl:dev_d:{device_key}:{day_bucket}"
    if _incr_counter(f"ai:report:rl:dev_10m:{device_key}:{ten_min_bucket}", 660) > dev_per_10m:
        raise AiGuardError(
            status_code=429,
            code="report_rate_limit_exceeded",
            message="잠시 제보 요청이 너무 많아요. 잠시 후 다시 시도해 주세요.",
            fallback_hint="none",
        )

    if _get_counter(dev_d_key) >= dev_per_day:
        raise AiGuardError(
            status_code=429,
            code="report_daily_limit_exceeded",
            message=f"오늘 오류 제보 한도({dev_per_day}회)에 도달했어요. 내일 다시 제보해 주세요.",
            fallback_hint="none",
        )

    if _incr_counter(f"ai:report:rl:ip_h:{client_ip}:{hour_bucket}", 4000) > ip_per_hour:
        raise AiGuardError(
            status_code=429,
            code="report_ip_rate_limit_exceeded",
            message="현재 네트워크에서 제보 요청이 집중되고 있어요. 잠시 후 다시 시도해 주세요.",
            fallback_hint="none",
        )

    if _incr_counter(f"ai:report:rl:ip_d:{client_ip}:{day_bucket}", 90000) > ip_per_day:
        raise AiGuardError(
            status_code=429,
            code="report_ip_rate_limit_exceeded",
            message="현재 네트워크의 오늘 제보 한도에 도달했어요. 내일 다시 시도해 주세요.",
            fallback_hint="none",
        )

    if _incr_counter(dev_d_key, 90000) > dev_per_day:
        _decr_counter(dev_d_key)
        raise AiGuardError(
            status_code=429,
            code="report_daily_limit_exceeded",
            message=f"오늘 오류 제보 한도({dev_per_day}회)에 도달했어요. 내일 다시 제보해 주세요.",
            fallback_hint="none",
        )


async def check_ai_report_access(
    *,
    db: Session,
    install_id: str | None,
    client_ip: str,
    app_check_token: str | None,
    app_check_jwks_override: dict | None = None,
    now: datetime | None = None,
) -> None:
    """AI 오류 제보 요청 전 Firebase App Check 및 제보 전용 레이트 리밋을 검증한다."""
    app_check_mode = get_ai_app_check_mode(db)
    # 외부 JWKS 네트워크 호출 동안 DB 커넥션을 점유하지 않도록 먼저 반납한다.
    db.rollback()
    app_check_res = await verify_app_check_token(
        app_check_token,
        mode=app_check_mode,
        jwks_override=app_check_jwks_override,
    )
    if not app_check_res.ok:
        raise AiGuardError(
            status_code=401,
            code="app_check_required",
            message="앱 무결성 인증에 실패했어요. 최신 호통 앱에서 다시 시도해 주세요.",
            fallback_hint="none",
        )

    safe_ip = (client_ip or "unknown").strip()[:64]
    device_key = resolve_device_key(install_id, safe_ip)
    check_report_rate_limits(device_key=device_key, client_ip=safe_ip, now=now)
