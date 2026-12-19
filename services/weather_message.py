"""홈 화면 날씨 한 줄. 날씨 값만 받아 문구를 만드는 순수 함수다(시계·저장소·외부 호출 없음)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

MESSAGE_MAX_LENGTH = 22

# 기상청 특보 발표기준(https://www.weather.go.kr/w/forecast/guide/standard.do, 2026-12-19 확인)의
# 주의보 수치를 빌렸다. 폭염주의보는 일 최고 '체감온도' 33℃ 이상, 한파주의보는 아침 최저기온 -12℃ 이하가
# 이틀 넘게 이어질 때 나온다. 여기서는 기온만 보고 지속 기간도 따지지 않으므로 특보라고 표현하지 않는다.
HEAT_TEMPERATURE = 33.0
COLD_TEMPERATURE = -12.0
# 오늘 최고기온은 대개 한낮에, 최저기온은 해 뜰 무렵에 나온다. 이 시각이 지나면 현재 기온만 본다.
HEAT_FORECAST_UNTIL_HOUR = 15
COLD_FORECAST_UNTIL_HOUR = 9

CONDITION_LABELS = {
    "clear": "맑음",
    "partly_cloudy": "구름 많음",
    "cloudy": "흐림",
    "rain": "비",
    "sleet": "비/눈",
    "snow": "눈",
    "shower": "소나기",
}
_UMBRELLA = "우산을 챙기세요"


@dataclass(frozen=True)
class HomeWeather:
    now: datetime
    condition: str
    temperature: float | None = None
    # 지금 내리는 강수. 없거나 모르면 None
    current_precipitation: str | None = None
    # 오늘 안에 시작할 강수
    upcoming_precipitation: str | None = None
    upcoming_at: datetime | None = None
    # 오늘 남은 시간에 강수가 없다고 예보됐는지. 예보가 모자라 알 수 없으면 None
    rest_of_today_dry: bool | None = None
    today_min: float | None = None
    today_max: float | None = None


@dataclass(frozen=True)
class HomeMessage:
    text: str | None
    # precipitation_now | precipitation_later | heat | cold | condition
    kind: str
    # kind가 heat·cold일 때 판단에 쓴 기온
    temperature: float | None = None


def build_home_message(weather: HomeWeather) -> HomeMessage:
    """우선순위: 현재 강수 > 오늘 안에 시작할 강수 > 폭염·한파 수준의 기온 > 일반 상태."""
    if weather.current_precipitation:
        label = CONDITION_LABELS[weather.current_precipitation]
        advice = "길이 미끄러울 수 있어요" if weather.current_precipitation == "snow" else _UMBRELLA
        return HomeMessage(f"{label} · {advice}", "precipitation_now")

    if weather.upcoming_precipitation and weather.upcoming_at:
        label = CONDITION_LABELS[weather.upcoming_precipitation]
        # "길이 미끄러울 수 있어요"는 시각까지 붙으면 22자를 넘는다.
        advice = "미끄럼 주의하세요" if weather.upcoming_precipitation == "snow" else _UMBRELLA
        return HomeMessage(f"{weather.upcoming_at.hour}시부터 {label} · {advice}", "precipitation_later")

    heat = [weather.temperature]
    if weather.now.hour < HEAT_FORECAST_UNTIL_HOUR:
        heat.append(weather.today_max)
    highest = max((value for value in heat if value is not None), default=None)
    if highest is not None and highest >= HEAT_TEMPERATURE:
        return HomeMessage("무더위 · 물을 자주 드세요", "heat", highest)

    cold = [weather.temperature]
    if weather.now.hour < COLD_FORECAST_UNTIL_HOUR:
        cold.append(weather.today_min)
    lowest = min((value for value in cold if value is not None), default=None)
    if lowest is not None and lowest <= COLD_TEMPERATURE:
        return HomeMessage("강추위 · 따뜻하게 입으세요", "cold", lowest)

    parts = [CONDITION_LABELS[weather.condition]] if weather.condition in CONDITION_LABELS else []
    if weather.rest_of_today_dry:
        parts.append("오늘 비 소식 없음")
    return HomeMessage(" · ".join(parts) or None, "condition")
