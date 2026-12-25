from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from models.emergency_notice import EmergencyNotice
from models.notice import Notice
from models.shuttle import ShuttleStation
from services.ai_guides import guides_version_hash, load_active_guides_or_empty
from services.ai_tools import ToolExecutionResult
from services.weather_kma import KST
from utils.redis_client import get_cache, set_cache


WEATHER_CACHE_TTL_SECONDS = 15 * 60  # 15분
NOTICE_CACHE_TTL_SECONDS = 30 * 60   # 30분
GUIDE_CACHE_TTL_SECONDS = 6 * 60 * 60  # 6시간

# v2: 다른 주제의 답이 섞여 저장됐을 수 있는 이전 안내 캐시를 쓰지 않는다.
_GUIDE_KEY_PREFIX = "ai:cache:guide:v2:"
_STATIONS_KEY_PREFIX = "ai:cache:stations:all:"
_WEATHER_KEY_PREFIX = "ai:cache:weather:"
_NOTICES_KEY_PREFIX = "ai:cache:notices:latest:"

_WEATHER_ONLY_PATTERN = re.compile(
    r"(?:날씨|기온|온도|우산|비\s*(?:와|오|올|내려|예보|소식)|예보|더워|추워)"
)
# 현재 날씨로 확정되는 문장만 공용 캐시를 쓴다. (미래 날짜/요일/시간대가 섞인 질문 방지)
# ReDoS(지수 백트래킹)를 막기 위해 fullmatch((?:...)+) 대신 re.sub(..., "", text) == "" 선형 검사를 쓴다.
_WEATHER_STRIP_PATTERN = re.compile(
    r"호서대학교|호서대|호서|아산캠퍼스|천안캠퍼스|아산캠|천안캠|아산|천안|아캠|천캠|"
    r"캠퍼스|학교|오늘|지금|현재|요즘|여기|거기|기온|온도|날씨|우산|챙겨야|챙길까|써야|쓸까|"
    r"비\s*(?:와요|오나|오는지|오니|올까|소식|와)|더워요|더워|추워요|추워|맑아요|맑아|흐려요|흐려|"
    r"어때요|어때|어떻니|어떨까|알려줘요|알려주세요|알려줘|궁금해요|궁금해|"
    r"인가요|이에요|예요|에요|뭐야|이야|이지|야|지|요|은|는|이|가|을|를|좀|[\s?!.,~]"
)
_WEATHER_TIME_WORD_BLOCK = re.compile(
    r"내일|낼|모레|글피|다음\s*주|차주|이번\s*주|주말|요일|\d+\s*일|\d+\s*시|\d{1,2}:\d{2}|"
    r"오전|오후|아침|점심|저녁|밤|새벽|낮|이따|나중|퇴근|하교|등교|출근|내년|다음\s*달"
)
_NOTICE_ONLY_PATTERN = re.compile(r"(?:최근\s*)?공지(?:사항)?")
_TRANSPORT_PATTERN = re.compile(r"셔틀|시내버스|버스|지하철|1호선|전철|택시|첫차|막차|시간표")
# 요금·탑승 방법은 아래 단어만으로 이루어진 질문일 때만 공용 캐시를 쓴다.
# 장소·조건("외부인도", "잔액 부족하면")이나 "얼마나 남았어"처럼 다른 뜻이 섞이면 캐시하지 않는다.
_GUIDE_FILLER = (
    r"호서대학교|호서대|학교|셔틀버스|셔틀|버스|알려줘요|알려주세요|알려줘|궁금해요|궁금해|"
    r"인가요|이에요|예요|에요|이야|이지|야|지|요|은|는|이|가|을|를|좀|뭐|[\s?!.,~]"
)
_GUIDE_FARE_STRIP_PATTERN = re.compile(rf"요금|가격|얼마|{_GUIDE_FILLER}")
_GUIDE_BOARDING_STRIP_PATTERN = re.compile(
    rf"탑승\s*조건|탑승\s*방법|타는\s*방법|타는\s*법|어떻게\s*타|{_GUIDE_FILLER}"
)
_GUIDE_ALL_STATIONS_PATTERN = re.compile(r"(?:모든|전체|전부)\s*(?:셔틀\s*)?정류장(?:\s*위치)?|^(?:호서대\s*)?셔틀(?:\s*버스)?\s*정류장(?:\s*위치)?\s*(?:알려줘|보여줘|어디야|어디\s*있어|목록)?[?!.\s]*$")
_GUIDE_MULTI_TOPIC_BLOCK = re.compile(
    r"시내버스|지하철|1호선|전철|택시|시간표|언제|몇\s*시|첫차|막차|이랑|랑\s|그리고|같이|함께|말고|대신|학사|개강|종강|분실물"
)


