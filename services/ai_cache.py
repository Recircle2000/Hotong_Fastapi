from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from models.notice import Notice
from services.weather_kma import KST
from utils.redis_client import get_cache, set_cache


WEATHER_CACHE_TTL_SECONDS = 15 * 60  # 15분
NOTICE_CACHE_TTL_SECONDS = 30 * 60   # 30분

_WEATHER_ONLY_PATTERN = re.compile(
    r"(?:날씨|기온|온도|우산|비\s*(?:와|오|올|내려|예보|소식)|예보|더워|추워)"
)
_NOTICE_ONLY_PATTERN = re.compile(r"(?:최근\s*)?공지(?:사항)?")
_TRANSPORT_PATTERN = re.compile(r"셔틀|시내버스|버스|지하철|1호선|전철|택시|첫차|막차|시간표")


def build_public_cache_key(
    *,
    db: Session,
    message: str,
    history_len: int,
    campus: str,
    now: datetime,
) -> tuple[str | None, int]:
    """전교생이 공유해도 안전한 단순 질문(날씨·최신 공지)에 대해서만 캐시 키와 TTL을 반환한다.

    대화 히스토리가 있거나, 교통 질문이 섞여 있거나, 키워드 검색 공지면 캐시하지 않는다.
    """
    if history_len > 0:
        return None, 0

    text = message.strip()
    if not text or len(text) > 60 or _TRANSPORT_PATTERN.search(text):
        return None, 0

    # 1) 단순 날씨 질문 (15분 버킷)
    if _WEATHER_ONLY_PATTERN.search(text) and not _NOTICE_ONLY_PATTERN.search(text):
        target_campus = "천안" if ("천안" in text or "천캠" in text) else (
            "아산" if ("아산" in text or "아캠" in text) else campus
        )
        # 특정 미래 날짜/요일 질문은 15분 현재 날씨 캐시에서 제외
        if re.search(r"내일|모레|주말|요일|\d+일", text):
            return None, 0
        dt = now.astimezone(KST)
        bucket = dt.minute // 15
        key = f"ai:cache:weather:{target_campus}:{dt.strftime('%Y%m%d%H')}:{bucket}"
        return key, WEATHER_CACHE_TTL_SECONDS

    # 2) 키워드 없는 최신 공지 질문 (최신 공지 ID를 키에 넣어 새 공지 등록 시 자동 무효화)
    if _NOTICE_ONLY_PATTERN.search(text) and not _WEATHER_ONLY_PATTERN.search(text):
        stripped = re.sub(
            r"(?:최근|최신|오늘|학교|호서대(?:학교)?|호통|공지사항|공지|알려줘|보여줘|뭐|있어|있나|있나요|좀|해줘|[?!.,~\s])",
            "",
            text,
        )
        if not stripped:
            latest_id = (
                db.query(Notice.id)
                .order_by(Notice.is_pinned.desc(), Notice.created_at.desc())
                .limit(1)
                .scalar()
            )
            key = f"ai:cache:notices:latest:{latest_id or 0}"
            return key, NOTICE_CACHE_TTL_SECONDS

    return None, 0


def get_cached_ai_response(cache_key: str | None) -> dict[str, Any] | None:
    if not cache_key:
        return None
    cached = get_cache(cache_key)
    return cached if isinstance(cached, dict) else None


def set_cached_ai_response(cache_key: str | None, payload: dict[str, Any], ttl: int) -> None:
    if not cache_key or ttl <= 0:
        return
    set_cache(cache_key, payload, expire=ttl)
