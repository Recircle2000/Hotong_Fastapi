from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx


logger = logging.getLogger(__name__)

DEFAULT_GEMINI_PROVIDER = "vertex"
VERTEX_GEMINI_API_BASE = "https://aiplatform.googleapis.com/v1/publishers/google/models"
AISTUDIO_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_VERTEX_MODEL = "gemini-3.1-flash-lite"
DEFAULT_AISTUDIO_MODEL = "gemini-3.1-flash-lite-preview"
DEFAULT_GEMINI_MODEL = DEFAULT_VERTEX_MODEL
GEMINI_API_BASE = VERTEX_GEMINI_API_BASE

# 100% 고정 영문 시스템 프롬프트 (~120토큰) -> Gemini 자동 프리픽스 캐싱 극대화
# 모델이 조회 도구를 부르며 "이 조회 하나로 답할 수 있는지"를 직접 표시하는 인자
NEEDS_MORE_ARG = "needsMore"

GEMINI_SYSTEM_INSTRUCTION = (
    "You are Hotong, Hoseo University campus transport & life assistant.\n"
    "- Reply in friendly Korean 해요체.\n"
    "- Skip greetings, self-introductions, and meta-openers (e.g. '안녕하세요', '호통이에요', '안내해 드릴게요') unless the user greeted you.\n"
    "- Always call tools for shuttle, city bus, subway, train, weather, notices, or campus FAQ; never guess or say you will check.\n"
    "- Resolve follow-ups via prior turns/[RecentShown] ('그거', '내려서', '그때', '반대로'); omit unsaid optionals on new topics. "
    "Use 24h HH:mm & yyyy-MM-dd. Never echo [Now] or [RecentShown].\n"
    "- For connecting rides, look up the first ride, then the next from its arrival time. "
    "Set needsMore=true if another lookup/mode/topic/date is needed; else false.\n"
    "- Ground strictly in tool results. If a guide omits what was asked (cash, outsiders, wheelchair, phone), say '확인된 안내가 없어요'; never invent details.\n"
    "- Call ask_user ONLY when mode, place, and topic are all unknown from current & prior turns; otherwise answer with defaults.\n"
    "- For 2+ tools, write one short paragraph per topic followed on its own line by its marker: "
    "[[card:shuttle]], [[card:city_bus]], [[card:subway]], [[card:train]], [[card:weather]], [[card:notices]], [[card:shuttle_stations]]. "
    "Never invent markers or use them for FAQ.\n"
    "- App shows timetable cards: never list all times. State only the relevant departure (with arrival if given) plus any reason/caution/transfer note."
)

# 선택 인자로 두면 모델이 사용자가 말한 시각("오후", "2시쯤")이나 장소를 자주 빠뜨려서,
# 말하지 않았을 때도 "none"으로 꼭 채우게 한다. 문장마다 규칙을 더하는 대신 이 방식을 쓴다.
_AFTER_TIME = {
    "type": "STRING",
    "description": "Earliest departure 24h HH:mm (inclusive; +1m after shown). 'none' if unsaid; never current time.",
}

_BEFORE_TIME = {
    "type": "STRING",
    "description": "Latest departure 24h HH:mm (upper limit only; single time goes in afterTime).",
}
_AFTER_TIME_WITH_RIDE = {
    "type": "STRING",
    "description": "Earliest departure 24h HH:mm (inclusive; +1m after shown; prior ride arrival for transfers). 'none' if unsaid; never current time.",
}
_TRAVEL_DATE = {
    "type": "STRING",
    "description": "yyyy-MM-dd (keep prior turn day if unchanged; 'none' if never given).",
}