def _guide_cache_tag(text: str) -> str | None:
    if "셔틀" not in text:
        return None
    if re.search(r"요금|가격|얼마", text) and not _GUIDE_FARE_STRIP_PATTERN.sub("", text):
        return "shuttle_fare"
    if re.search(r"탑승|타", text) and not _GUIDE_BOARDING_STRIP_PATTERN.sub("", text):
        return "boarding_rules"
    return None


def _weather_cache_intent(text: str) -> str:
    if re.search(r"우산|비", text):
        return "umbrella"
    if "더워" in text:
        return "hot"
    if "추워" in text:
        return "cold"
    return "general"


def is_cacheable_result(
    cache_key: str,
    tool_runs: Sequence[tuple[str, ToolExecutionResult]],
    cards: list[dict[str, Any]],
) -> bool:
    """실행한 도구와 카드가 캐시 키의 주제와 정확히 맞을 때만 전교생 공용 캐시에 저장한다."""
    if len(tool_runs) != 1:
        return False
    tool_name, result = tool_runs[0]
    if cache_key.startswith(_GUIDE_KEY_PREFIX):
        tag = cache_key.removeprefix(_GUIDE_KEY_PREFIX).split(":", 1)[0]
        return (
            tool_name == "get_campus_guide"
            and not cards
            and any(g.category == tag for g in result.guides)
        )
    if len(cards) != 1:
        return False
    card = cards[0]
    card_type = card.get("type")
    if cache_key.startswith(_STATIONS_KEY_PREFIX):
        return card_type == "shuttle_stations" and not card.get("query")
    if cache_key.startswith(_WEATHER_KEY_PREFIX):
        campus = cache_key.removeprefix(_WEATHER_KEY_PREFIX).split(":", 1)[0]
        return card_type == "weather" and card.get("campus") == campus
    if cache_key.startswith(_NOTICES_KEY_PREFIX):
        return card_type == "notices" and not card.get("keyword")
    return False


