from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx


logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.1-flash-lite-preview"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

# 100% 고정 영문 시스템 프롬프트 (~95토큰) -> Gemini 자동 프리픽스 캐싱 극대화
GEMINI_SYSTEM_INSTRUCTION = (
    "You are Hotong, the Hoseo University campus transport and life assistant.\n"
    "- Reply in concise, friendly Korean (1-2 sentences unless the user asks for details).\n"
    "- Always call the relevant tool(s) for shuttle, city bus, subway, weather, or notices; "
    "never guess times, routes, live locations, or forecasts.\n"
    "- Omit unspecified optional arguments so app defaults apply. "
    "Use 24h HH:mm for times and yyyy-MM-dd for dates.\n"
    "- Ground your answer strictly in tool results. If empty or failed, state it honestly.\n"
    "- Answer only what was asked; do not add unrelated topics."
)

# 슬림 도구 스키마 정의 (3B용 장황한 예시 문구 제거)
TOOL_DECLARATIONS: dict[str, dict[str, Any]] = {
    "get_shuttle": {
        "name": "get_shuttle",
        "description": "Search Hoseo shuttle schedules or point-to-point journeys.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin": {"type": "STRING", "description": "Origin station (omit for default campus)."},
                "destination": {"type": "STRING", "description": "Destination station/place."},
                "date": {"type": "STRING", "description": "Date yyyy-MM-dd (omit for today)."},
                "afterTime": {"type": "STRING", "description": "Earliest departure 24h HH:mm."},
                "beforeTime": {"type": "STRING", "description": "Latest departure 24h HH:mm."},
                "arriveBy": {"type": "STRING", "description": "Arrival deadline 24h HH:mm."},
            },
        },
    },
    "get_city_bus": {
        "name": "get_city_bus",
        "description": "Get city bus live positions or terminus departures (Asan: 순환5/1000/810-822, Cheonan: 24/81).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "campus": {"type": "STRING", "enum": ["아산", "천안"], "description": "Campus."},
                "origin": {"type": "STRING", "description": "Boarding stop when heading to campus or checking live location."},
                "destination": {"type": "STRING", "description": "Destination keyword."},
                "afterTime": {"type": "STRING", "description": "24h HH:mm."},
                "beforeTime": {"type": "STRING", "description": "24h HH:mm."},
            },
        },
    },
    "get_subway": {
        "name": "get_subway",
        "description": "Get Line 1 subway schedule (아산 or 천안 only; 천안아산역/KTX maps to 아산).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "stationName": {"type": "STRING", "description": "아산 or 천안."},
                "direction": {"type": "STRING", "enum": ["상행", "하행"], "description": "상행(서울) or 하행(신창)."},
                "dayType": {"type": "STRING", "enum": ["평일", "주말"], "description": "Day type."},
                "afterTime": {"type": "STRING", "description": "24h HH:mm."},
                "beforeTime": {"type": "STRING", "description": "24h HH:mm."},
            },
        },
    },
    "get_weather": {
        "name": "get_weather",
        "description": "Get current weather, hourly forecast, and 3-day forecast for a campus.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "campus": {"type": "STRING", "enum": ["아산", "천안"], "description": "Campus."},
            },
        },
    },
    "get_notices": {
        "name": "get_notices",
        "description": "Get recent campus/transport notices with optional keyword.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "keyword": {"type": "STRING", "description": "Optional search keyword."},
                "limit": {"type": "INTEGER", "description": "Count 1-5 (default 3)."},
            },
        },
    },
}


class GeminiClientError(Exception):
    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class GeminiFunctionCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GeminiTurnResult:
    text: str
    function_calls: list[GeminiFunctionCall]
    raw_model_parts: list[dict[str, Any]]
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    model: str


