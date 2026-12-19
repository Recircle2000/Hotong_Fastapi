from datetime import datetime

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from database import get_db
from schemas.weather import CampusCode, WeatherCurrentResponse, WeatherForecastResponse
from services.app_settings import is_weather_enabled
from services.weather_kma import KST
from services.weather_store import get_state
from services.weather_view import build_current_view, build_forecast_view, disabled_view


router = APIRouter(prefix="/weather", tags=["Weather"])


def _now() -> datetime:
    return datetime.now(KST)


# 두 API 모두 저장된 값만 읽는다. 기상청 호출은 services/weather_store.py의 백그라운드 작업만 한다.
@router.get("/current", response_model=WeatherCurrentResponse)
def get_current_weather(response: Response, campus: CampusCode = Query(...), db: Session = Depends(get_db)):
    """홈 화면 한 줄용 현재 날씨."""
    response.headers["Cache-Control"] = "no-store"
    if not is_weather_enabled(db):
        return disabled_view(campus)
    return build_current_view(get_state(), campus, _now())


@router.get("/forecast", response_model=WeatherForecastResponse)
def get_weather_forecast(response: Response, campus: CampusCode = Query(...), db: Session = Depends(get_db)):
    """상세 화면용 시간별(48시간)·요일별(7일) 예보."""
    response.headers["Cache-Control"] = "no-store"
    if not is_weather_enabled(db):
        return disabled_view(campus)
    return build_forecast_view(get_state(), campus, _now())