def _stations_version_hash(db: Session) -> str:
    rows = (
        db.query(
            ShuttleStation.id,
            ShuttleStation.name,
            ShuttleStation.description,
            ShuttleStation.image_url,
        )
        .filter(ShuttleStation.is_active.is_(True))
        .order_by(ShuttleStation.id.asc())
        .all()
    )
    raw = "|".join(f"{r[0]}:{r[1]}:{r[2] or ''}:{r[3] or ''}" for r in rows)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _notices_version_hash(db: Session, now: datetime) -> str:
    rows = (
        db.query(Notice.id, Notice.is_pinned, Notice.title, Notice.content, Notice.created_at)
        .order_by(Notice.is_pinned.desc(), Notice.created_at.desc())
        .limit(10)
        .all()
    )
    now_naive = now.astimezone(KST).replace(tzinfo=None)
    emergencies = (
        db.query(EmergencyNotice.id, EmergencyNotice.title, EmergencyNotice.content, EmergencyNotice.end_at)
        .filter(EmergencyNotice.end_at >= now_naive)
        .order_by(EmergencyNotice.id.desc())
        .limit(10)
        .all()
    )
    parts = [f"N:{r[0]}:{int(bool(r[1]))}:{r[2]}:{r[3] or ''}:{r[4]}" for r in rows]
    parts.extend(f"E:{e[0]}:{e[1]}:{e[2] or ''}:{e[3]}" for e in emergencies)
    raw = "|".join(parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def build_public_cache_key(
    *,
    db: Session,
    message: str,
    history_len: int,
    campus: str,
    now: datetime,
    recent_context: str | None = None,
) -> tuple[str | None, int]:
    """전교생이 공유해도 안전한 단순 질문(날씨·최신 공지·정형 셔틀 안내)에 대해서만 캐시 키와 TTL을 반환한다.

    대화 히스토리나 클라이언트 직전 맥락(recent_context)이 있거나, 복합 질문이면 캐시하지 않는다.
    """
    if history_len > 0 or (recent_context and recent_context.strip()):
        return None, 0

    text = message.strip()
    if not text or len(text) > 60:
        return None, 0

    # 0) 단독 정형 안내(셔틀 요금/탑승조건) 및 전체 정류장 위치
    #    (복합 질문·타 수단 오적중을 막고, 대시보드 수정 시 버전 키 변경으로 자동 무효화)
    if (
        not _WEATHER_ONLY_PATTERN.search(text)
        and not _NOTICE_ONLY_PATTERN.search(text)
        and not _GUIDE_MULTI_TOPIC_BLOCK.search(text)
    ):
        if _GUIDE_ALL_STATIONS_PATTERN.search(text) and not re.search(
            r"요금|얼마|가격|탑승\s*(?:조건|방법)|어떻게\s*타|교통카드", text
        ):
            ver = _stations_version_hash(db)
            return f"{_STATIONS_KEY_PREFIX}{ver}", GUIDE_CACHE_TTL_SECONDS

        guide_tag = _guide_cache_tag(text)
        if guide_tag is not None:
            guides = load_active_guides_or_empty(db, now)
            if any(g.category == guide_tag for g in guides):
                key = f"{_GUIDE_KEY_PREFIX}{guide_tag}:{guides_version_hash(guides)}"
                return key, GUIDE_CACHE_TTL_SECONDS

    if _TRANSPORT_PATTERN.search(text):
        return None, 0

    # 1) 현재 날씨 질문만 선형 허용 목록 검사로 캐시 (15분 버킷, 질문 의도별 키 분리)
    if (
        _WEATHER_ONLY_PATTERN.search(text)
        and not _NOTICE_ONLY_PATTERN.search(text)
        and not _WEATHER_TIME_WORD_BLOCK.search(text)
        and not _WEATHER_STRIP_PATTERN.sub("", text)
    ):
        target_campus = "천안" if ("천안" in text or "천캠" in text) else (
            "아산" if ("아산" in text or "아캠" in text) else campus
        )
        intent = _weather_cache_intent(text)
        dt = now.astimezone(KST)
        bucket = dt.minute // 15
        key = f"{_WEATHER_KEY_PREFIX}{target_campus}:{intent}:{dt.strftime('%Y%m%d%H')}:{bucket}"
        return key, WEATHER_CACHE_TTL_SECONDS

    # 2) 키워드 없는 최신 공지 질문 (공지 내용 해시·활성 긴급공지를 키에 넣어 변경 시 자동 무효화)
    if _NOTICE_ONLY_PATTERN.search(text) and not _WEATHER_ONLY_PATTERN.search(text):
        stripped = re.sub(
            r"(?:최근|최신|오늘|학교|호서대(?:학교)?|호통|공지사항|공지|알려줘|보여줘|뭐|있어|있나|있나요|좀|해줘|[?!.,~\s])",
            "",
            text,
        )
        if not stripped:
            ver = _notices_version_hash(db, now)
            key = f"{_NOTICES_KEY_PREFIX}{ver}"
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