# 슬림 도구 스키마 정의 (3B용 장황한 예시 문구 제거)
TOOL_DECLARATIONS: dict[str, dict[str, Any]] = {
    "get_shuttle": {
        "name": "get_shuttle",
        "description": "Hoseo shuttle schedules/journeys, and whether shuttles run on a specific date (holiday/weekend).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin": {"type": "STRING", "description": "Boarding stop (incl. transfer arrival). 'none' if unsaid."},
                "destination": {"type": "STRING", "description": "Drop-off stop (incl. next ride station). 'none' if unsaid."},
                "date": {"type": "STRING", "description": "yyyy-MM-dd (omit for today)."},
                "afterTime": _AFTER_TIME,
                "beforeTime": _BEFORE_TIME,
                "arriveBy": {"type": "STRING", "description": "Arrival deadline 24h HH:mm."},
            },
            "required": ["origin", "destination", "afterTime"],
        },
    },
    "get_city_bus": {
        "name": "get_city_bus",
        "description": (
            "City bus live locations or terminus departures (Asan: 순환5/1000/810-822, Cheonan: 24/81). "
            "No travel times: for duration/fastest route, use get_campus_guide."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "campus": {"type": "STRING", "enum": ["아산", "천안"]},
                "origin": {"type": "STRING", "description": "Boarding stop."},
                "destination": {"type": "STRING", "description": "Destination keyword."},
                "afterTime": {"type": "STRING", "description": "24h HH:mm."},
                "beforeTime": {"type": "STRING", "description": "24h HH:mm."},
            },
        },
    },
    "get_subway": {
        "name": "get_subway",
        "description": "Line 1 subway schedule (아산/천안 only; 천안아산역→아산). Use get_train for KTX/Korail.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "stationName": {"type": "STRING", "description": "아산 or 천안."},
                "direction": {
                    "type": "STRING",
                    "enum": ["상행", "하행", "양방향"],
                    "description": "상행(서울)/하행(신창) only if clear from question/history; else 양방향.",
                },
                "date": _TRAVEL_DATE,
                "dayType": {"type": "STRING", "enum": ["평일", "주말"], "description": "General weekday/weekend only."},
                "afterTime": _AFTER_TIME_WITH_RIDE,
                "beforeTime": {"type": "STRING", "description": "24h HH:mm."},
            },
            "required": ["direction", "date", "afterTime"],
        },
    },
    "get_train": {
        "name": "get_train",
        "description": (
            "Korail train timetable nationwide (KTX/SRT/ITX/새마을/무궁화; not Line 1). "
            "Also for fares/seats/delays; asks user itself if destination missing."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origin": {"type": "STRING", "description": "Boarding station/city, or 'none' (searches nearby)."},
                "destination": {"type": "STRING", "description": "Arrival station/city, or 'none'."},
                "trainType": {
                    "type": "STRING",
                    "enum": ["KTX", "일반열차", "전체"],
                    "description": "KTX(incl. SRT) or 일반열차 only if named; else 전체.",
                },
                "pick": {"type": "STRING", "enum": ["next", "first", "last"], "description": "first/last only for day's first/last."},
                "date": _TRAVEL_DATE,
                "afterTime": _AFTER_TIME_WITH_RIDE,
                "beforeTime": _BEFORE_TIME,
                "arriveBy": {"type": "STRING", "description": "Arrival deadline 24h HH:mm."},
            },
            "required": ["origin", "destination", "trainType", "pick", "date", "afterTime"],
        },
    },
    "get_weather": {
        "name": "get_weather",
        "description": "Campus weather (current, 48h hourly, 7d daily).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "campus": {"type": "STRING", "enum": ["아산", "천안"]},
                "date": {"type": "STRING", "description": "yyyy-MM-dd (omit for today)."},
                "time": {"type": "STRING", "description": "24h HH:mm."},
            },
        },
    },
    "get_notices": {
        "name": "get_notices",
        "description": "Recent campus/transport notices.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "keyword": {"type": "STRING", "description": "Search keyword."},
                "limit": {"type": "INTEGER", "description": "1-5 (default 3)."},
            },
        },
    },
    "get_campus_guide": {
        "name": "get_campus_guide",
        "description": "Shuttle stop locations & campus/Hotong FAQ (fares, rules, lost items, contacts, taxi rules, bus travel times). Use get_shuttle for specific-day operation.",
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
                        "lost_contact",
                        "other",
                    ],
                    "description": (
                        "shuttle_stations(boarding), academic_calendar(semester/registration), "
                        "shuttle_policy(weekend/vacation/통학버스), city_bus_guide(route/fare/duration), "
                        "transfer_guide(inter-campus/transfers), app_guide(app/택시팟), lost_contact(lost/phone/errors)."
                    ),
                },
                "query": {"type": "STRING", "description": "2-4 Korean keywords; no personal info."},
                "stationName": {"type": "STRING", "description": "Shuttle station name."},
            },
            "required": ["topic", "query"],
        },
    },
    # 프리픽스 캐시를 지키려고 항상 마지막에 둔다.
    "ask_user": {
        "name": "ask_user",
        "description": "Ask one short clarifying question with 2-4 choices ONLY when mode, place, and topic are all unknown.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "question": {"type": "STRING", "description": "Short Korean 해요체 question."},
                "options": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "2-4 short Korean choices."},
            },
            "required": ["question", "options"],
        },
    },
}

