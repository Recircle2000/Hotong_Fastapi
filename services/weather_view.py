"""저장된 기상청 값을 앱 응답으로 조립한다. 외부 호출이나 저장은 하지 않는다."""

from __future__ import annotations

import math
from collections import Counter
from datetime import date, datetime, timedelta

from services import weather_kma as kma
from services.weather_kma import CAMPUSES, KST, Campus
from services.weather_message import HomeWeather, build_home_message
from services.weather_store import entry_key

SOURCE = "기상청"
HOURLY_COUNT = 48
DAILY_COUNT = 7

# 오래됨 판정은 받은 시각이 아니라 발표 시각 기준이다. (이 시간을 넘으면 오래됨, 이 시간을 넘으면 쓰지 않음)
FRESHNESS: dict[str, tuple[timedelta, timedelta]] = {
    # 매시 발표, 정상이면 최대 약 1시간 12분. 2시간이 넘으면 한 번을 놓치고 재시도까지 실패한 것이다.
    # 3시간이 지나면 기온과 강수가 달라졌을 가능성이 커서 "지금 날씨"로 보여주지 않는다.
    kma.OBSERVATION: (timedelta(hours=2), timedelta(hours=3)),
    # 6시간 앞까지만 예보하므로 6시간이 지나면 남는 값이 없다.
    kma.ULTRA: (timedelta(hours=2), timedelta(hours=6)),
    # 3시간마다 발표, 정상이면 최대 약 3시간 12분. 두 번 연속 놓치면(6시간 12분 이후) 오래된 것으로 본다.
    # 하루가 지나면 그사이 8번의 수정 예보가 빠진 것이라 쓰지 않는다.
    kma.SHORT: (timedelta(hours=7), timedelta(hours=24)),
    # 하루 한 번(18시) 발표, 정상이면 최대 약 24시간 12분. 재시도 여유를 두고 26시간으로 잡는다.
    # 10일 뒤까지 예보해 사흘이 지나도 7일치를 채울 수 있지만, 그 뒤로는 날짜가 모자란다.
    kma.MID_LAND: (timedelta(hours=26), timedelta(hours=72)),
    kma.MID_TEMPERATURE: (timedelta(hours=26), timedelta(hours=72)),
}
# 강수형태가 '없음'이어도 강수확률이 이 값 이상인 시간이 남아 있으면 "비 소식 없음"이라고 하지 않는다.
# 2026-12-19 실제 단기예보에서 강수 없는 시간의 확률이 흐림은 30%, 구름많음은 20%였다.
# 30%를 기준으로 하면 흐린 날마다 문구가 빠져, 그보다 한 단계 높은 40%로 둔다.
DRY_MAX_PROBABILITY = 40

_PRECIPITATION = ("rain", "sleet", "snow", "shower")
_SLOT_FIELDS = (
    "temperature", "sky", "precipitation_type", "precipitation_probability", "humidity", "wind_speed",
)


def _round(value: float | None) -> int | None:
    """반올림한 정수. 파이썬 round는 2.5를 2로 만들어 쓰지 않는다."""
    return None if value is None else math.floor(value + 0.5)


def is_daytime(campus: Campus, at: datetime) -> bool:
    """해가 떠 있는지. NOAA 간이식이라 몇 분쯤 차이 날 수 있지만 아이콘을 고르는 데는 충분하다."""
    local = at.astimezone(KST)
    hour = local.hour + local.minute / 60
    gamma = 2 * math.pi / 365 * (local.timetuple().tm_yday - 1 + (hour - 12) / 24)
    equation_of_time = 229.18 * (
        0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma)
    )
    declination = (
        0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma)
    )
    solar_minutes = hour * 60 + equation_of_time + 4 * campus.longitude - 60 * 9
    hour_angle = math.radians(solar_minutes / 4 - 180)
    latitude = math.radians(campus.latitude)
    sin_altitude = math.sin(latitude) * math.sin(declination) + (
        math.cos(latitude) * math.cos(declination) * math.cos(hour_angle)
    )
    # 대기 굴절과 해의 반지름을 더한 일출·일몰 고도
    return sin_altitude > math.sin(math.radians(-0.833))


