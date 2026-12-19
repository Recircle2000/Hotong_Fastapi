"""기상청 예보 API(공공데이터포털) 호출과 응답 해석.

여기서는 "언제 어떤 발표분이 있는가"와 "받은 값을 어떻게 읽는가"만 다룬다.
저장·재시도는 services/weather_store.py, 화면용 조립은 services/weather_view.py가 맡는다.

근거 문서(2026-12-19 확인)
- 단기예보 조회서비스 https://www.data.go.kr/data/15084084/openapi.do (활용가이드 2026-10-19판)
- 중기예보 조회서비스 https://www.data.go.kr/data/15059468/openapi.do (활용가이드 2026-11-27판)
- 두 서비스 모두 개발계정 신청 가능 트래픽은 10,000건이다. 이 모듈은 하루 110~120건쯤 쓴다.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

KST = ZoneInfo("Asia/Seoul")
KMA_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
SHORT_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
MID_BASE_URL = "https://apis.data.go.kr/1360000/MidFcstInfoService"
ROWS_PER_PAGE = 1000
MAX_PAGES = 5


@dataclass(frozen=True)
class Campus:
    code: str
    latitude: float
    longitude: float
    nx: int
    ny: int
    mid_temperature_region: str


# 좌표는 OpenStreetMap의 캠퍼스 위치다. 격자는 활용가이드의 변환식(Lambert Conformal Conic,
# 지구반경 6371.00877km, 격자 5km, 표준위도 30·60도, 기준점 126E 38N = (43, 136))으로 구했다.
# 활용가이드의 행정구역 격자표는 읍·동 대표점 기준이라(배방읍 62,110) 캠퍼스 위치로 직접 계산한다.
# 변환식은 tests/test_weather.py에서 활용가이드 예제(126.929810E 37.488201N → 59,125)와 함께 검증한다.
# 중기기온 구역은 활용가이드 별첨 "중기기온예보구역코드(2025.12)"의 아산·천안이다.
CAMPUSES: dict[str, Campus] = {
    "asan": Campus("asan", 36.7349700, 127.0757964, 62, 109, "11C20302"),
    "cheonan": Campus("cheonan", 36.8275636, 127.1831356, 64, 111, "11C20301"),
}
# 중기육상예보는 "대전, 세종, 충청남도"가 한 구역이라 두 캠퍼스가 같은 값을 쓴다.
MID_LAND_REGION = "11C20000"

OBSERVATION = "observation"  # 초단기실황
ULTRA = "ultra"  # 초단기예보
SHORT = "short"  # 단기예보
MID_LAND = "mid_land"  # 중기육상예보
MID_TEMPERATURE = "mid_temperature"  # 중기기온


@dataclass(frozen=True)
class IssueSchedule:
    """발표 시각(hours × minute)과, 발표 뒤 API에 올라올 때까지의 시간."""

    hours: tuple[int, ...]
    minute: int
    delay: timedelta


_EVERY_HOUR = tuple(range(24))
# API 제공 시각은 활용가이드 기준 실황 +10분, 초단기예보 +15분, 단기예보 +10분이다.
# 정각에 몰리거나 조금 늦게 올라오는 경우를 피하려고 2분을 더 기다린다.
# 중기예보는 2026-11-26부터 06시 발표가 없어지고 18시 하루 한 번이다. 제공 시각은 문서에 없어
# 단기예보와 같게 두고, 아직 없으면 재시도로 받는다.
SCHEDULES: dict[str, IssueSchedule] = {
    OBSERVATION: IssueSchedule(_EVERY_HOUR, 0, timedelta(minutes=12)),
    ULTRA: IssueSchedule(_EVERY_HOUR, 30, timedelta(minutes=17)),
    SHORT: IssueSchedule((2, 5, 8, 11, 14, 17, 20, 23), 0, timedelta(minutes=12)),
    MID_LAND: IssueSchedule((18,), 0, timedelta(minutes=12)),
    MID_TEMPERATURE: IssueSchedule((18,), 0, timedelta(minutes=12)),
}


class WeatherFetchError(Exception):
    """기상청 API에서 값을 받지 못했다. 메시지에 URL이나 키를 넣지 않는다."""


class WeatherNoDataError(WeatherFetchError):
    """요청한 발표분이 아직 없다."""


class _RedactServiceKey(logging.Filter):
    """httpx는 INFO 로그에 요청 URL 전체를 남긴다. 로그 수준이 바뀌어도 인증키가 남지 않게 가린다."""

    _pattern = re.compile(r"(servicekey=)[^&\s\"']+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = self._pattern.sub(r"\1***", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


logging.getLogger("httpx").addFilter(_RedactServiceKey())


# ── 발표 시각 ─────────────────────────────────────────────────────────────


def latest_issue(product: str, now: datetime) -> datetime:
    """now에 API로 받을 수 있는 가장 최근 발표 시각(KST). 자정 직후에는 전날 발표분이 된다."""
    schedule = SCHEDULES[product]
    reference = now.astimezone(KST) - schedule.delay
    for days_ago in (0, 1):
        day = reference.date() - timedelta(days=days_ago)
        for hour in reversed(schedule.hours):
            issue = datetime(day.year, day.month, day.day, hour, schedule.minute, tzinfo=KST)
            if issue <= reference:
                return issue
    raise AssertionError("발표 시각이 하루에 한 번 이상 있어야 합니다.")


def previous_issue(product: str, issue: datetime) -> datetime:
    return latest_issue(product, issue + SCHEDULES[product].delay - timedelta(minutes=1))


def next_issue_available_at(product: str, now: datetime) -> datetime:
    """다음 발표분을 받을 수 있게 되는 시각."""
    schedule = SCHEDULES[product]
    local = now.astimezone(KST)
    for days_ahead in (-1, 0, 1):
        day = local.date() + timedelta(days=days_ahead)
        for hour in schedule.hours:
            available = datetime(day.year, day.month, day.day, hour, schedule.minute, tzinfo=KST) + schedule.delay
            if available > local:
                return available
    raise AssertionError("발표 시각이 하루에 한 번 이상 있어야 합니다.")


# ── 값 해석 ───────────────────────────────────────────────────────────────

_SKY_CONDITIONS = {1: "clear", 3: "partly_cloudy", 4: "cloudy"}
# 5 빗방울, 6 빗방울눈날림, 7 눈날림은 초단기에만 있다.
_PRECIPITATION_TYPES = {
    0: "none", 1: "rain", 2: "sleet", 3: "snow", 4: "shower", 5: "rain", 6: "sleet", 7: "snow",
}
_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")


def parse_number(value: object) -> float | None:
    """숫자 값. 비었거나 활용가이드의 결측값(+900 이상, -900 이하)이면 None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    if number != number or number >= 900 or number <= -900:
        return None
    return number


