from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from services.ai_guides import Guide


logger = logging.getLogger(__name__)

DEFAULT_GEMINI_PROVIDER = "vertex"
VERTEX_GEMINI_API_BASE = "https://aiplatform.googleapis.com/v1/publishers/google/models"
AISTUDIO_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_VERTEX_MODEL = "gemini-3.1-flash-lite"
DEFAULT_AISTUDIO_MODEL = "gemini-3.1-flash-lite-preview"
DEFAULT_GEMINI_MODEL = DEFAULT_VERTEX_MODEL
GEMINI_API_BASE = VERTEX_GEMINI_API_BASE

# 도구 설명에 싣는 안내 제목 수 상한 (프롬프트 토큰 제한)
MAX_GUIDE_INDEX = 40

# 100% 고정 영문 시스템 프롬프트 (~120토큰) -> Gemini 자동 프리픽스 캐싱 극대화
GEMINI_SYSTEM_INSTRUCTION = (
    "You are Hotong, the Hoseo University campus transport and life assistant.\n"
    "- Reply in natural, friendly Korean 해요체 (usually 2-3 short sentences, conversational rather than robotic).\n"
    "- Always call the relevant tool(s) for shuttle, city bus, subway, weather, notices, or campus/FAQ guides (fares, boarding rules, academic calendar/semester start dates, stop locations, app usage); "
    "never guess times, routes, live locations, forecasts, fares, or policies.\n"
    "- Continue the conversation naturally using prior turns and [RecentShown] if present "
    "(resolve follow-ups like '그거', '두 번째', '내려서', '그때', '반대로'); "
    "omit unspecified optional arguments when starting a new topic. "
    "Use 24h HH:mm for times and yyyy-MM-dd for dates. Never echo [Now] or [RecentShown].\n"
    "- Ground your answer strictly in tool results. If empty or failed, state it honestly. "
    "If a guide does not state what was asked (e.g. cash, outsiders, wheelchair, a phone number), say '확인된 안내가 없어요'; "
    "never infer restrictions or add contacts, places, or procedures it does not state.\n"
    "- If a question names no transport mode, place, or topic and no prior turn supplies one "
    "(e.g. '막차 몇 시야?', '몇 분 남았어?', '그거 얼마야?'), do not guess: call ask_user. "
    "In every other case never ask; answer with defaults right away.\n"
    "- Never tell the user to wait or that you will check; call the tool right away instead.\n"
    "- When answering with 2+ tools, write a separate short paragraph per topic and put its marker on its own line right after that paragraph (do not group markers at the end): "
    "[[card:shuttle]], [[card:city_bus]], [[card:subway]], [[card:weather]], [[card:notices]], or [[card:shuttle_stations]]. "
    "Never invent other [[card:...]] markers, and never output a card marker for FAQ/text-only answers.\n"
    "- For transport, highlight the best/first match clearly (including arrival time when available) "
    "and naturally mention the next option or key context if helpful.\n"
    "- Stay focused on the user's question without robotic filler closings."
)