class _CampusWeather:
    """한 캠퍼스의 저장 값을 현재 시각 기준으로 읽는다."""

    def __init__(self, state: dict, campus_code: str, now: datetime):
        self.campus = CAMPUSES[campus_code]
        self.now = now.astimezone(KST)
        self.hour = self.now.replace(minute=0, second=0, microsecond=0)
        data = state["data"]
        self._entries = {
            product: data.get(entry_key(product, kma.MID_LAND_REGION if product == kma.MID_LAND else campus_code))
            for product in FRESHNESS
        }

    def _age(self, product: str) -> timedelta | None:
        entry = self._entries[product]
        return None if entry is None else self.now - datetime.fromisoformat(entry["issued_at"])

    def is_stale(self, product: str) -> bool:
        age = self._age(product)
        return age is not None and age > FRESHNESS[product][0]

    def usable(self, product: str) -> dict | None:
        """너무 오래되지 않은 값."""
        age = self._age(product)
        return self._entries[product] if age is not None and age <= FRESHNESS[product][1] else None

    def issued_at(self, *products: str) -> datetime | None:
        """발표 시각. 여럿이면 가장 오래된 쪽."""
        values = [self._entries[product]["issued_at"] for product in products if self._entries[product]]
        return datetime.fromisoformat(min(values)) if values else None

    @property
    def updated_at(self) -> datetime | None:
        values = [entry["fetched_at"] for entry in self._entries.values() if entry]
        return datetime.fromisoformat(max(values)) if values else None

    def slot(self, at: datetime) -> dict | None:
        """한 시각의 예보. 초단기예보를 우선하고 없는 값은 단기예보로 채운다."""
        key = at.isoformat()
        ultra = (self.usable(kma.ULTRA) or {}).get("slots", {}).get(key)
        short = (self.usable(kma.SHORT) or {}).get("slots", {}).get(key)
        if ultra is None or short is None:
            return ultra or short
        # 초단기예보 갱신이 밀렸으면 더 최근에 나온 단기예보를 앞세운다.
        first, second = (short, ultra) if self.is_stale(kma.ULTRA) else (ultra, short)
        merged = {name: first[name] if first[name] is not None else second[name] for name in _SLOT_FIELDS}
        for name in ("precipitation_amount", "snow_amount"):
            # 양과 표시 문자열은 같은 예보에서 함께 가져온다.
            chosen = first if first[name] is not None else second
            merged[name], merged[f"{name}_text"] = chosen[name], chosen[f"{name}_text"]
        if first["snow_amount"] is None and merged["precipitation_type"] in ("none", "rain", "shower"):
            # 초단기예보에는 적설이 없다. 눈이 오지 않는다는 예보에 단기예보의 적설을 붙이지 않는다.
            merged["snow_amount"], merged["snow_amount_text"] = 0.0, None
        return merged

    def rest_of_today(self) -> list[tuple[datetime, dict | None]]:
        return [(at, self.slot(at)) for at in (self.hour.replace(hour=h) for h in range(self.hour.hour, 24))]


def _condition(slot: dict | None) -> str:
    if slot is None:
        return "unknown"
    if slot["precipitation_type"] in _PRECIPITATION:
        return slot["precipitation_type"]
    return slot["sky"] or "unknown"


def _current(weather: _CampusWeather) -> dict | None:
    """관측값으로 만든 현재 날씨. 실황에는 하늘상태가 없어 예보에서 가져온다."""
    observation = weather.usable(kma.OBSERVATION)
    if observation is None:
        return None
    slot = weather.slot(weather.hour)
    precipitation = observation["precipitation_type"]
    if precipitation is None and slot:
        precipitation = slot["precipitation_type"]
    if precipitation in _PRECIPITATION:
        condition = precipitation
    else:
        # 재시작 직후에는 지금 시각의 예보가 없을 수 있어 바로 다음 시각의 하늘상태를 쓴다.
        following = weather.slot(weather.hour + timedelta(hours=1))
        condition = next((item["sky"] for item in (slot, following) if item and item["sky"]), "unknown")
    return {
        "temperature": _round(observation["temperature"]),
        "condition": condition,
        "is_day": is_daytime(weather.campus, weather.now),
        "precipitation_type": precipitation,
        "humidity": _round(observation["humidity"]),
        "wind_speed": observation["wind_speed"],
    }


def _status(weather: _CampusWeather, campus: str, *, available: bool, is_stale: bool) -> dict:
    return {
        "campus": campus,
        "enabled": True,
        "available": available,
        "is_stale": is_stale,
        "observed_at": weather.issued_at(kma.OBSERVATION),
        "updated_at": weather.updated_at,
        "source": SOURCE,
    }


