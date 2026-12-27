"""KTX·일반열차 시간표를 공공데이터(국토교통부 TAGO 열차정보)에서 받아 온다.

누가 물었을 때 그 구간·날짜만 받아 Redis에 저장해 두고 다시 쓴다. 지연·잔여석 정보는 이 데이터에 없다.
https://www.data.go.kr/data/15098552/openapi.do
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import quote, unquote, urlencode

import httpx

from services.weather_kma import KST  # httpx 로그에서 인증키를 가리는 필터도 이 모듈이 붙인다.
from utils.redis_client import get_cache, set_cache


logger = logging.getLogger(__name__)

_BASE_URL = "https://apis.data.go.kr/1613000/TrainInfo"
_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
_MAX_PARALLEL = 4
_ROWS = 500
_PAUSE_SECONDS = 30  # 공공데이터가 멈추면 질문마다 기다리지 않도록 잠시 부르지 않는다.

_STATIONS_KEY = "train:stations:v1"
_STATIONS_KEEP_SECONDS = 30 * 24 * 60 * 60
_TIMETABLE_KEY_PREFIX = "train:timetable:v1:"
_FRESH_SECONDS = 24 * 60 * 60
_EMPTY_FRESH_SECONDS = 60 * 60  # 아직 공개되지 않은 날짜일 수 있어 금방 다시 확인한다.
_KEEP_SECONDS = 4 * 24 * 60 * 60  # 공공데이터가 멈췄을 때 지난번에 받은 시간표를 쓰려고 더 오래 둔다.

# 코레일 '관광열차 시각표(2026. 9. 1. 기준)'. 받은 데이터에는 이름 없이 '새마을호' 등으로만 나온다.
_TOURIST_NUMBERS = range(2500, 2600)
_TOURIST_NAMES = {250: "동해산타열차", 251: "백두대간협곡열차", 252: "남도해양열차", 254: "정선아리랑열차", 255: "서해금빛열차"}

_stations_memory: tuple[float, dict[str, str]] | None = None
_paused_until = 0.0


class TrainDataError(Exception):
    """열차 시간표를 받지 못했다."""


@dataclass(frozen=True)
class Train:
    number: int
    grade: str
    origin: str
    destination: str
    departure: datetime
    arrival: datetime
    later_stops: tuple[tuple[str, datetime], ...] = ()  # 함께 찾은 다른 도착역에도 서면 그 역과 도착 시각.

    @property
    def is_ktx(self) -> bool:
        return self.grade.startswith(("KTX", "SRT"))

    @property
    def is_tourist(self) -> bool:
        return self.number in _TOURIST_NUMBERS

    @property
    def label(self) -> str:
        if self.is_tourist:
            name = _TOURIST_NAMES.get(self.number // 10)
            return f"{name}(관광열차)" if name else "관광열차"
        # 'KTX-산천(A-type)'처럼 차량 종류까지 나뉜 이름은 이용자에게 의미가 없다.
        return "KTX" if self.grade.startswith("KTX") else self.grade


async def _request(client: httpx.AsyncClient, operation: str, **params: Any) -> list[dict[str, Any]]:
    global _paused_until
    api_key = os.getenv("API_KEY")
    if not api_key:
        raise TrainDataError("API_KEY가 설정되지 않았습니다.")
    if time.monotonic() < _paused_until:
        raise TrainDataError(f"{operation}: 방금 실패해 잠시 쉬는 중")
    query = urlencode({"_type": "json", "numOfRows": _ROWS, "pageNo": 1, **params})
    url = f"{_BASE_URL}/{operation}?{query}&serviceKey={quote(unquote(api_key), safe='')}"
    try:
        response = await client.get(url)
        response.raise_for_status()
        body = response.json()["response"]
        if str(body["header"]["resultCode"]) not in ("00", "0"):
            raise TrainDataError(f"{operation}: 응답 코드 {body['header']['resultCode']}")
        items = body["body"].get("items") or {}
    except httpx.HTTPError as exc:
        _paused_until = time.monotonic() + _PAUSE_SECONDS
        # 예외 문구에는 인증키가 든 URL이 들어 있어 종류만 남긴다.
        raise TrainDataError(f"{operation}: {type(exc).__name__}") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise TrainDataError(f"{operation}: 알 수 없는 응답 형식") from None
    # 결과가 없으면 빈 문자열, 한 건이면 목록이 아닌 객체로 온다.
    item = items.get("item", []) if isinstance(items, dict) else []
    return item if isinstance(item, list) else [item]


async def load_stations() -> dict[str, str]:
    """전국 기차역 이름과 코드."""
    global _stations_memory
    if _stations_memory is not None and time.monotonic() - _stations_memory[0] < _STATIONS_KEEP_SECONDS:
        return _stations_memory[1]
    stations = get_cache(_STATIONS_KEY)
    if not isinstance(stations, dict) or not stations:
        limit = asyncio.Semaphore(_MAX_PARALLEL)
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:

            async def in_city(code: Any) -> list[dict[str, Any]]:
                async with limit:
                    return await _request(client, "GetCtyAcctoTrainSttnList", cityCode=code)

            cities = await _request(client, "GetCtyCodeList")
            rows = await asyncio.gather(*(in_city(city["citycode"]) for city in cities))
        stations = {str(row["nodename"]): str(row["nodeid"]) for city_rows in rows for row in city_rows}
        if not stations:
            raise TrainDataError("기차역 목록이 비어 있습니다.")
        set_cache(_STATIONS_KEY, stations, expire=_STATIONS_KEEP_SECONDS)
    _stations_memory = (time.monotonic(), stations)
    return stations


def _parse_trains(rows: list[dict[str, Any]], origin: str, destination: str) -> list[Train]:
    trains = []
    for row in rows:
        try:
            trains.append(
                Train(
                    number=int(row["trainno"]),
                    grade=str(row["traingradename"]),
                    origin=origin,
                    destination=destination,
                    departure=datetime.strptime(str(row["depplandtime"])[:12], "%Y%m%d%H%M").replace(tzinfo=KST),
                    arrival=datetime.strptime(str(row["arrplandtime"])[:12], "%Y%m%d%H%M").replace(tzinfo=KST),
                )
            )
        except (KeyError, ValueError, TypeError):
            logger.warning("열차 시간표 한 건의 형식이 달라 건너뜁니다: %s→%s", origin, destination)
    return trains


_CACHED_FIELDS = ("trainno", "traingradename", "depplandtime", "arrplandtime")


async def _load_pair(
    client: httpx.AsyncClient,
    limit: asyncio.Semaphore,
    stations: dict[str, str],
    origin: str,
    destination: str,
    day: date,
) -> list[Train]:
    key = f"{_TIMETABLE_KEY_PREFIX}{stations[origin]}:{stations[destination]}:{day:%Y%m%d}"
    cached = get_cache(key)
    saved = cached if isinstance(cached, dict) and isinstance(cached.get("rows"), list) else None
    if saved is not None:
        fresh_for = _FRESH_SECONDS if saved["rows"] else _EMPTY_FRESH_SECONDS
        if time.time() - float(saved.get("savedAt") or 0) < fresh_for:
            return _parse_trains(saved["rows"], origin, destination)
    try:
        async with limit:
            rows = await _request(
                client,
                "GetStrtpntAlocFndTrainInfo",
                depPlaceId=stations[origin],
                arrPlaceId=stations[destination],
                depPlandTime=f"{day:%Y%m%d}",
            )
    except TrainDataError as exc:
        if saved is None:
            raise
        logger.warning("열차 시간표를 새로 받지 못해 저장해 둔 것을 씁니다: %s", exc)
        return _parse_trains(saved["rows"], origin, destination)
    slim = [{field: row.get(field) for field in _CACHED_FIELDS} for row in rows]
    set_cache(key, {"savedAt": time.time(), "rows": slim}, expire=_KEEP_SECONDS)
    return _parse_trains(slim, origin, destination)


async def load_trains(pairs: list[tuple[str, str]], days: list[date]) -> list[Train]:
    """여러 구간·날짜의 열차를 모아 돌려준다. 자정 넘은 열차는 전날 운행분에 다음 날 시각으로 들어 있다."""
    stations = await load_stations()
    limit = asyncio.Semaphore(_MAX_PARALLEL)
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        results = await asyncio.gather(
            *(_load_pair(client, limit, stations, origin, dest, day) for day in days for origin, dest in pairs)
        )
    return [train for trains in results for train in trains]
