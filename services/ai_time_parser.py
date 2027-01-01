from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta


KOREAN_HOUR_WORD_MAP: dict[str, int] = {
    "열두": 12,
    "열한": 11,
    "열": 10,
    "아홉": 9,
    "여덟": 8,
    "일곱": 7,
    "여섯": 6,
    "다섯": 5,
    "네": 4,
    "세": 3,
    "두": 2,
    "한": 1,
}

KOREAN_WEEKDAY_MAP: dict[str, int] = {
    "월": 0,
    "화": 1,
    "수": 2,
    "목": 3,
    "금": 4,
    "토": 5,
    "일": 6,
}

KOREAN_WEEKDAY_LABELS = ("월", "화", "수", "목", "금", "토", "일")


@dataclass(frozen=True)
class ResolvedKoreanDate:
    target_date: date
    explicit_weekday: int | None = None

    @property
    def date_str(self) -> str:
        return self.target_date.isoformat()

    @property
    def weekday(self) -> int:
        return self.target_date.weekday()


@dataclass(frozen=True)
class ShuttleQueryConstraints:
    resolved_date: ResolvedKoreanDate | None = None
    after_time: str | None = None
    before_time: str | None = None
    arrive_by: str | None = None
    offset_minutes: int | None = None
    buffer_minutes: int | None = None
    intent: str = "next"  # next | first | last | arriveBy | list


def weekday_korean(weekday: int) -> str:
    return KOREAN_WEEKDAY_LABELS[weekday % 7]


def normalize_place(raw: str) -> str:
    return re.sub(r"[\s\(\)\[\]\-·]", "", raw).lower()


# 모델이 장소 대신 적을 수 있는 "지금 있는 곳" 표현
_HERE_PATTERN = re.compile(r"^(?:여기|이곳|현위치|(?:현재|지금|내)위치|근처|주변|currentlocation)")


def is_here_word(raw: str | None) -> bool:
    return bool(_HERE_PATTERN.match(normalize_place(raw or "")))


def format_hm(dt: datetime) -> str:
    return f"{dt.hour:02d}:{dt.minute:02d}"


def format_date_label(target: date, now: datetime) -> str:
    today = now.date()
    diff = (target - today).days
    md = f"{target.month}월 {target.day}일({weekday_korean(target.weekday())})"
    if diff == 0:
        return f"오늘 · {md}"
    if diff == 1:
        return f"내일 · {md}"
    return md


def _infer_hour(
    raw_hour: int,
    period: str | None,
    *,
    now: datetime | None = None,
    infer_campus_am_pm: bool = False,
) -> int | None:
    if raw_hour < 0 or raw_hour > 23:
        return None
    if period in ("오후", "저녁", "밤", "낮"):
        if period == "낮" and raw_hour == 12:
            return 12
        return raw_hour + 12 if raw_hour < 12 else raw_hour
    if period in ("오전", "아침", "새벽"):
        return 0 if raw_hour == 12 else raw_hour
    if raw_hour >= 13 or raw_hour == 0:
        return raw_hour
    if infer_campus_am_pm and 1 <= raw_hour <= 7:
        if now is not None and now.hour < raw_hour:
            return raw_hour
        return raw_hour + 12
    if infer_campus_am_pm and now is not None and 8 <= raw_hour <= 11:
        if now.hour >= 13 and (raw_hour + 12) <= 23:
            return raw_hour + 12
    return raw_hour


# 글에 적힌 시각("14:05", "오후 2시 반", "두 시"). "2시간"은 제외한다.
CLOCK_PATTERN = re.compile(
    r"(?:(오전|오후|아침|저녁|밤|새벽|낮)\s*)?"
    r"(?:(\d{1,2})\s*:\s*(\d{2})"
    r"|(\d{1,2})\s*시(?!간)(?:\s*(반|(\d{1,2})\s*분))?"
    r"|(열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?!간)(?:\s*(반|(\d{1,2})\s*분))?)"
)