def disabled_view(campus: str) -> dict:
    """운영 스위치가 꺼졌을 때. 나머지 필드는 응답 스키마의 빈 값으로 채워진다."""
    return {"campus": campus, "enabled": False, "available": False, "source": SOURCE}


def build_current_view(state: dict, campus: str, now: datetime) -> dict:
    weather = _CampusWeather(state, campus, now)
    current = _current(weather)
    status = _status(
        weather, campus,
        available=current is not None,
        is_stale=weather.is_stale(kma.OBSERVATION) or weather.is_stale(kma.SHORT),
    )
    if current is None:
        return status

    remaining = weather.rest_of_today()
    raining_now = current["precipitation_type"] if current["precipitation_type"] in _PRECIPITATION else None
    upcoming_at, upcoming = next(
        ((at, slot) for at, slot in remaining[1:] if slot and slot["precipitation_type"] in _PRECIPITATION),
        (None, None),
    )
    # 갱신이 밀린 단기예보로는 그사이 비 예보가 새로 나왔는지 알 수 없다.
    known = not weather.is_stale(kma.SHORT) and all(
        slot is not None and slot["precipitation_type"] is not None and slot["precipitation_probability"] is not None
        for _, slot in remaining
    )
    probabilities = [
        slot["precipitation_probability"]
        for _, slot in remaining
        if slot and slot["precipitation_probability"] is not None
    ]
    if raining_now or upcoming or any(slot and slot["precipitation_type"] in _PRECIPITATION for _, slot in remaining):
        dry = False
    elif known and max(probabilities) < DRY_MAX_PROBABILITY:
        dry = True
    else:
        # 예보가 모자라거나 오래됐거나, 강수 예보는 없지만 확률이 높아 단정할 수 없다.
        dry = None

    if raining_now:
        now_slot = remaining[0][1]
        probability = now_slot["precipitation_probability"] if now_slot else None
    elif upcoming:
        probability = upcoming["precipitation_probability"]
    else:
        probability = max(probabilities, default=None)

    short = weather.usable(kma.SHORT) or {}
    today = short.get("temperatures", {}).get(weather.now.date().isoformat(), {})
    observation = weather.usable(kma.OBSERVATION)
    message = build_home_message(
        HomeWeather(
            now=weather.now,
            condition=current["condition"],
            temperature=observation["temperature"],
            current_precipitation=raining_now,
            upcoming_precipitation=upcoming["precipitation_type"] if upcoming else None,
            upcoming_at=upcoming_at,
            rest_of_today_dry=dry,
            today_min=today.get("min"),
            today_max=today.get("max"),
        )
    )
    return {
        **status,
        "temperature": current["temperature"],
        "condition": current["condition"],
        "is_day": current["is_day"],
        "precipitation": {
            "is_now": raining_now is not None,
            "type": raining_now or (upcoming["precipitation_type"] if upcoming else None),
            "starts_at": None if raining_now else upcoming_at,
            "probability": _round(probability),
        },
        "message": message.text,
        "message_basis": {
            "kind": message.kind,
            "temperature": message.temperature,
            "rest_of_today_dry": dry,
        },
    }


# ── 상세 화면 ─────────────────────────────────────────────────────────────


def _hourly(weather: _CampusWeather) -> list[dict]:
    """현재 시각부터 48시간. 예보가 없는 시각은 만들어 내지 않고 뺀다."""
    result = []
    for offset in range(HOURLY_COUNT):
        at = weather.hour + timedelta(hours=offset)
        slot = weather.slot(at)
        if slot is None:
            continue
        result.append({
            "time": at,
            "temperature": _round(slot["temperature"]),
            "condition": _condition(slot),
            # 정시의 해 위치로 본다.
            "is_day": is_daytime(weather.campus, at),
            "precipitation_type": slot["precipitation_type"],
            "precipitation_probability": _round(slot["precipitation_probability"]),
            "precipitation_amount": slot["precipitation_amount"],
            "precipitation_amount_text": slot["precipitation_amount_text"],
            "snow_amount": slot["snow_amount"],
            "snow_amount_text": slot["snow_amount_text"],
            "humidity": _round(slot["humidity"]),
            "wind_speed": slot["wind_speed"],
        })
    return result


_CLOUDINESS = {"clear": 0, "partly_cloudy": 1, "cloudy": 2}