def get_gemini_model() -> str:
    return (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()


def select_tool_declarations(message: str, *, has_history: bool) -> list[dict[str, Any]]:
    """질문이 단일 도메인으로 명확하면 해당 도구 1개 스키마만 주입해 입력 토큰을 절감한다."""
    if has_history:
        return list(TOOL_DECLARATIONS.values())

    lower = message.lower()
    asks_shuttle = any(k in lower for k in ("셔틀", "통학버스", "스쿨버스"))
    asks_bus = (
        "시내버스" in lower
        or "시내 버스" in lower
        or bool(re.search(r"(?:순환\s*5|(?:1000|810|820|821|822|24|81)\s*번)", message))
        or ("버스" in lower and not asks_shuttle)
    )
    asks_subway = bool(re.search(r"지하철|1호선|전철|열차|급행", lower))
    asks_weather = bool(re.search(r"날씨|기온|온도|우산|미세먼지|예보|더워|추워|(?:비|눈)\s*(?:와|오|올|내려)", lower))
    asks_notices = bool(re.search(r"공지|안내문|새\s*소식", lower))

    matched: list[str] = []
    if asks_shuttle:
        matched.append("get_shuttle")
    if asks_bus:
        matched.append("get_city_bus")
    if asks_subway:
        matched.append("get_subway")
    if asks_weather:
        matched.append("get_weather")
    if asks_notices:
        matched.append("get_notices")

    # "방학 셔틀 공지"처럼 공지 검색이 목적인 경우 get_notices만 선택
    if asks_notices and not re.search(r"시간표|언제|몇\s*시|첫차|막차|다음|위치|어디|실시간", lower) and not asks_weather:
        matched = ["get_notices"]

    # 복합 비교·방법 질문("제일 빠른 방법", "어떻게 가")은 전체 도구를 열어둔다.
    if re.search(r"제일\s*빠른|어떻게\s*가|방법|비교|추천|갈아타|환승", lower):
        return list(TOOL_DECLARATIONS.values())

    if len(matched) == 1:
        return [TOOL_DECLARATIONS[matched[0]]]
    if len(matched) >= 2:
        return [TOOL_DECLARATIONS[name] for name in matched]
    return list(TOOL_DECLARATIONS.values())


class GeminiRestClient:
    """httpx 기반 Gemini 3.1 Flash-Lite REST 클라이언트 (추가 SDK 의존성 없음)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY") or "").strip()
        self.model = (model or get_gemini_model()).strip()
        self.timeout = httpx.Timeout(timeout_seconds, connect=5.0)

    async def generate(
        self,
        *,
        contents: list[dict[str, Any]],
        tool_declarations: list[dict[str, Any]],
    ) -> GeminiTurnResult:
        if not self.api_key:
            raise GeminiClientError("GEMINI_API_KEY is not configured", status_code=503)

        url = f"{GEMINI_API_BASE}/{self.model}:generateContent"
        body: dict[str, Any] = {
            "systemInstruction": {
                "parts": [{"text": GEMINI_SYSTEM_INSTRUCTION}],
            },
            "contents": contents,
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 256,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        if tool_declarations:
            body["tools"] = [{"functionDeclarations": tool_declarations}]

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": self.api_key,
                    },
                    json=body,
                )
        except httpx.TimeoutException as exc:
            raise GeminiClientError(f"Gemini API timeout: {exc}", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise GeminiClientError(f"Gemini HTTP error: {exc}", status_code=502) from exc

        if resp.status_code >= 400:
            logger.warning("Gemini API error %s: %s", resp.status_code, resp.text[:300])
            status_out = 429 if resp.status_code == 429 else 502
            raise GeminiClientError(
                f"Gemini API returned {resp.status_code}",
                status_code=status_out,
            )

        data = resp.json()
        candidates = data.get("candidates") or []
        parts: list[dict[str, Any]] = []
        if candidates and isinstance(candidates[0], dict):
            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []

        text_chunks: list[str] = []
        fn_calls: list[GeminiFunctionCall] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "text" in part and isinstance(part["text"], str):
                text_chunks.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                raw_args = fc.get("args")
                fn_calls.append(
                    GeminiFunctionCall(
                        name=str(fc["name"]),
                        args=raw_args if isinstance(raw_args, dict) else {},
                    )
                )

        usage = data.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount") or 0)
        cached_tok = int(usage.get("cachedContentTokenCount") or 0)
        out_tok = int(usage.get("candidatesTokenCount") or 0)

        return GeminiTurnResult(
            text="".join(text_chunks).strip(),
            function_calls=fn_calls,
            raw_model_parts=parts,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            model=self.model,
        )