def parse_korean_clock(
    base_day: date | datetime,
    raw: str | None,
    *,
    now: datetime | None = None,
    infer_campus_am_pm: bool = False,
) -> datetime | None:
    if not raw or not raw.strip():
        return None
    day = base_day.date() if isinstance(base_day, datetime) else base_day
    tz = base_day.tzinfo if isinstance(base_day, datetime) else (now.tzinfo if now else None)
    text = raw.strip()

    # HH:mm 또는 HH:mm:ss
    m_colon = re.search(r"(?:(오전|오후|아침|저녁|밤|새벽|낮)\s*)?(\d{1,2})\s*:\s*(\d{2})(?::(\d{2}))?", text)
    if m_colon:
        period = m_colon.group(1)
        hour_str = m_colon.group(2)
        # "05:16", "10:00"처럼 두 자리 24시간 HH:mm 표기는 그대로 유지하고,
        # 사용자가 쓴 "3:30", "4:00" 같은 한 자리 시각은 캠퍼스 오후 추론을 유지한다.
        is_explicit_24h = period is None and len(hour_str) == 2
        h = (
            int(hour_str)
            if is_explicit_24h
            else _infer_hour(
                int(hour_str),
                period,
                now=now,
                infer_campus_am_pm=infer_campus_am_pm,
            )
        )
        minute = int(m_colon.group(3))
        if h is not None and 0 <= h <= 23 and 0 <= minute <= 59:
            return datetime(day.year, day.month, day.day, h, minute, tzinfo=tz)

    # 숫자 시 ("3시", "2시 반", "오후 4시 15분")
    m_num = re.search(
        r"(?:(오전|오후|아침|저녁|밤|새벽|낮)\s*)?(\d{1,2})\s*시(?!간)(?:\s*(반|(\d{1,2})\s*분))?",
        text,
    )
    if m_num:
        h = _infer_hour(
            int(m_num.group(2)),
            m_num.group(1),
            now=now,
            infer_campus_am_pm=infer_campus_am_pm,
        )
        minute = 30 if m_num.group(3) == "반" else (int(m_num.group(4)) if m_num.group(4) else 0)
        if h is not None and 0 <= minute <= 59:
            return datetime(day.year, day.month, day.day, h, minute, tzinfo=tz)

    # 한글 시 ("세 시", "두 시 반")
    m_word = re.search(
        r"(?:(오전|오후|아침|저녁|밤|새벽|낮)\s*)?(열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?!간)(?:\s*(반|(\d{1,2})\s*분))?",
        text,
    )
    if m_word:
        word_h = KOREAN_HOUR_WORD_MAP.get(m_word.group(2))
        if word_h is not None:
            h = _infer_hour(
                word_h,
                m_word.group(1),
                now=now,
                infer_campus_am_pm=infer_campus_am_pm,
            )
            minute = 30 if m_word.group(3) == "반" else (int(m_word.group(4)) if m_word.group(4) else 0)
            if h is not None and 0 <= minute <= 59:
                return datetime(day.year, day.month, day.day, h, minute, tzinfo=tz)
    return None


def parse_korean_duration_minutes(text: str) -> int | None:
    if re.search(r"(?:^|[^가-힣0-9])반\s*시간", text):
        return 30
    m_full = re.search(r"(\d{1,2})\s*시간(?:\s*(반|(\d{1,2})\s*분))?", text)
    if m_full:
        hours = int(m_full.group(1))
        extra = 30 if m_full.group(2) == "반" else (int(m_full.group(3)) if m_full.group(3) else 0)
        return hours * 60 + extra
    m_word_h = re.search(
        r"(열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시간(?:\s*(반|(\d{1,2})\s*분))?",
        text,
    )
    if m_word_h:
        hours = KOREAN_HOUR_WORD_MAP[m_word_h.group(1)]
        extra = 30 if m_word_h.group(2) == "반" else (int(m_word_h.group(3)) if m_word_h.group(3) else 0)
        return hours * 60 + extra
    m_min = re.search(r"(\d{1,3})\s*분", text)
    if m_min:
        return int(m_min.group(1))
    return None