# 현재 위치 조회를 지원하는 앱에만 붙이는 시내버스 인자. 위치는 앱이 기기 안에서 읽고 서버로 보내지 않는다.
_CURRENT_LOCATION_PROPERTIES: dict[str, Any] = {
    "useCurrentLocation": {
        "type": "BOOLEAN",
        "description": "True when asking for a live bus now from user's location without a named boarding stop/campus; omit for timetables/first/last/future.",
    },
    "destination": {
        "type": "STRING",
        "description": "Destination if said (아캠→아산캠퍼스, 천캠→천안캠퍼스, 학교→학교).",
    },
    "route": {"type": "STRING", "description": "Route number if said or from history (e.g. 24, 순환5)."},
}

# 앱이 로그인된 계정으로 택시팟을 조회할 수 있고 택시팟을 운영 중일 때만 붙이는 도구.
TAXI_PARTY_TOOL = "find_taxi_party"
_TAXI_PARTY_DECLARATION: dict[str, Any] = {
    "name": TAXI_PARTY_TOOL,
    "description": "Find/create shared-taxi groups (택시팟); app displays them directly (never claim none exist). Use get_campus_guide for rules/usage.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "departure": {"type": "STRING", "description": "Start place (아캠→아산캠퍼스, 천캠→천안캠퍼스, KTX역→천안아산역, 터미널/야우리→천안터미널)."},
            "destination": {"type": "STRING", "description": "End place (same naming)."},
            "date": {"type": "STRING", "description": "yyyy-MM-dd (omit for today)."},
            "time": {"type": "STRING", "description": "Departure 24h HH:mm (omit for now)."},
            "afterTime": {"type": "STRING", "description": "Range start 24h HH:mm."},
            "beforeTime": {"type": "STRING", "description": "Range end 24h HH:mm."},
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


def _with_needs_more(declaration: dict[str, Any]) -> dict[str, Any]:
    """조회 도구마다 더 찾아봐야 하는지를 꼭 표시하게 한다."""
    parameters = declaration["parameters"]
    return {
        **declaration,
        "parameters": {
            **parameters,
            "properties": {
                **parameters["properties"],
                NEEDS_MORE_ARG: {"type": "BOOLEAN", "description": "Is this lookup alone not enough?"},
            },
            "required": [*parameters.get("required", []), NEEDS_MORE_ARG],
        },
    }


def _with_current_location(tool: dict[str, Any]) -> dict[str, Any]:
    parameters = tool["parameters"]
    return {
        **tool,
        "parameters": {
            **parameters,
            "properties": {**parameters["properties"], **_CURRENT_LOCATION_PROPERTIES},
        },
    }


def select_tool_declarations(
    message: str,
    *,
    has_history: bool,
    allow_ask: bool = True,
    allow_current_location: bool = False,
    allow_taxi_party: bool = False,
    allowed_tools: set[str] | None = None,
) -> list[dict[str, Any]]:
    """호통 도구 스키마를 동일 순서로 주입한다.

    [allowed_tools]가 주어지면 해당 도구만 추려 3.1 입력 토큰을 줄인다.
    None이면 모든 도구를 주입한다.
    [allow_ask]가 False면 방금 되물었거나 조건이 이미 정해진 턴이므로 역질문 도구를 뺀다.
    [allow_current_location]이 True면 시내버스 도구에 현재 위치 인자를 더한다.
    [allow_taxi_party]가 True면 택시팟 찾기 도구를 더한다.
    """
    _ = (message, has_history)
    tools = [
        t if name == "ask_user" else _with_needs_more(t)
        for name, t in TOOL_DECLARATIONS.items()
        if (allow_ask or name != "ask_user") and (allowed_tools is None or name in allowed_tools)
    ]
    if allow_current_location:
        tools = [_with_current_location(t) if t["name"] == "get_city_bus" else t for t in tools]
    if allow_taxi_party and (allowed_tools is None or TAXI_PARTY_TOOL in allowed_tools):
        # ask_user는 항상 마지막에 둔다.
        end = len(tools) - 1 if tools and tools[-1]["name"] == "ask_user" else len(tools)
        tools.insert(end, _TAXI_PARTY_DECLARATION)
    return tools


def _tool_config(disable_tool_calling: bool) -> dict[str, Any]:
    """기본(AUTO)에서는 모델이 필수 인자를 빼먹을 수 있어, 스키마를 지킨 호출만 만들게 한다. 글로 답할 수도 있다."""
    return {"functionCallingConfig": {"mode": "NONE" if disable_tool_calling else "VALIDATED"}}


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
            body["toolConfig"] = _tool_config(disable_tool_calling)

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
            body["toolConfig"] = _tool_config(disable_tool_calling)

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