def summarize_condition(slots: list[dict]) -> str | None:
    """반나절 대표 상태. 한 시간이라도 강수가 있으면 강수로, 없으면 가장 잦은 하늘상태로 정한다."""
    kinds = {slot["precipitation_type"] for slot in slots} & set(_PRECIPITATION)
    if "sleet" in kinds or ("snow" in kinds and kinds & {"rain", "shower"}):
        return "sleet"
    for kind in ("snow", "rain", "shower"):
        if kind in kinds:
            return kind
    skies = Counter(slot["sky"] for slot in slots if slot["sky"])
    # 횟수가 같으면 더 흐린 쪽
    return max(skies, key=lambda sky: (skies[sky], _CLOUDINESS[sky])) if skies else None


def _short_day(weather: _CampusWeather, day: date) -> tuple[dict, bool] | None:
    """단기예보로 만든 하루와, 오전·오후가 모두 있는지."""
    midnight = datetime(day.year, day.month, day.day, tzinfo=KST)
    halves: dict[str, list[dict]] = {"am": [], "pm": []}
    for hour in range(24):
        slot = weather.slot(midnight + timedelta(hours=hour))
        if slot:
            halves["am" if hour < 12 else "pm"].append(slot)
    if not halves["am"] and not halves["pm"]:
        return None
    result: dict = {}
    for half, slots in halves.items():
        result[f"{half}_condition"] = summarize_condition(slots)
        result[f"{half}_probability"] = max(
            (slot["precipitation_probability"] for slot in slots if slot["precipitation_probability"] is not None),
            default=None,
        )
    return result, bool(halves["am"] and halves["pm"])


def _daily(weather: _CampusWeather) -> list[dict]:
    """오늘부터 7일. 앞쪽은 단기예보, 뒤쪽은 중기예보이며 날짜마다 정확히 한 줄이다."""
    short_temperatures = (weather.usable(kma.SHORT) or {}).get("temperatures", {})
    mid_days = (weather.usable(kma.MID_LAND) or {}).get("days", {})
    mid_temperatures = (weather.usable(kma.MID_TEMPERATURE) or {}).get("days", {})
    today = weather.now.date()
    result = []
    for offset in range(DAILY_COUNT):
        day = today + timedelta(days=offset)
        key = day.isoformat()
        short, mid = _short_day(weather, day), mid_days.get(key)
        # 단기예보의 마지막 시각은 다음 날 0시일 수 있다. 하루가 온전하지 않으면 중기예보를 먼저 쓴다.
        # 오늘은 지난 시간이 비어 있는 것이 정상이라 항상 단기예보를 쓴다.
        if short and (short[1] or offset == 0 or mid is None):
            values, source_type = short[0], "short"
        elif mid or key in mid_temperatures:
            values, source_type = mid or {}, "mid"
        else:
            values, source_type = {}, None
        order = (mid_temperatures, short_temperatures) if source_type == "mid" else (
            short_temperatures, mid_temperatures
        )

        def temperature(name: str) -> int | None:
            found = (source.get(key, {}).get(name) for source in order)
            return _round(next((value for value in found if value is not None), None))

        result.append({
            "date": day,
            "min_temperature": temperature("min"),
            "max_temperature": temperature("max"),
            "am_condition": values.get("am_condition") or "unknown",
            "pm_condition": values.get("pm_condition") or "unknown",
            "am_precipitation_probability": _round(values.get("am_probability")),
            "pm_precipitation_probability": _round(values.get("pm_probability")),
            "source_type": source_type,
        })
    return result


def build_forecast_view(state: dict, campus: str, now: datetime) -> dict:
    weather = _CampusWeather(state, campus, now)
    available = weather.usable(kma.SHORT) is not None
    status = {
        **_status(
            weather, campus,
            available=available,
            is_stale=any(
                weather.is_stale(product)
                for product in (kma.OBSERVATION, kma.SHORT, kma.MID_LAND, kma.MID_TEMPERATURE)
            ),
        ),
        "short_term_issued_at": weather.issued_at(kma.SHORT),
        "mid_term_issued_at": weather.issued_at(kma.MID_LAND, kma.MID_TEMPERATURE),
    }
    if not available:
        return status
    current = _current(weather)
    if current:
        current.pop("precipitation_type")
    return {**status, "current": current, "hourly": _hourly(weather), "daily": _daily(weather)}