def resolve_korean_date(text: str, now: datetime) -> ResolvedKoreanDate | None:
    if not text or not text.strip():
        return None
    today = now.date()

    # 1) YYYY-MM-DD
    m_iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if m_iso:
        try:
            d = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            # 연말에 모델이 "1월 1일"을 올해로 적는 일이 있어 "M월 D일"과 같은 기준으로 내년으로 본다.
            if d.year == today.year and (d - today).days < -30:
                d = d.replace(year=d.year + 1)
            return ResolvedKoreanDate(target_date=d)
        except ValueError:
            pass

    # 2) M월 D일
    m_md = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)
    if m_md:
        month, day_num = int(m_md.group(1)), int(m_md.group(2))
        year = today.year
        try:
            candidate = date(year, month, day_num)
            if (candidate - today).days < -30:
                candidate = date(year + 1, month, day_num)
            return ResolvedKoreanDate(target_date=candidate)
        except ValueError:
            pass

    # 3) 상대 날짜 ("끝낼", "보낼"처럼 다른 단어 안의 '낼'은 제외)
    if re.search(r"글피", text):
        return ResolvedKoreanDate(target_date=today + timedelta(days=3))
    if re.search(r"모레|낼\s*모레", text):
        return ResolvedKoreanDate(target_date=today + timedelta(days=2))
    if re.search(r"내일|담날|(?<![가-힣])낼(?=은|도|부터|까지|이|만|에|\s|[?!.,~]|$)", text):
        return ResolvedKoreanDate(target_date=today + timedelta(days=1))
    if re.search(r"오늘|금일", text):
        return ResolvedKoreanDate(target_date=today)

    # 4) 요일 ("다음 주 수요일", "이번 주 토요일", "토요일", "금욜", "담주 월욜")
    m_wd = re.search(r"(?:(이번\s*주|금주|다음\s*주|차주|담\s*주)\s*)?([월화수목금토일])\s*(?:요일|욜)", text)
    if m_wd:
        week_mod = (m_wd.group(1) or "").replace(" ", "")
        target_wd = KOREAN_WEEKDAY_MAP[m_wd.group(2)]
        monday_of_this_week = today - timedelta(days=today.weekday())
        if week_mod in ("다음주", "차주", "담주"):
            target = monday_of_this_week + timedelta(days=7 + target_wd)
        elif week_mod in ("이번주", "금주"):
            target = monday_of_this_week + timedelta(days=target_wd)
        else:
            delta = (target_wd - today.weekday()) % 7
            target = today + timedelta(days=delta)
        return ResolvedKoreanDate(target_date=target, explicit_weekday=target_wd)

    if "주말" in text:
        delta = (5 - today.weekday()) % 7
        return ResolvedKoreanDate(target_date=today + timedelta(days=delta), explicit_weekday=5)

    return None