def parse_amount(value: object, unit: str) -> tuple[float | None, str | None]:
    """예보의 강수량(mm)·적설(cm)을 (아래 끝값, 표시 문자열)로 읽는다.

    - "강수없음"·"적설없음"·"-"·0 → (0, None). 활용가이드가 "-"와 0을 '없음'으로 정의한다.
    - "1mm 미만" → (0.1, "1mm 미만"). 활용가이드의 범주가 0.1 이상이라 0으로 내리지 않는다.
    - "30.0~50.0mm" → (30, "30~50mm"), "50.0mm 이상" → (50, "50mm 이상")
    - 단위 없는 1·2·3은 정성정보 코드(약한 비 등)라서 양으로 읽지 않는다.
    - 그 밖에 모르는 값 → (None, None)
    """
    if value is None:
        return None, None
    text = str(value).strip()
    if not text:
        return None, None
    if text == "-" or "없음" in text:
        return 0.0, None
    if unit not in text:
        return (0.0, None) if parse_number(text) == 0 else (None, None)

    numbers = [float(match) for match in re.findall(r"\d+(?:\.\d+)?", text)]
    if not numbers or any(number >= 900 for number in numbers):
        return None, None
    if "미만" in text and len(numbers) == 1:
        return 0.1, f"{numbers[0]:g}{unit} 미만"
    if len(numbers) >= 2:
        return numbers[0], f"{numbers[0]:g}~{numbers[1]:g}{unit}"
    if "이상" in text:
        return numbers[0], f"{numbers[0]:g}{unit} 이상"
    return numbers[0], (f"{numbers[0]:g}{unit}" if numbers[0] else None)