# 슬림 도구 스키마 정의 (3B용 장황한 예시 문구 제거)
TOOL_DECLARATIONS: dict[str, dict[str, Any]] = {
    "get_shuttle": {
        "name": "get_shuttle",
        "description": (
            "Search Hoseo shuttle schedules or point-to-point journeys. "
            "Also use this with date to check whether shuttles run on a specific day (holiday, weekend, 크리스마스)."
        ),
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
        "description": (
            "Get city bus live positions or terminus departures (Asan: 순환5/1000/810-822, Cheonan: 24/81). "
            "It has no travel times: for how long a route takes or which route is faster, use only get_campus_guide."
        ),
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
        "description": "Get campus weather (current, 48h hourly, 7-day daily). Pass date/time if user asks a specific time or day.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "campus": {"type": "STRING", "enum": ["아산", "천안"], "description": "Campus."},
                "date": {"type": "STRING", "description": "Target date yyyy-MM-dd (omit for today)."},
                "time": {"type": "STRING", "description": "Target 24h HH:mm when user asks a specific time."},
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
    "get_campus_guide": {
        "name": "get_campus_guide",
        "description": (
            "Get shuttle boarding stop locations (all or specific station) or campus/Hotong FAQ "
            "(shuttle fare, boarding rules, academic calendar/semester shuttle start dates, "
            "general weekend/vacation policy, lost items, bus route roles and travel time, transfers, taxi pot/app guide). "
            "Also call it when the user lost something, needs a contact, wants to split a taxi fare, or compares bus travel times. "
            "For whether shuttles run on a specific day, use get_shuttle instead."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {
                    "type": "STRING",
                    "enum": [
                        "shuttle_stations",
                        "shuttle_fare",
                        "boarding_rules",
                        "academic_calendar",
                        "shuttle_policy",
                        "city_bus_guide",
                        "transfer_guide",
                        "app_guide",
                    ],
                    "description": "Topic category. Use shuttle_stations for boarding stop locations.",
                },
                "guideIds": {
                    "type": "ARRAY",
                    "items": {"type": "INTEGER"},
                    "description": (
                        "Ids from the guide list whose title covers the exact subject asked (max 3). "
                        "Pass [] when no title does; never pick a merely related one "
                        "(lost items or a semester start date are not covered by app settings or holiday operation). "
                        "If the question is ambiguous between titles (e.g. bus-to-bus or bus-to-train transfer), pass all of them."
                    ),
                },
                "query": {
                    "type": "STRING",
                    "description": "Always set: 2-4 Korean topic keywords. Never include names, phone numbers, or other personal details.",
                },
                "stationName": {"type": "STRING", "description": "Specific shuttle station name when asking where to board."},
            },
            "required": ["guideIds", "query"],
        },
    },
    # 프리픽스 캐시를 지키려고 항상 마지막에 둔다.
    "ask_user": {
        "name": "ask_user",
        "description": (
            "Ask one short clarifying question with tappable choices, instead of any other tool. "
            "Use ONLY when the transport mode, place, or topic is unknown and neither [RecentShown] nor prior turns settle it. "
            "Never use it for a missing origin, destination, station, direction, or date when the mode or topic is named; "
            "those have defaults."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "question": {"type": "STRING", "description": "One short Korean question in 해요체."},
                "options": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "2-4 distinct short Korean choices: modes (셔틀, 시내버스, 1호선 지하철) when the mode is unknown, stations or campuses when the place is unknown.",
                },
            },
            "required": ["question", "options"],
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
    call_id: str | None = None


@dataclass(frozen=True)
class GeminiTurnResult:
    text: str
    function_calls: list[GeminiFunctionCall]
    raw_model_parts: list[dict[str, Any]]
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    model: str


def get_gemini_provider() -> str:
    raw = (os.getenv("GEMINI_API_PROVIDER") or DEFAULT_GEMINI_PROVIDER).strip().lower()
    if raw in ("aistudio", "ai_studio", "developer", "studio"):
        return "aistudio"
    return "vertex"


def get_gemini_api_base(provider: str | None = None) -> str:
    override = (os.getenv("GEMINI_API_BASE") or "").strip().rstrip("/")
    if override:
        return override
    resolved = provider or get_gemini_provider()
    return AISTUDIO_GEMINI_API_BASE if resolved == "aistudio" else VERTEX_GEMINI_API_BASE


def get_gemini_model() -> str:
    configured = (os.getenv("GEMINI_MODEL") or "").strip()
    if configured:
        return configured
    return DEFAULT_AISTUDIO_MODEL if get_gemini_provider() == "aistudio" else DEFAULT_VERTEX_MODEL


def select_tool_declarations(
    message: str,
    *,
    has_history: bool,
    guides: Sequence[Guide] = (),
    allow_ask: bool = True,
) -> list[dict[str, Any]]:
    """모든 호통 도구 스키마를 항상 동일 순서로 고정 주입한다.

    키워드 누락으로 도구가 빠지는 문제("비가 올지도" 등)를 원천 차단하고,
    시스템 프롬프트 + 도구 스키마 프리픽스를 고정해 Vertex AI 자동 캐시 적중률을 높인다.
    [guides]의 제목 목록은 관리자가 안내를 고칠 때만 바뀌므로 프리픽스 캐시를 해치지 않는다.
    [allow_ask]가 False면 방금 되물었거나 조건이 이미 정해진 턴이므로 역질문 도구를 뺀다.
    """
    _ = (message, has_history)
    tools = [t for name, t in TOOL_DECLARATIONS.items() if allow_ask or name != "ask_user"]
    if not guides:
        return tools
    guide_list = "\n".join(f"{g.id}: {g.title}" for g in guides[:MAX_GUIDE_INDEX])
    guide_tool = TOOL_DECLARATIONS["get_campus_guide"]
    return [
        {**tool, "description": f"{tool['description']}\nGuide list (id: title):\n{guide_list}"}
        if tool is guide_tool
        else tool
        for tool in tools
    ]


class GeminiRestClient:
    """httpx 기반 Gemini 3.1 Flash-Lite REST 클라이언트 (추가 SDK 의존성 없음)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        api_base: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY") or "").strip()
        self.provider = (provider or get_gemini_provider()).strip().lower()
        self.api_base = (api_base.rstrip("/") if api_base else get_gemini_api_base(self.provider))
        self.model = (model or get_gemini_model()).strip()
        self.timeout = httpx.Timeout(timeout_seconds, connect=5.0)

    async def generate(
        self,
        *,
        contents: list[dict[str, Any]],
        tool_declarations: list[dict[str, Any]],
        disable_tool_calling: bool = False,
        system_instruction: str = GEMINI_SYSTEM_INSTRUCTION,
    ) -> GeminiTurnResult:
        if not self.api_key:
            raise GeminiClientError("GEMINI_API_KEY is not configured", status_code=503)

        url = f"{self.api_base}/{self.model}:generateContent"
        is_text_only = disable_tool_calling or not tool_declarations
        body: dict[str, Any] = {
            "systemInstruction": {
                "parts": [{"text": system_instruction}],
            },
            "contents": contents,
            "generationConfig": {
                "temperature": 0.3 if is_text_only else 0.2,
                "maxOutputTokens": 320,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        if tool_declarations:
            body["tools"] = [{"functionDeclarations": tool_declarations}]
            if disable_tool_calling:
                body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}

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
                raw_id = fc.get("id")
                fn_calls.append(
                    GeminiFunctionCall(
                        name=str(fc["name"]),
                        args=raw_args if isinstance(raw_args, dict) else {},
                        call_id=str(raw_id) if raw_id else None,
                    )
                )

        usage = data.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount") or 0)
        cached_tok = int(usage.get("cachedContentTokenCount") or 0)
        out_tok = int(usage.get("candidatesTokenCount") or 0) + int(
            usage.get("thoughtsTokenCount") or 0
        )

        return GeminiTurnResult(
            text="".join(text_chunks).strip(),
            function_calls=fn_calls,
            raw_model_parts=parts,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            model=self.model,
        )

    async def generate_stream(
        self,
        *,
        contents: list[dict[str, Any]],
        tool_declarations: list[dict[str, Any]],
        disable_tool_calling: bool = False,
        system_instruction: str = GEMINI_SYSTEM_INSTRUCTION,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Vertex AI / AI Studio `streamGenerateContent?alt=sse` 스트리밍 호출.

        텍스트 델타는 `("delta", str)`로 즉시 yield하고,
        스트림 종료 시 누적 결과를 `("result", GeminiTurnResult)`로 1회 yield한다.
        """
        if not self.api_key:
            raise GeminiClientError("GEMINI_API_KEY is not configured", status_code=503)

        url = f"{self.api_base}/{self.model}:streamGenerateContent?alt=sse"
        is_text_only = disable_tool_calling or not tool_declarations
        body: dict[str, Any] = {
            "systemInstruction": {
                "parts": [{"text": system_instruction}],
            },
            "contents": contents,
            "generationConfig": {
                "temperature": 0.3 if is_text_only else 0.2,
                "maxOutputTokens": 320,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        if tool_declarations:
            body["tools"] = [{"functionDeclarations": tool_declarations}]
            if disable_tool_calling:
                body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}

        text_chunks: list[str] = []
        fn_calls: list[GeminiFunctionCall] = []
        raw_parts: list[dict[str, Any]] = []
        in_tok = 0
        cached_tok = 0
        out_tok = 0

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    "POST",
                    url,
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": self.api_key,
                    },
                    json=body,
                ) as resp:
                    if resp.status_code >= 400:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        logger.warning("Gemini stream error %s: %s", resp.status_code, err_body[:300])
                        status_out = 429 if resp.status_code == 429 else 502
                        raise GeminiClientError(
                            f"Gemini API returned {resp.status_code}",
                            status_code=status_out,
                        )

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str or payload_str == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue

                        candidates = chunk.get("candidates") or []
                        if candidates and isinstance(candidates[0], dict):
                            content = candidates[0].get("content") or {}
                            parts = content.get("parts") or []
                            for part in parts:
                                if not isinstance(part, dict):
                                    continue
                                if "text" in part and isinstance(part["text"], str):
                                    delta_text = part["text"]
                                    if delta_text:
                                        text_chunks.append(delta_text)
                                        yield ("delta", delta_text)
                                fc = part.get("functionCall")
                                if isinstance(fc, dict) and fc.get("name"):
                                    raw_args = fc.get("args")
                                    raw_id = fc.get("id")
                                    fn_calls.append(
                                        GeminiFunctionCall(
                                            name=str(fc["name"]),
                                            args=raw_args if isinstance(raw_args, dict) else {},
                                            call_id=str(raw_id) if raw_id else None,
                                        )
                                    )
                                    raw_parts.append(part)
                                elif part.get("text") or part.get("thoughtSignature"):
                                    raw_parts.append(part)

                        usage = chunk.get("usageMetadata")
                        if isinstance(usage, dict):
                            if usage.get("promptTokenCount") is not None:
                                in_tok = int(usage.get("promptTokenCount") or 0)
                            if usage.get("cachedContentTokenCount") is not None:
                                cached_tok = int(usage.get("cachedContentTokenCount") or 0)
                            if (
                                usage.get("candidatesTokenCount") is not None
                                or usage.get("thoughtsTokenCount") is not None
                            ):
                                out_tok = int(usage.get("candidatesTokenCount") or 0) + int(
                                    usage.get("thoughtsTokenCount") or 0
                                )
                            if in_tok > 0 or cached_tok > 0 or out_tok > 0:
                                yield ("usage", (in_tok, cached_tok, out_tok))
        except GeminiClientError:
            raise
        except httpx.TimeoutException as exc:
            raise GeminiClientError(f"Gemini API timeout: {exc}", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise GeminiClientError(f"Gemini HTTP error: {exc}", status_code=502) from exc

        yield (
            "result",
            GeminiTurnResult(
                text="".join(text_chunks).strip(),
                function_calls=fn_calls,
                raw_model_parts=raw_parts,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                model=self.model,
            ),
        )