def parse_shuttle_constraints(user_message: str, now: datetime) -> ShuttleQueryConstraints:
    if not user_message or not user_message.strip():
        return ShuttleQueryConstraints()

    resolved_date = resolve_korean_date(user_message, now)
    base_day = resolved_date.target_date if resolved_date else now.date()
    is_today = base_day == now.date()

    # 의도 판별
    intent = "next"
    if re.search(r"막차|마지막\s*(?:차|셔틀|버스|지하철|전철|열차)|제일\s*늦은", user_message):
        intent = "last"
    elif re.search(r"첫차|첫\s*(?:차|셔틀|버스|지하철|전철|열차)|제일\s*빠른\s*첫", user_message):
        intent = "first"
    elif re.search(r"전체|다\s*알려|모두|전부|몇\s*대|몇\s*편|시간표\s*전부", user_message):
        intent = "list"

    after_time: str | None = None
    before_time: str | None = None
    arrive_by: str | None = None
    offset_minutes: int | None = None
    buffer_minutes: int | None = None

    # 1) "2시 수업 75분짜리 끝나고" 형태
    m_sched_class = re.search(
        r"((?:오전|오후|아침|저녁|낮)?\s*(?:\d{1,2}\s*시(?:\s*(?:반|\d{1,2}\s*분))?|(?:열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?:\s*(?:반|\d{1,2}\s*분))?))\s*(?:수업|강의|미팅|일정)\s*([가-힣\d\s]+?)\s*(?:짜리\s*)?(?:끝나고|마치고|후에|뒤에)",
        user_message,
    )
    if m_sched_class:
        start_dt = parse_korean_clock(
            datetime(base_day.year, base_day.month, base_day.day, tzinfo=now.tzinfo),
            m_sched_class.group(1),
            now=now,
            infer_campus_am_pm=True,
        )
        dur = parse_korean_duration_minutes(m_sched_class.group(2))
        if start_dt and dur:
            after_dt = start_dt + timedelta(minutes=dur)
            after_time = format_hm(after_dt)
            offset_minutes = dur

    # 2) "15분 걸리는데", "75분 수업 끝나고", "5시간 뒤에 수업 끝나는데", "다섯 시간 반 후"
    if after_time is None and is_today:
        m_rel = re.search(
            r"(반\s*시간|(?:\d{1,2}\s*시간(?:\s*(?:반|\d{1,2}\s*분))?)|(?:(?:열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시간(?:\s*(?:반|\d{1,2}\s*분))?)|(?:\d{1,3}\s*분))\s*(?:정도|쯤|가량)?\s*(?:짜리\s*)?(?:(?:수업|강의|시험|회의|점심|밥|준비)\s*)?(?:걸리|걸려|소요|뒤|후|있다가|끝나고|끝나면|마치고|나가|출발)",
            user_message,
        )
        if m_rel:
            dur = parse_korean_duration_minutes(m_rel.group(1))
            if dur and 1 <= dur <= 720:
                after_time = format_hm(now + timedelta(minutes=dur))
                offset_minutes = dur

    # 3) 도착 마감 + 버퍼 ("2시 반 KTX 10분 전까지 도착")
    m_arrive_buf = re.search(
        r"((?:오전|오후|아침|저녁|낮)?\s*(?:\d{1,2}\s*:\s*\d{2}|\d{1,2}\s*시(?:\s*(?:반|\d{1,2}\s*분))?|(?:열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?:\s*(?:반|\d{1,2}\s*분))?))[^,.\n]{0,20}?(\d{1,2})\s*분\s*전(?:까지|에)?\s*(?:도착|가려면|타려면)",
        user_message,
    )
    if m_arrive_buf:
        target_dt = parse_korean_clock(
            datetime(base_day.year, base_day.month, base_day.day, tzinfo=now.tzinfo),
            m_arrive_buf.group(1),
            now=now,
            infer_campus_am_pm=True,
        )
        buf = int(m_arrive_buf.group(2))
        if target_dt and 1 <= buf <= 120:
            arrive_by = format_hm(target_dt - timedelta(minutes=buf))
            buffer_minutes = buf
            intent = "arriveBy"

    # 4) 일반 도착 마감 ("3시까지 천안아산역 도착하려면")
    if arrive_by is None:
        m_arrive = re.search(
            r"((?:오전|오후|아침|저녁|낮)?\s*(?:\d{1,2}\s*:\s*\d{2}|\d{1,2}\s*시(?:\s*(?:반|\d{1,2}\s*분))?|(?:열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?:\s*(?:반|\d{1,2}\s*분))?))\s*(?:까지|전에|이전(?:까지|에)?)[^,.\n]{0,18}?(?:도착|가야|들어가야|수업|기차|ktx)",
            user_message,
            re.IGNORECASE,
        )
        if m_arrive:
            target_dt = parse_korean_clock(
                datetime(base_day.year, base_day.month, base_day.day, tzinfo=now.tzinfo),
                m_arrive.group(1),
                now=now,
                infer_campus_am_pm=True,
            )
            if target_dt:
                arrive_by = format_hm(target_dt)
                intent = "arriveBy"

    # 5) 명시적 "N시 이후 / N시 이전"
    if after_time is None:
        m_after = re.search(
            r"((?:오전|오후|아침|저녁|낮)?\s*(?:\d{1,2}\s*:\s*\d{2}|\d{1,2}\s*시(?:\s*(?:반|\d{1,2}\s*분))?|(?:열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?:\s*(?:반|\d{1,2}\s*분))?))\s*(?:이후|부터|지나고|넘어서)",
            user_message,
        )
        if m_after:
            dt = parse_korean_clock(
                datetime(base_day.year, base_day.month, base_day.day, tzinfo=now.tzinfo),
                m_after.group(1),
                now=now,
                infer_campus_am_pm=True,
            )
            if dt:
                after_time = format_hm(dt)

    if arrive_by is None and before_time is None:
        m_before = re.search(
            r"((?:오전|오후|아침|저녁|낮)?\s*(?:\d{1,2}\s*:\s*\d{2}|\d{1,2}\s*시(?:\s*(?:반|\d{1,2}\s*분))?|(?:열두|열한|열|아홉|여덟|일곱|여섯|다섯|네|세|두|한)\s*시(?:\s*(?:반|\d{1,2}\s*분))?))\s*(?:이전|전(?:에|까지)?|까지)",
            user_message,
        )
        if m_before:
            dt = parse_korean_clock(
                datetime(base_day.year, base_day.month, base_day.day, tzinfo=now.tzinfo),
                m_before.group(1),
                now=now,
                infer_campus_am_pm=True,
            )
            if dt:
                before_time = format_hm(dt)

    return ShuttleQueryConstraints(
        resolved_date=resolved_date,
        after_time=after_time,
        before_time=before_time,
        arrive_by=arrive_by,
        offset_minutes=offset_minutes,
        buffer_minutes=buffer_minutes,
        intent=intent,
    )


def build_turn_date_time_hint(user_message: str, now: datetime) -> str | None:
    c = parse_shuttle_constraints(user_message, now)
    hints: list[str] = []
    if c.resolved_date is not None:
        d = c.resolved_date
        hints.append(f"조회 날짜: {d.date_str}({weekday_korean(d.weekday)})")
    if c.after_time is not None and c.offset_minutes is not None:
        hints.append(f"계산 기준: {c.after_time} 이후 출발")
    if c.arrive_by is not None:
        hints.append(f"도착 마감: {c.arrive_by} 이전 도착")
    return " · ".join(hints) if hints else None
