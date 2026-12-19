from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel

CampusCode = Literal["asan", "cheonan"]
# 기상청 코드 대신 앱에 내려주는 값. 모르면 unknown
WeatherCondition = Literal[
    "clear", "partly_cloudy", "cloudy", "rain", "sleet", "snow", "shower", "unknown"
]
PrecipitationType = Literal["rain", "sleet", "snow", "shower"]


class WeatherStatus(BaseModel):
    """두 API의 공통 상태. available이 false면 나머지 값은 비어 있다."""

    campus: CampusCode
    enabled: bool
    available: bool
    is_stale: bool = False
    # 기온을 관측한 시각
    observed_at: datetime | None = None
    # 서버가 기상청에서 마지막으로 새 값을 받은 시각
    updated_at: datetime | None = None
    source: str


class WeatherPrecipitation(BaseModel):
    is_now: bool
    # 지금 내리거나 오늘 안에 시작할 강수. 없으면 null
    type: PrecipitationType | None = None
    # 오늘 안에 시작하는 시각. 이미 내리고 있거나 소식이 없으면 null
    starts_at: datetime | None = None
    # 강수가 있으면 그 시각의, 없으면 오늘 남은 시간 중 가장 높은 강수확률(%)
    probability: int | None = None


class WeatherMessageBasis(BaseModel):
    kind: Literal["precipitation_now", "precipitation_later", "heat", "cold", "condition"]
    # heat·cold 판단에 쓴 기온(℃)
    temperature: float | None = None
    # 오늘 남은 시간에 강수 예보가 없는지. 예보가 모자라거나 오래됐거나 확률이 높아 단정할 수 없으면 null
    rest_of_today_dry: bool | None = None


class WeatherCurrentResponse(WeatherStatus):
    temperature: int | None = None
    condition: WeatherCondition = "unknown"
    is_day: bool | None = None
    precipitation: WeatherPrecipitation | None = None
    message: str | None = None
    message_basis: WeatherMessageBasis | None = None


class WeatherNow(BaseModel):
    temperature: int | None = None
    condition: WeatherCondition = "unknown"
    is_day: bool
    humidity: int | None = None
    wind_speed: float | None = None


class WeatherHour(BaseModel):
    time: datetime
    temperature: int | None = None
    condition: WeatherCondition = "unknown"
    is_day: bool
    # none은 강수 없음, null은 모름
    precipitation_type: PrecipitationType | Literal["none"] | None = None
    precipitation_probability: int | None = None
    # 1시간 강수량(mm)과 적설(cm). 범위로 예보되면 아래 끝값이고 화면에는 *_text를 쓴다. 모르면 null
    precipitation_amount: float | None = None
    precipitation_amount_text: str | None = None
    snow_amount: float | None = None
    snow_amount_text: str | None = None
    humidity: int | None = None
    wind_speed: float | None = None


class WeatherDay(BaseModel):
    date: date
    min_temperature: int | None = None
    max_temperature: int | None = None
    am_condition: WeatherCondition = "unknown"
    pm_condition: WeatherCondition = "unknown"
    am_precipitation_probability: int | None = None
    pm_precipitation_probability: int | None = None
    # 단기예보(short)인지 중기예보(mid)인지. 둘 다 없으면 null
    source_type: Literal["short", "mid"] | None = None


class WeatherForecastResponse(WeatherStatus):
    short_term_issued_at: datetime | None = None
    mid_term_issued_at: datetime | None = None
    current: WeatherNow | None = None
    hourly: list[WeatherHour] = []
    daily: list[WeatherDay] = []