def parse_precipitation_type(value: object) -> str | None:
    number = parse_number(value)
    return None if number is None else _PRECIPITATION_TYPES.get(int(number))


def parse_sky(value: object) -> str | None:
    number = parse_number(value)
    return None if number is None else _SKY_CONDITIONS.get(int(number))


def parse_mid_condition(value: object) -> str | None:
    """중기육상예보의 "구름많고 비/눈" 같은 문구를 상태 값으로 바꾼다."""
    text = str(value or "").replace(" ", "")
    if not text:
        return None
    if "소나기" in text:
        return "shower"
    if "비" in text and "눈" in text:
        return "sleet"
    if "눈" in text:
        return "snow"
    if "비" in text:
        return "rain"
    if "흐" in text:
        return "cloudy"
    if "구름" in text:
        return "partly_cloudy"
    if "맑" in text:
        return "clear"
    return None


def _items(payload: object) -> tuple[list[dict], int]:
    """공통 응답에서 (항목 목록, 전체 개수)를 꺼낸다. 오류 응답이면 예외를 낸다."""
    if isinstance(payload, dict) and "OpenAPI_ServiceResponse" in payload:
        raise WeatherFetchError(_gateway_error(payload))
    try:
        response = payload["response"]
        code = str(response["header"]["resultCode"]).strip()
    except (KeyError, TypeError):
        raise WeatherFetchError("응답 형식이 예상과 다릅니다.") from None
    if code in ("3", "03"):
        raise WeatherNoDataError("아직 자료가 없습니다(03).")
    # 활용가이드 예제는 "0", 오류 코드표는 "00"을 정상으로 적어 둘 다 받는다.
    if code not in ("0", "00"):
        raise WeatherFetchError(f"기상청 API 오류 코드 {code[:8]}")

    body = response.get("body") or {}
    items = body.get("items")
    item = items.get("item") if isinstance(items, dict) else None
    if isinstance(item, dict):
        item = [item]
    if not isinstance(item, list) or not item:
        raise WeatherNoDataError("응답에 자료가 없습니다.")
    total = parse_number(body.get("totalCount"))
    return [entry for entry in item if isinstance(entry, dict)], int(total) if total is not None else len(item)


_GATEWAY_HINTS = {
    "20": "서비스 접근 거부",
    "22": "일일 호출 한도 초과",
    "30": "활용신청이 안 됐거나 등록되지 않은 키",
    "31": "활용기간 만료",
    "32": "등록되지 않은 IP",
}


def _gateway_error(payload: object) -> str:
    """포털 게이트웨이 오류에서 코드만 꺼낸다. 원문은 로그에 남기지 않는다."""
    try:
        code = str(payload["OpenAPI_ServiceResponse"]["cmmMsgHeader"]["returnReasonCode"])
    except (KeyError, TypeError):
        return "공공데이터포털 오류"
    if not code.isdigit():
        return "공공데이터포털 오류"
    hint = _GATEWAY_HINTS.get(code.zfill(2))
    return f"공공데이터포털 오류 {code[:4]}" + (f"({hint})" if hint else "")


# ── 호출 ─────────────────────────────────────────────────────────────────


