"""호통 AI 안내(FAQ) 공용 로직: 유효 안내 조회, 검색 점수, 미답변 검색어 집계."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from models.ai_guide import AI_GUIDE_CATEGORIES, AiGuide, AiGuideMiss
from services.weather_kma import KST


logger = logging.getLogger(__name__)

MAX_GUIDE_RESULTS = 3
# 모델에 넘기는 안내 수와, 단어가 맞지 않아도 같은 주제라서 덧붙이는 본문의 길이 한도
MAX_GUIDE_CANDIDATES = 6
_MAX_TOPIC_EXTRA_CHARS = 1200
MISS_RETENTION_DAYS = 90
_MISS_QUERY_MAX_LENGTH = 80

# 질문 대부분에 들어 있어 안내를 구분하는 데 도움이 되지 않는 말
_STOP_WORDS = {
    "알려줘", "알려", "뭐야", "뭔가요", "어때", "어떻게", "언제", "있어", "있나요", "인가요",
    "인지", "해줘", "궁금", "대한", "관련", "호서대", "호서대학교", "호통", "질문", "정보", "안내",
}
_GENERIC_VEHICLE_RE = re.compile(
    r"(?:셔틀버스|셔틀|버스)(?:은|는|이|가|을|를|도|의|에|로|으로|에서|에서는|랑|이랑)?"
)
_OTHER_TRANSPORT_RE = re.compile(r"시내\s*버스|지하철|1호선|전철|택시|\d+\s*번")
_SHUTTLE_CATEGORIES = {"shuttle_fare", "boarding_rules", "shuttle_policy"}
# 비활성·미작성일 때 다른 카테고리로 대신 답하면 오답이 되기 쉬운 주제
STRICT_TOPICS = {"shuttle_fare", "boarding_rules", "academic_calendar"}
# 분실물·문의처 안내는 교통수단별 카테고리에 흩어져 있어 제목과 키워드로 모은다.
LOST_CONTACT_TOPIC = "lost_contact"
_LOST_CONTACT_RE = re.compile(r"분실|유실|잃어버|문의|연락처|고객센터|제보")


@dataclass(frozen=True)
class Guide:
    """DB 세션과 분리된 안내 1건. 커밋 뒤 다시 조회되거나 삭제돼도 한 턴 안에서 값이 유지된다."""

    id: int
    category: str
    title: str
    content: str
    keywords: tuple[str, ...]
    sort_order: int


def load_active_guides(db: Session, today: date) -> list[Guide]:
    """활성 상태이고 본문이 있으며 [today]가 노출 기간 안인 안내를 정렬 순서대로 반환한다."""
    rows = (
        db.query(AiGuide)
        .filter(
            AiGuide.is_active.is_(True),
            or_(AiGuide.valid_from.is_(None), AiGuide.valid_from <= today),
            or_(AiGuide.valid_until.is_(None), AiGuide.valid_until >= today),
        )
        .order_by(AiGuide.sort_order.asc(), AiGuide.id.asc())
        .all()
    )
    return [
        Guide(
            id=row.id,
            category=row.category,
            title=row.title or "",
            content=row.content.strip(),
            keywords=tuple(
                cleaned for k in (row.keywords or []) if (cleaned := str(k).strip().lower())
            ),
            sort_order=row.sort_order or 0,
        )
        for row in rows
        if (row.content or "").strip()
    ]


def load_active_guides_or_empty(db: Session, now: datetime) -> list[Guide]:
    """안내 조회가 실패해도 셔틀·날씨 같은 다른 질문은 계속 답할 수 있게 빈 목록으로 대신한다."""
    try:
        return load_active_guides(db, now.astimezone(KST).date())
    except SQLAlchemyError:
        logger.exception("Failed to load AI guides")
        db.rollback()
        return []


def guides_version_hash(guides: list[Guide]) -> str:
    """안내 내용이 바뀌거나 삭제·만료되면 달라지는 캐시 버전."""
    raw = "\x1f".join(f"{g.id}\x1e{g.category}\x1e{g.title}\x1e{g.content}" for g in guides)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in re.findall(r"[가-힣a-zA-Z0-9]+", (text or "").lower()):
        if len(tok) < 2 or tok in _STOP_WORDS or _GENERIC_VEHICLE_RE.fullmatch(tok):
            continue
        if tok not in out:
            out.append(tok)
    return out


def _overlaps(token: str, keyword: str) -> bool:
    # 노선 번호는 "24"가 "2024"에, "10"이 "1000"에 걸리지 않게 숫자 전체가 같을 때만 인정한다.
    if keyword.isdigit() or token.isdigit():
        return bool(set(re.findall(r"\d+", token)) & set(re.findall(r"\d+", keyword)))
    return token in keyword or keyword in token


def _token_weight(token: str, guide: Guide) -> int:
    weight = 0
    if any(_overlaps(token, kw) for kw in guide.keywords):
        weight += 4
    if token in guide.title.lower():
        weight += 3
    if token in guide.content.lower():
        weight += 1
    return weight


def search_guides(guides: list[Guide], *, text: str, topic: str) -> list[Guide]:
    """단어 일치 검색. 가장 잘 맞는 안내부터 반환한다.

    여러 안내에 흔한 단어일수록 점수를 낮추고, 단어가 하나도 맞지 않으면 topic이 같아도 제외한다.
    """
    asks_other_transport = bool(_OTHER_TRANSPORT_RE.search(text)) and "셔틀" not in text
    candidates = guides
    if asks_other_transport:
        candidates = [g for g in guides if g.category not in _SHUTTLE_CATEGORIES]
        if topic in _SHUTTLE_CATEGORIES:
            topic = ""
    if topic in STRICT_TOPICS:
        candidates = [g for g in candidates if g.category == topic]

    scores: dict[int, float] = {}
    for token in _tokenize(text):
        matched_count = sum(1 for g in guides if _token_weight(token, g))
        for g in candidates:
            weight = _token_weight(token, g)
            if weight:
                scores[g.id] = scores.get(g.id, 0.0) + weight / matched_count
    if not scores:
        return []

    ranked = sorted(
        (
            (scores[g.id] * (1.3 if g.category == topic else 1.0), g)
            for g in candidates
            if g.id in scores
        ),
        key=lambda item: (-item[0], item[1].sort_order, item[1].id),
    )
    cutoff = ranked[0][0] * 0.6
    return [g for score, g in ranked if score >= cutoff][:MAX_GUIDE_RESULTS]


def _in_topic(guide: Guide, topic: str) -> bool:
    if topic == LOST_CONTACT_TOPIC:
        return bool(_LOST_CONTACT_RE.search(" ".join((guide.title, *guide.keywords))))
    return guide.category == topic


def find_guides(guides: list[Guide], *, text: str, topic: str) -> tuple[list[Guide], list[Guide]]:
    """모델이 고른 주제와 질문의 단어로 안내를 찾아 (모델에 넘길 후보, 가장 잘 맞는 안내)를 반환한다.

    단어가 맞는 안내를 앞에 두고 같은 주제의 나머지를 덧붙인다. "지갑 놓고 내렸어"처럼 안내에 없는
    말로 물어도 후보에 들고, 그중 무엇이 답인지는 모델이 본문을 보고 고른다.
    """
    if _OTHER_TRANSPORT_RE.search(text) and "셔틀" not in text and topic in _SHUTTLE_CATEGORIES:
        topic = ""
    if topic == LOST_CONTACT_TOPIC:
        guides = [g for g in guides if _in_topic(g, topic)]
    best = search_guides(guides, text=text, topic=topic)
    candidates = list(best)
    extra_chars = 0
    for guide in guides:
        if guide in best or not _in_topic(guide, topic):
            continue
        extra_chars += len(guide.content)
        if len(candidates) >= MAX_GUIDE_CANDIDATES or extra_chars > _MAX_TOPIC_EXTRA_CHARS:
            break
        candidates.append(guide)
    return candidates, best or candidates[:1]


def sanitize_miss_query(raw: object) -> str:
    """검색어에서 이메일·URL·긴 숫자를 지우고 길이를 제한한다."""
    text = re.sub(r"\S+@\S+|https?://\S+", " ", str(raw or ""))
    text = re.sub(r"\d(?:[\s.\-]?\d){4,}", " ", text)
    text = re.sub(r"[^\w가-힣\s]", " ", text)
    return " ".join(text.split()).lower()[:_MISS_QUERY_MAX_LENGTH].strip()


def record_guide_miss(db: Session, *, query: object, topic: object, now: datetime) -> None:
    """답하지 못한 검색어의 횟수를 올린다. 실패해도 채팅 응답에는 영향을 주지 않는다."""
    cleaned = sanitize_miss_query(query)
    if len(cleaned) < 2:
        return
    try:
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        stmt = insert(AiGuideMiss).values(
            query=cleaned,
            topic=topic if topic in AI_GUIDE_CATEGORIES else None,
            count=1,
            first_seen_at=now,
            last_seen_at=now,
        )
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=[AiGuideMiss.query],
                set_={"count": AiGuideMiss.count + 1, "last_seen_at": now},
            )
        )
        db.query(AiGuideMiss).filter(
            AiGuideMiss.last_seen_at < now - timedelta(days=MISS_RETENTION_DAYS)
        ).delete(synchronize_session=False)
        db.commit()
    except SQLAlchemyError:
        logger.exception("Failed to record AI guide miss")
        db.rollback()