def _request(base_url: str, operation: str, params: dict[str, object]) -> list[dict]:
    api_key = os.getenv("API_KEY")
    if not api_key:
        raise WeatherFetchError("API_KEY가 설정되지 않았습니다.")
    query = "&".join(f"{name}={value}" for name, value in params.items())
    collected: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        # 키는 이미 URL 인코딩된 값이라 params로 넘기지 않고 그대로 붙인다(services/holiday.py와 같음).
        url = (
            f"{base_url}/{operation}?{query}&pageNo={page}&numOfRows={ROWS_PER_PAGE}"
            f"&dataType=JSON&ServiceKey={api_key}"
        )
        try:
            response = httpx.get(url, timeout=KMA_TIMEOUT)
        except httpx.HTTPError as exc:
            # 예외 메시지에 키가 든 URL이 섞이지 않도록 종류만 남긴다.
            raise WeatherFetchError(f"호출 실패({type(exc).__name__})") from None
        try:
            payload = response.json()
        except ValueError:
            raise WeatherFetchError(f"JSON이 아닌 응답(HTTP {response.status_code})") from None
        if response.status_code >= 400:
            raise WeatherFetchError(f"HTTP {response.status_code}, {_gateway_error(payload)}")
        items, total = _items(payload)
        collected.extend(items)
        if len(collected) >= total:
            return collected
    raise WeatherFetchError("응답 페이지가 예상보다 많습니다.")


def _grid_params(campus: Campus, issue: datetime) -> dict[str, object]:
    return {"base_date": f"{issue:%Y%m%d}", "base_time": f"{issue:%H%M}", "nx": campus.nx, "ny": campus.ny}


def fetch_observation(campus: Campus, issue: datetime) -> dict:
    items = _request(SHORT_BASE_URL, "getUltraSrtNcst", _grid_params(campus, issue))
    values = {str(item.get("category")): item.get("obsrValue") for item in items}
    result = {
        "temperature": parse_number(values.get("T1H")),
        "humidity": parse_number(values.get("REH")),
        "wind_speed": parse_number(values.get("WSD")),
        "precipitation_type": parse_precipitation_type(values.get("PTY")),
    }
    if result["temperature"] is None:
        # 관측이 결측이면 쓸 수 없다. 앞서 받은 정상값을 덮어쓰지 않게 실패로 본다.
        raise WeatherFetchError("기온 관측값이 없습니다.")
    return result


def _fetch_slots(operation: str, campus: Campus, issue: datetime) -> dict[datetime, dict[str, object]]:
    slots: dict[datetime, dict[str, object]] = {}
    for item in _request(SHORT_BASE_URL, operation, _grid_params(campus, issue)):
        try:
            at = datetime.strptime(f"{item['fcstDate']}{str(item['fcstTime']).zfill(4)}", "%Y%m%d%H%M")
        except (KeyError, ValueError):
            continue
        slots.setdefault(at.replace(tzinfo=KST), {})[str(item.get("category"))] = item.get("fcstValue")
    if not slots:
        raise WeatherFetchError("예보 시각을 읽을 수 없습니다.")
    return slots


def _slot(raw: dict[str, object], *, temperature: str, rain: str) -> dict:
    amount, amount_text = parse_amount(raw.get(rain), "mm")
    snow, snow_text = parse_amount(raw.get("SNO"), "cm")
    return {
        "temperature": parse_number(raw.get(temperature)),
        "sky": parse_sky(raw.get("SKY")),
        "precipitation_type": parse_precipitation_type(raw.get("PTY")),
        "precipitation_probability": parse_number(raw.get("POP")),
        "precipitation_amount": amount,
        "precipitation_amount_text": amount_text,
        "snow_amount": snow,
        "snow_amount_text": snow_text,
        "humidity": parse_number(raw.get("REH")),
        "wind_speed": parse_number(raw.get("WSD")),
    }


def fetch_ultra(campus: Campus, issue: datetime) -> dict:
    raw_slots = _fetch_slots("getUltraSrtFcst", campus, issue)
    return {"slots": {at.isoformat(): _slot(raw, temperature="T1H", rain="RN1") for at, raw in raw_slots.items()}}


def qualitative_from(issue: datetime) -> date:
    """단기예보에서 강수량·적설·풍속이 값이 아니라 정성정보 코드(1~3)로 바뀌는 첫날.

    활용가이드: 02~14시 발표는 글피(+3일), 17~23시 발표는 그글피(+4일)가 3시간 간격의 연장 기간이다.
    """
    return issue.date() + timedelta(days=4 if issue.hour >= 17 else 3)


def fetch_short(campus: Campus, issue: datetime) -> dict:
    slots: dict[str, dict] = {}
    temperatures: dict[str, dict] = {}
    coded_from = qualitative_from(issue)
    for at, raw in _fetch_slots("getVilageFcst", campus, issue).items():
        slot = _slot(raw, temperature="TMP", rain="PCP")
        if at.date() >= coded_from:
            slot["wind_speed"] = None
        slots[at.isoformat()] = slot
        # 일 최저·최고기온은 하루에 한 시각에만 실린다.
        for category, name in (("TMN", "min"), ("TMX", "max")):
            number = parse_number(raw.get(category))
            if number is not None:
                temperatures.setdefault(at.date().isoformat(), {})[name] = number
    return {"slots": slots, "temperatures": temperatures}


def _mid_params(region: str, issue: datetime) -> dict[str, object]:
    return {"regId": region, "tmFc": f"{issue:%Y%m%d%H%M}"}


def _probability(value: object) -> float | None:
    number = parse_number(value)
    return number if number is not None and 0 <= number <= 100 else None


def fetch_mid_land(region: str, issue: datetime) -> dict:
    """발표일 기준 N일 뒤 값을 날짜별로 바꾼다. 8일 뒤부터는 오전·오후 구분이 없어 같은 값을 넣는다."""
    item = _request(MID_BASE_URL, "getMidLandFcst", _mid_params(region, issue))[0]
    days: dict[str, dict] = {}
    for offset in range(3, 11):
        day = {}
        for half, suffix in (("am", "Am"), ("pm", "Pm")):
            condition = item.get(f"wf{offset}{suffix}") or item.get(f"wf{offset}")
            probability = item.get(f"rnSt{offset}{suffix}")
            if probability is None:
                probability = item.get(f"rnSt{offset}")
            day[f"{half}_condition"] = parse_mid_condition(condition)
            day[f"{half}_probability"] = _probability(probability)
        # 없는 날짜를 0%로 채워 주는 경우가 있어, 날씨 문구가 있는 날만 쓴다.
        if day["am_condition"] or day["pm_condition"]:
            days[(issue.date() + timedelta(days=offset)).isoformat()] = day
    if not days:
        raise WeatherNoDataError("중기육상예보에 날짜별 값이 없습니다.")
    return {"days": days}


def fetch_mid_temperature(region: str, issue: datetime) -> dict:
    item = _request(MID_BASE_URL, "getMidTa", _mid_params(region, issue))[0]
    days: dict[str, dict] = {}
    for offset in range(3, 11):
        low = parse_number(item.get(f"taMin{offset}"))
        high = parse_number(item.get(f"taMax{offset}"))
        if low is None and high is None:
            continue
        if offset <= 4 and low == 0 and high == 0:
            # 18시 발표에는 4일 뒤 값이 없다. 빈 날짜가 0으로 채워져 와도 0도로 읽지 않는다.
            continue
        days[(issue.date() + timedelta(days=offset)).isoformat()] = {"min": low, "max": high}
    if not days:
        raise WeatherNoDataError("중기기온에 날짜별 값이 없습니다.")
    return {"days": days}


def fetch(product: str, target: str, issue: datetime) -> dict:
    """target은 캠퍼스 코드, 중기육상예보만 구역 코드다."""
    if product == MID_LAND:
        return fetch_mid_land(target, issue)
    campus = CAMPUSES[target]
    if product == MID_TEMPERATURE:
        return fetch_mid_temperature(campus.mid_temperature_region, issue)
    return {OBSERVATION: fetch_observation, ULTRA: fetch_ultra, SHORT: fetch_short}[product](campus, issue)
