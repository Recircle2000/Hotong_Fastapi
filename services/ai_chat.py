from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from schemas.ai import (
    AiChatRequest,
    AiChatResponse,
    AiClarificationPayload,
    AiThoughtStepPayload,
    AiUsagePayload,
)
from services.ai_cache import (
    build_public_cache_key,
    get_cached_ai_response,
    is_cacheable_result,
    set_cached_ai_response,
)
from services.ai_decision import (
    DECISION_MODEL,
    DecisionResult,
    RoutedQuestion,
    describe_route,
    suggest_tools_for_gemini,
    understand_question,
)
from services.ai_gemini import (
    GEMINI_SYSTEM_INSTRUCTION,
    NEEDS_MORE_ARG,
    TAXI_PARTY_TOOL,
    GeminiClientError,
    GeminiFunctionCall,
    GeminiRestClient,
    GeminiTurnResult,
    get_gemini_model,
    select_tool_declarations,
)
from services.ai_guard import (
    decision_tokens_as_input,
    estimate_cost_krw,
    estimate_decision_cost_krw,
    record_ai_usage,
)
from services.ai_guides import record_guide_miss
from services.ai_light import (
    LIGHT_SYSTEM_INSTRUCTION,
    build_light_prompt,
    can_answer_with_defaults,
    should_stop_for_clarification,
)
from services.ai_local_lookup import (
    build_city_bus_local_lookup,
    build_taxi_lookup,
)
from services.ai_question_stats import (
    APP,
    CACHED,
    LIGHT,
    PASSED,
    SENTENCE,
    question_kind,
    record_model_usage,
    record_question_kind,
    record_reader,
)
from services.ai_sentences import write_ride_answer
from services.ai_time_parser import build_turn_date_time_hint, format_hm, weekday_korean
from services.ai_tools import (
    ToolExecutionResult,
    format_guides_answer,
    has_selected_condition,
    run_ask_user,
    run_get_campus_guide,
    run_get_city_bus,
    run_get_notices,
    run_get_shuttle,
    run_get_subway,
    run_get_weather,
    verify_answer_against_cards,
    verify_answer_against_guides,
    off_day_notes,
)
from services.ai_train import TRAIN_TOOL, run_get_train, verify_train_answer
from services.app_settings import is_taxi_enabled
from services.weather_kma import KST


logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 3

_TOOL_LABELS: dict[str, str] = {
    "get_shuttle": "셔틀 시간표 확인",
    "get_city_bus": "시내버스 정보 확인",
    "get_subway": "1호선 지하철 시간표 확인",
    TRAIN_TOOL: "열차 시간표 확인",
    "get_weather": "캠퍼스 날씨 확인",
    "get_notices": "공지사항 확인",
    "get_campus_guide": "호통 안내 정보 확인",
    TAXI_PARTY_TOOL: "택시팟 조건 확인",
    "ask_user": "질문 내용 확인",
}

_TOOL_RUNNING_LABELS: dict[str, str] = {
    "get_shuttle": "셔틀 시간표 확인 중",
    "get_city_bus": "시내버스 정보 확인 중",
    "get_subway": "1호선 지하철 시간표 확인 중",
    TRAIN_TOOL: "열차 시간표 확인 중",
    "get_weather": "캠퍼스 날씨 확인 중",
    "get_notices": "공지사항 확인 중",
    "get_campus_guide": "호통 안내 정보 확인 중",
    TAXI_PARTY_TOOL: "택시팟 조건 확인 중",
    "ask_user": "질문 내용 확인 중",
}


_ANY_CARD_MARKER_RE = re.compile(r"\[\[card:([a-z0-9_]+)\]\]", re.IGNORECASE)


def _card_slot_name(card: dict[str, Any]) -> str:
    ctype = str(card.get("type") or "")
    if ctype in ("shuttle_journey", "shuttle_departures"):
        return "shuttle"
    return ctype


def _strip_invalid_card_markers(text: str, cards: list[dict[str, Any]]) -> str:
    """실제 카드가 없는 슬롯이나 모델이 지어낸 [[card:...]] 마커를 제거한다."""
    valid_slots = {_card_slot_name(c) for c in cards}

    def _replace(match: re.Match[str]) -> str:
        slot = match.group(1).lower()
        return match.group(0) if slot in valid_slots else ""

    cleaned = _ANY_CARD_MARKER_RE.sub(_replace, text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _card_identity_key(card: dict[str, Any]) -> str:
    """같은 타입이라도 목적지·캠퍼스·역이 다른 카드(예: 천안역 셔틀 vs 천안아산역 셔틀)는 공존시킨다."""
    ctype = str(card.get("type") or "")
    if ctype == "shuttle_journey":
        return f"{ctype}:{card.get('origin')}:{card.get('destination')}:{card.get('dateLabel')}"
    if ctype == "shuttle_departures":
        return f"{ctype}:{card.get('campus')}:{card.get('dateLabel')}"
    if ctype == "city_bus":
        return (
            f"{ctype}:{card.get('campus')}:{card.get('destinationFilter') or ''}:"
            f"{bool(card.get('isHeadingToCampus'))}:{card.get('referenceStopName') or ''}"
        )
    if ctype == "subway":
        return f"{ctype}:{card.get('stationName')}:{card.get('dayType')}"
    if ctype == "train":
        stations = ",".join(group["station"] for group in card["stations"])
        return f"{ctype}:{stations}:{','.join(card['destinations'])}:{card['dateLabel']}"
    if ctype == "weather":
        return f"{ctype}:{card.get('campus')}:{card.get('targetLabel') or ''}"
    if ctype == "notices":
        return f"{ctype}:{card.get('keyword') or ''}"
    if ctype == "shuttle_stations":
        return f"{ctype}:{card.get('query') or 'all'}"
    return ctype


def _debug_telemetry_allowed() -> bool:
    return (os.getenv("AI_DEBUG_TELEMETRY") or "").strip().lower() in ("1", "true", "yes", "on")


def _build_user_turn_prompt(req: AiChatRequest, now: datetime) -> str:
    dt = now.astimezone(KST)
    header_lines = [
        f"[Now: {dt.strftime('%Y-%m-%d')}({weekday_korean(dt.weekday())}) "
        f"{format_hm(dt)} | Campus: {req.campus}]"
    ]
    if req.recent_context:
        header_lines.append(f"[RecentShown: {req.recent_context}]")
    header = "\n".join(header_lines)
    hint = build_turn_date_time_hint(req.message, dt)
    if hint:
        return f"{header}\n{req.message}\n({hint})"
    return f"{header}\n{req.message}"


def _ask_user_allowed(req: AiChatRequest) -> bool:
    """방금 되물었거나 선택 조건이 붙은 질문에는 연달아 되묻지 않는다.

    역질문으로 끝난 턴은 앱이 답변을 남기지 않아 히스토리가 사용자 메시지로 끝난다.
    """
    just_asked = bool(req.history) and req.history[-1].role == "user"
    return not just_asked and not has_selected_condition(req.message)


def _guide_day_notes(db: Session, req: AiChatRequest, tool_name: str, now: datetime) -> str:
    """안내 본문에는 날짜별 사실이 없으므로, 이어지는 질문이면 대화 속 날짜의 공휴일 여부를 덧붙인다."""
    if tool_name != "get_campus_guide" or not req.history:
        return ""
    text = "\n".join([req.recent_context or "", req.history[-1].text])
    return off_day_notes(db, text, now.astimezone(KST).date())


def _model_call_args(
    *,
    contents: list[dict[str, Any]],
    tool_declarations: list[dict[str, Any]],
    is_final_round: bool,
    light_prompt: str | None,
) -> dict[str, Any]:
    """light_prompt가 있으면 도구 없이 요약 정보(이어지는 질문이면 최근 대화 몇 줄 포함)만 보내는 가벼운 호출로 바꾼다."""
    if light_prompt is not None:
        return {
            "contents": [{"role": "user", "parts": [{"text": light_prompt}]}],
            "tool_declarations": [],
            "system_instruction": LIGHT_SYSTEM_INSTRUCTION,
        }
    return {
        "contents": contents,
        "tool_declarations": tool_declarations,
        "disable_tool_calling": is_final_round,
    }


# 안내를 찾았지만 물어본 내용이 본문에 없을 때 모델이 쓰는 표현(시스템 프롬프트의 고정 문구와 그 변형)
_NOT_COVERED_RE = re.compile(
    r"(?:확인|등록)된\s*(?:안내|정보|바)[가는]?\s*없"
    r"|(?:정보|안내)(?:에|에는|에서는)?\s*(?:따로\s*|구체적으로\s*)?"
    r"(?:없|포함되어\s*있지\s*않|명시되어\s*있지\s*않|나와\s*있지\s*않)"
)


def _unanswered_guide_calls(
    calls: list[tuple[dict[str, Any], ToolExecutionResult]],
    final_text: str,
    *,
    only_guides: bool,
) -> list[dict[str, Any]]:
    """맞는 안내가 없었거나, 있어도 본문에 답이 없던 안내 호출의 인자를 반환한다."""
    faq_calls = [(args, res) for args, res in calls if res.payload.get("mode") == "faq"]
    not_covered = only_guides and bool(_NOT_COVERED_RE.search(final_text))
    return [args for args, res in faq_calls if not res.guides or not_covered]


def _finalize_answer(
    *,
    req: AiChatRequest,
    raw_text: str,
    cards: list[dict[str, Any]],
    tool_runs: list[tuple[str, ToolExecutionResult]],
    needs_departure: bool = True,
) -> tuple[str, bool, str | None]:
    """카드 마커를 정리하고 답변을 카드 또는 안내 본문과 대조한다."""
    faq_only = bool(tool_runs) and not cards and all(
        name == "get_campus_guide" and result.payload.get("mode") == "faq"
        for name, result in tool_runs
    )
    train_results = [result for name, result in tool_runs if name == TRAIN_TOOL and result.facts]
    if train_results:
        others = [result for name, result in tool_runs if name != TRAIN_TOOL]
        return verify_train_answer(_strip_invalid_card_markers(raw_text, cards), train_results, others)
    if not faq_only:
        fallback = (
            "정보를 확인했어요. 아래 카드를 참고해 주세요."
            if cards
            else "답변을 만들지 못했어요. 조금 다르게 다시 물어봐 주세요."
        )
        answer = _strip_invalid_card_markers(raw_text or fallback, cards)
        cardless = [result for _, result in tool_runs if result.card is None]
        return verify_answer_against_cards(answer, cards, cardless, needs_departure=needs_departure)

    guides = list({g.id: g for _, result in tool_runs for g in result.guides}.values())
    best_guides = list({g.id: g for _, result in tool_runs for g in result.best_guides}.values())
    answer = _strip_invalid_card_markers(raw_text, cards)
    if not answer:
        return format_guides_answer(best_guides), False, None
    return verify_answer_against_guides(
        answer,
        guides,
        best_guides=best_guides,
        question=req.message,
        context_text="\n".join([req.recent_context or "", *(h.text for h in req.history)]),
    )


def _build_debug_input(
    tool_declarations: list[dict[str, Any]],
    turn_prompt: str,
    light_prompt: str | None,
    easy: _EasyQuestion | None = None,
) -> str:
    if easy is not None and easy.answer is not None:
        return "AI를 부르지 않고 서버가 조회 결과로 문장을 만들었습니다."
    if easy is not None and light_prompt is not None:
        return f"=== LIGHT SYSTEM INSTRUCTION ===\n{LIGHT_SYSTEM_INSTRUCTION}\n\n=== LIGHT PROMPT ===\n{light_prompt}"
    text = (
        f"=== SYSTEM INSTRUCTION ===\n{GEMINI_SYSTEM_INSTRUCTION}\n\n"
        f"=== REGISTERED TOOLS ({len(tool_declarations)}) ===\n"
        + ", ".join(t["name"] for t in tool_declarations)
        + f"\n\n=== USER TURN PROMPT ===\n{turn_prompt}"
    )
    if light_prompt is not None:
        text += (
            f"\n\n=== LIGHT SYSTEM INSTRUCTION ===\n{LIGHT_SYSTEM_INSTRUCTION}"
            f"\n\n=== LIGHT PROMPT ===\n{light_prompt}"
        )
    return text


def _drop_empty_args(args: dict[str, Any], now: datetime) -> dict[str, Any]:
    """모델이 말하지 않았다는 뜻으로 채운 값("none", 00:00, 지금 시각)을 조회 조건에서 뺀다."""
    empty = {"", "none", "null"}
    result = {
        key: value
        for key, value in args.items()
        if key != NEEDS_MORE_ARG and (not isinstance(value, str) or value.strip().lower() not in empty)
    }
    is_today = str(result.get("date") or now.date().isoformat()) == now.date().isoformat()
    if result.get("afterTime") == "00:00" or (is_today and result.get("afterTime") == format_hm(now)):
        del result["afterTime"]
    return result


def _count_question(req: AiChatRequest, calls: Sequence[tuple[str, dict[str, Any]]] | None, now: datetime) -> None:
    """질문 종류별 횟수만 남긴다. [calls]가 None이면 공용 캐시로 답한 질문이다."""
    cleaned = [(name, _drop_empty_args(args, now)) for name, args in calls or ()]
    record_question_kind(
        CACHED if calls is None else question_kind(cleaned, now),
        is_first=not req.history and not (req.recent_context or "").strip(),
        now=now,
    )


async def _execute_tool(
    *,
    db: Session,
    tool_name: str,
    args: dict[str, Any],
    default_campus: str,
    user_message: str,
    now: datetime,
    allow_ask: bool = False,
    history: str = "",
    earlier: Sequence[ToolExecutionResult] = (),
) -> ToolExecutionResult:
    if tool_name == "ask_user":
        return run_ask_user(
            args=args,
            user_message=user_message,
            allowed=allow_ask and not can_answer_with_defaults(user_message),
        )
    args = _drop_empty_args(args, now)
    if tool_name == "get_shuttle":
        return run_get_shuttle(
            db=db,
            args=args,
            default_campus=default_campus,
            user_message=user_message,
            now=now,
        )
    if tool_name == "get_city_bus":
        return await run_get_city_bus(
            db=db,
            args=args,
            default_campus=default_campus,
            user_message=user_message,
            now=now,
        )
    if tool_name == "get_subway":
        return run_get_subway(
            db=db,
            args=args,
            default_campus=default_campus,
            user_message=user_message,
            now=now,
        )
    if tool_name == TRAIN_TOOL:
        # 앞서 셔틀을 조회했을 수 있다. 공공데이터 응답을 기다리는 동안 DB 커넥션을 점유하지 않도록 먼저 반납한다.
        db.rollback()
        return await run_get_train(
            args=args, user_message=user_message, now=now, history=history, earlier=earlier
        )
    if tool_name == "get_weather":
        return run_get_weather(
            db=db,
            args=args,
            default_campus=default_campus,
            user_message=user_message,
            now=now,
        )
    if tool_name == "get_notices":
        return run_get_notices(
            db=db,
            args=args,
            now=now,
        )
    if tool_name == "get_campus_guide":
        return run_get_campus_guide(
            db=db,
            args=args,
            user_message=user_message,
            now=now,
        )
    if tool_name == TAXI_PARTY_TOOL:
        # 다른 정보와 함께 물은 경우. 조회 결과는 앱이 답변 바로 아래에 붙인다.
        return ToolExecutionResult(
            payload={
                "shownByApp": True,
                "note": (
                    "The app writes the whole 택시팟 answer itself, right below yours, and there may be none. "
                    "Answer only the other parts and never mention 택시팟 or taxis at all: "
                    "do not recommend them, not even as an alternative when nothing else runs, "
                    "and do not tell the user to check them."
                ),
            },
            detail="앱에서 택시팟을 조회해요",
        )
    return ToolExecutionResult(
        payload={"error": f"Unknown tool: {tool_name}"},
        detail="알 수 없는 도구",
    )


@dataclass(frozen=True)
class _EasyQuestion:
    """Decision 2가 이해하고 서버 조회까지 끝낸 질문."""

    turn: GeminiTurnResult
    # 앱이 직접 조회할 질문이면 None.
    result: ToolExecutionResult | None = None
    elapsed_ms: int = 0
    # 서버가 쓴 답. None이면 가벼운 모델 호출로 답을 쓴다.
    answer: str | None = None
    asks_ride_time: bool = False


async def _read_easy_question(
    *,
    db: Session,
    req: AiChatRequest,
    now: datetime,
    allow_ask: bool = False,
    allow_local_lookup: bool = False,
    allow_taxi_lookup: bool = False,
    include_debug: bool = False,
) -> tuple[_EasyQuestion | None, int, dict[str, Any] | None, set[str] | None]:
    """질문을 싼 모델로 이해하고 미리 조회한다. (쓸 수 있는 결과, Decision 2 토큰, 생각 과정 단계, 추천 도구 집합)을 반환한다.

    조회 결과로 바로 답할 수 없으면 None을 돌려줘 기존 Gemini가 처음부터 다시 판단하게 한다.
    """
    if has_selected_condition(req.message):
        return None, 0, None, None
    # 방금 되물었거나(히스토리가 사용자 메시지로 끝남) 앞 대화 없이 카드만 있으면 무엇을 이어받을지 알 수 없다.
    if req.history[-1].role == "user" if req.history else (req.recent_context or "").strip():
        return None, 0, None, None
    # 외부 응답을 기다리는 동안 DB 커넥션을 점유하지 않도록 먼저 반납한다.
    db.rollback()
    started = time.monotonic()
    decision = await understand_question(
        message=req.message,
        campus=req.campus,
        now=now,
        history=req.history,
        recent_context=req.recent_context or "",
        allow_ask=allow_ask,
        allow_local_lookup=allow_local_lookup,
        allow_taxi_lookup=allow_taxi_lookup,
    )
    if not decision.input_tokens:
        return None, 0, None, None
    elapsed_ms = int((time.monotonic() - started) * 1000)
    easy = None
    if decision.routed is not None:
        try:
            easy = await _look_up_easy_question(
                db=db, req=req, now=now, routed=decision.routed, allow_ask=allow_ask
            )
        except asyncio.CancelledError:
            # 조회를 기다리는 동안 연결이 끊겨도 이미 쓴 토큰은 정산한다.
            try:
                _settle_usage(
                    db,
                    total_in=decision_tokens_as_input(decision.input_tokens),
                    total_cached_in=0,
                    total_out=0,
                    decision_tokens=decision.input_tokens,
                    now=now,
                )
            except Exception:
                db.rollback()
                logger.exception("Failed to record cancelled Decision 2 usage")
            raise
        except Exception:
            db.rollback()
            logger.exception("Easy question lookup failed")
    if easy is None:
        handling = PASSED
    elif easy.answer is not None or (easy.result is not None and easy.result.clarification is not None):
        handling = SENTENCE
    elif easy.result is None:
        handling = APP
    else:
        handling = LIGHT
    record_reader(handling=handling, is_follow_up=bool(req.history), now=now)
    step = _understanding_step(
        req, decision, now, is_easy=easy is not None, elapsed_ms=elapsed_ms, include_debug=include_debug
    )
    candidate_tools = (
        None
        if easy is not None
        else suggest_tools_for_gemini(
            decision.answers,
            message=req.message,
            history=req.history,
            recent_context=req.recent_context or "",
        )
    )
    return easy, decision.input_tokens, step, candidate_tools


def _settle_usage(
    db: Session, *, total_in: int, total_cached_in: int, total_out: int, decision_tokens: int, now: datetime
) -> float:
    """월별 총계는 DB에, 모델별 사용량은 Redis에 남긴다. total_in에는 환산한 Decision 2 토큰이 들어 있다."""
    cost = record_ai_usage(
        db,
        input_tokens=total_in,
        cached_input_tokens=total_cached_in,
        output_tokens=total_out,
        cache_hit=False,
        now=now,
    )
    if decision_tokens:
        record_model_usage(DECISION_MODEL, input_tokens=decision_tokens, now=now)
    gemini_in = total_in - decision_tokens_as_input(decision_tokens)
    if gemini_in > 0 or total_out > 0:
        record_model_usage(
            get_gemini_model(),
            input_tokens=gemini_in,
            cached_input_tokens=total_cached_in,
            output_tokens=total_out,
            now=now,
        )
    return cost


def _model_label(model_id: str, *, include_debug: bool) -> str:
    """디버그에서는 실제 모델명, 릴리즈에서는 친숙한 표시명을 돌려준다."""
    normalized = (model_id or "").strip().lower()
    if normalized == DECISION_MODEL:
        return "Gemini Decision 2" if include_debug else "빠른 분류 AI"
    if not include_debug:
        return "정밀 AI"
    if normalized.startswith("gemini-3.1-flash-lite"):
        return "Gemini 3.1 Flash-Lite"
    return model_id or "Gemini"


def _cache_hit_detail(*, include_debug: bool) -> str:
    return "공용 캐시 (AI 미호출)" if include_debug else "저장된 답변 사용"


def _compose_label(easy: _EasyQuestion | None, *, answered_by_template: bool = False) -> str:
    if answered_by_template:
        return "시간표로 답변 작성 완료"
    if easy is not None and easy.answer is not None:
        return "시간표로 답변 작성 완료" if easy.turn.function_calls else "답변 작성 완료"
    return "답변 작성 완료"


def _compose_detail(
    easy: _EasyQuestion | None,
    *,
    light_prompt: str | None,
    model_used: str,
    include_debug: bool,
    answered_by_template: bool = False,
) -> str:
    if answered_by_template:
        return "시간표 템플릿 (LLM 미사용)" if include_debug else "시간표 자동 정리"
    if easy is not None and easy.answer is not None:
        if easy.turn.function_calls:
            return "시간표 템플릿 (LLM 미사용)" if include_debug else "시간표 자동 정리"
        return "고정 안내 (LLM 미사용)" if include_debug else "기본 안내 응답"
    label = _model_label(model_used, include_debug=include_debug)
    if light_prompt is not None and include_debug:
        return f"{label} (경량)"
    return label


def _clarification_card_answer(
    tool_runs: Sequence[tuple[str, ToolExecutionResult]],
    cards: Sequence[dict[str, Any]],
    now: datetime,
    *,
    is_follow_up: bool,
) -> str | None:
    """되묻기 직전 이미 교통 카드 1건이 나왔으면 추가 LLM 호출 없이 정해진 문장으로 답한다."""
    if len(cards) != 1:
        return None
    card_run = next((result for _, result in reversed(tool_runs) if result.card is not None), None)
    if card_run is None:
        return None
    return write_ride_answer(card_run, now, is_follow_up=is_follow_up)


def _step_usage_dict(
    *,
    model: str,
    input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
) -> dict[str, Any]:
    cost = (
        estimate_decision_cost_krw(input_tokens)
        if model == DECISION_MODEL
        else estimate_cost_krw(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
        )
    )
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "estimated_cost_krw": round(cost, 4),
        "cache_hit": False,
        "model": model,
    }


def _understanding_step(
    req: AiChatRequest, decision: DecisionResult, now: datetime, *, is_easy: bool, elapsed_ms: int, include_debug: bool
) -> dict[str, Any]:
    """질문 1차 의도 분류 단계를 디버그/릴리즈 모두에 내려준다."""
    decision_label = _model_label(DECISION_MODEL, include_debug=include_debug)
    if is_easy and decision.routed is not None:
        route_desc = describe_route(decision.routed, now)
        detail = f"{decision_label} · {route_desc}" if route_desc else decision_label
        label = "질문 의도 분류 완료"
    else:
        detail = f"{decision_label} · 정밀 분석으로 전환"
        label = "1차 의도 분류"
    step: dict[str, Any] = {
        "id": "analyze_intent",
        "label": label,
        "status": "done",
        "detail": detail,
        "elapsed_ms": elapsed_ms,
        "is_tool": False,
    }
    if include_debug:
        if is_easy:
            outcome = "직접 처리"
        elif decision.routed is not None:
            outcome = f"{get_gemini_model()}로 넘김: 조회 결과로 답할 수 없음"
        else:
            outcome = f"{get_gemini_model()}로 넘김: 확신이 낮거나 맡을 수 없는 질문"
        chosen = "\n".join(
            f"{key}: {answer.get('choice') or round(float(answer.get('noul') or 0), 2)}"
            f" ({float(answer.get('confidence') or 0):.2f})"
            for key, answer in decision.answers.items()
        )
        step |= {
            "debug_input": f"=== {DECISION_MODEL} ===\n이전 대화 {len(req.history)}건\n질문: {req.message}",
            "debug_output": f"{outcome}\n\n{chosen}",
            "usage": _step_usage_dict(model=DECISION_MODEL, input_tokens=decision.input_tokens),
        }
    return step


async def _look_up_easy_question(
    *, db: Session, req: AiChatRequest, now: datetime, routed: RoutedQuestion, allow_ask: bool = False
) -> _EasyQuestion | None:
    if routed.direct_answer is not None:
        direct_turn = GeminiTurnResult(
            text=routed.direct_answer,
            function_calls=[],
            raw_model_parts=[],
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            model=DECISION_MODEL,
        )
        return _EasyQuestion(direct_turn, answer=routed.direct_answer)

    call = GeminiFunctionCall(name=routed.tool, args=routed.args)
    turn = GeminiTurnResult(
        text="",
        function_calls=[call],
        raw_model_parts=[],
        input_tokens=0,
        cached_input_tokens=0,
        output_tokens=0,
        model=DECISION_MODEL,
    )
    if routed.tool == TAXI_PARTY_TOOL:
        return _EasyQuestion(turn)
    if routed.args.get("useCurrentLocation"):
        handed = build_city_bus_local_lookup(message=req.message, function_calls=[call], now=now)
        return _EasyQuestion(turn) if handed is not None else None

    started = time.monotonic()
    result = await _execute_tool(
        db=db,
        tool_name=routed.tool,
        args=routed.args,
        default_campus=req.campus,
        user_message=routed.tool_message or req.message,
        now=now,
        allow_ask=allow_ask and routed.tool == "ask_user",
        history=" ".join(h.text for h in req.history if h.role == "user"),
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    # 안내를 못 찾았으면 검색어까지 만들 수 있는 기존 Gemini가 다시 찾는다.
    if result.payload.get("error") or (routed.tool == "get_campus_guide" and not result.payload.get("matched")):
        return None
    if req.history and result.clarification is not None:
        return None  # 되묻기 전에 앞 대화에 답이 있는지 기존 Gemini가 다시 본다.
    if routed.asks_ride_time:
        answer = write_ride_answer(result, now, is_follow_up=bool(req.history), follows_shown=routed.follows_shown)
        if answer:
            return _EasyQuestion(turn, result, elapsed_ms, answer, asks_ride_time=True)
    about = {"message": req.message, "tool_name": routed.tool, "args": routed.args, "result": result}
    if should_stop_for_clarification(**about) or build_light_prompt(**about, now=now) is not None:
        return _EasyQuestion(turn, result, elapsed_ms, asks_ride_time=routed.asks_ride_time)
    return None


async def run_ai_chat_turn(
    *,
    db: Session,
    req: AiChatRequest,
    gemini_client: GeminiRestClient | None = None,
    now: datetime | None = None,
) -> AiChatResponse:
    """서버 주도 호통 AI 1턴 실행: 공용 캐시 -> Gemini 3.1 Flash-Lite + 내부 도구 루프 -> 검증 -> 정산."""
    current_now = (now or datetime.now(KST)).astimezone(KST)
    include_debug = req.include_debug and _debug_telemetry_allowed()

    # 1) 전교생 공용 캐시 확인 (단순 날씨 / 최신 공지)
    cache_key, cache_ttl = build_public_cache_key(
        db=db,
        message=req.message,
        history_len=len(req.history),
        campus=req.campus,
        now=current_now,
        recent_context=req.recent_context,
    )
    cached = get_cached_ai_response(cache_key)
    if cached is not None:
        record_ai_usage(
            db,
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            cache_hit=True,
            now=current_now,
        )
        _count_question(req, None, current_now)
        return AiChatResponse(
            text=str(cached.get("text") or ""),
            cards=list(cached.get("cards") or []),
            clarification=None,
            steps=[
                AiThoughtStepPayload(
                    id="cache_hit",
                    label="공용 캐시에서 즉시 응답",
                    status="done",
                    detail=_cache_hit_detail(include_debug=include_debug),
                    elapsed_ms=0,
                    is_tool=False,
                )
            ],
            usage=AiUsagePayload(
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                total_tokens=0,
                estimated_cost_krw=0.0,
                cache_hit=True,
                model=str(cached.get("model") or get_gemini_model()),
            ),
        )

    client = gemini_client or GeminiRestClient()
    turn_prompt = _build_user_turn_prompt(req, current_now)
    ask_allowed = _ask_user_allowed(req)
    tool_declarations = select_tool_declarations(
        req.message,
        has_history=bool(req.history),
        allow_ask=ask_allowed,
    )

    # 2) 대화 히스토리(최근 3턴, 텍스트만) + 현재 턴 조립
    contents: list[dict[str, Any]] = []
    for h in req.history[-6:]:
        role = "model" if h.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": h.text}]})
    contents.append({"role": "user", "parts": [{"text": turn_prompt}]})

    cards: list[dict[str, Any]] = []
    clarification_dict: dict[str, Any] | None = None
    steps: list[AiThoughtStepPayload] = []

    total_cached_in = 0
    total_out = 0
    model_used = client.model
    final_raw_text = ""
    tool_seq = 0
    light_prompt: str | None = None
    tool_runs: list[tuple[str, ToolExecutionResult]] = []
    guide_calls: list[tuple[dict[str, Any], ToolExecutionResult]] = []
    all_calls: list[tuple[str, dict[str, Any]]] = []
    usage_recorded = False
    turn_cost_krw = 0.0

    easy, decision_tokens, understanding, candidate_tools = await _read_easy_question(
        db=db, req=req, now=current_now, allow_ask=ask_allowed, include_debug=include_debug
    )
    if candidate_tools is not None:
        tool_declarations = select_tool_declarations(
            req.message,
            has_history=bool(req.history),
            allow_ask=ask_allowed,
            allowed_tools=candidate_tools,
        )
    total_in = decision_tokens_as_input(decision_tokens)
    if understanding is not None:
        steps.append(AiThoughtStepPayload(**understanding))

    compose_elapsed_ms: int | None = None
    compose_usage: dict[str, Any] | None = None
    deep_step_id = "analyze_deep" if understanding is not None else "analyze_intent"
    deep_in = 0
    deep_cached = 0
    deep_out = 0
    deep_elapsed_ms = 0
    force_final_answer = False
    answered_by_template = False

    # 3) Gemini <-> 내부 도구 루프 (최대 MAX_TOOL_ROUNDS)
    # 마지막 라운드에서도 tools 스키마는 유지하고 functionCallingConfig.mode="NONE"으로
    # 호출해야 Vertex AI가 기존 functionCall 이력을 참고해 정상 텍스트 답변을 생성한다.
    try:
        for round_idx in range(MAX_TOOL_ROUNDS + 1):
            is_final_round = force_final_answer or round_idx >= MAX_TOOL_ROUNDS
            is_easy_round = easy is not None and round_idx == 0
            if is_easy_round:
                res = easy.turn
            else:
                # 외부 LLM 응답 대기 동안 DB 커넥션을 점유하지 않도록 먼저 반납한다.
                db.rollback()
                round_started = time.monotonic()
                res = await client.generate(
                    **_model_call_args(
                        contents=contents,
                        tool_declarations=tool_declarations,
                        is_final_round=is_final_round,
                        light_prompt=light_prompt,
                    )
                )
                round_elapsed_ms = int((time.monotonic() - round_started) * 1000)
                if res.function_calls:
                    deep_in += res.input_tokens
                    deep_cached += res.cached_input_tokens
                    deep_out += res.output_tokens
                    deep_elapsed_ms += round_elapsed_ms
                    deep_step = AiThoughtStepPayload(
                        id=deep_step_id,
                        label="정밀 의도 파악 완료",
                        status="done",
                        detail=_model_label(res.model, include_debug=include_debug),
                        elapsed_ms=deep_elapsed_ms,
                        is_tool=False,
                        usage=(
                            AiUsagePayload(
                                **_step_usage_dict(
                                    model=res.model,
                                    input_tokens=deep_in,
                                    cached_input_tokens=deep_cached,
                                    output_tokens=deep_out,
                                )
                            )
                            if include_debug
                            else None
                        ),
                    )
                    steps = [s for s in steps if s.id != deep_step_id]
                    steps.append(deep_step)
                else:
                    if round_idx == 0:
                        steps.append(
                            AiThoughtStepPayload(
                                id=deep_step_id,
                                label="정밀 의도 파악 완료",
                                status="done",
                                detail=_model_label(res.model, include_debug=include_debug),
                                elapsed_ms=round_elapsed_ms,
                                is_tool=False,
                            )
                        )
                    compose_elapsed_ms = round_elapsed_ms
                    if include_debug:
                        compose_usage = _step_usage_dict(
                            model=res.model,
                            input_tokens=res.input_tokens,
                            cached_input_tokens=res.cached_input_tokens,
                            output_tokens=res.output_tokens,
                        )
            total_in += res.input_tokens
            total_cached_in += res.cached_input_tokens
            total_out += res.output_tokens
            model_used = res.model

            if not res.function_calls:
                final_raw_text = res.text
                break
            all_calls.extend((fc.name, fc.args) for fc in res.function_calls)

            # 모델의 functionCall 파트를 그대로 히스토리에 추가
            contents.append({"role": "model", "parts": res.raw_model_parts})

            response_parts: list[dict[str, Any]] = []
            asked_in_round = False
            for fc in res.function_calls:
                tool_seq += 1
                t0 = time.monotonic()
                try:
                    exec_res = easy.result if is_easy_round else await _execute_tool(
                        db=db,
                        tool_name=fc.name,
                        args=fc.args,
                        default_campus=req.campus,
                        user_message=req.message,
                        now=current_now,
                        allow_ask=ask_allowed and round_idx == 0 and len(res.function_calls) == 1,
                        history=" ".join(h.text for h in req.history if h.role == "user"),
                        earlier=[result for _, result in tool_runs],
                    )
                    status_val = "failed" if exec_res.payload.get("error") else "done"
                except Exception:
                    db.rollback()
                    logger.exception("Server AI tool %s failed", fc.name)
                    exec_res = ToolExecutionResult(
                        payload={"error": "도구 조회 중 일시적인 오류가 발생했습니다."},
                        detail="일시적인 조회 오류가 발생했어요",
                    )
                    status_val = "failed"
                elapsed_ms = easy.elapsed_ms if is_easy_round else int((time.monotonic() - t0) * 1000)
                if fc.name != "ask_user":
                    tool_runs.append((fc.name, exec_res))
                if fc.name == "get_campus_guide":
                    guide_calls.append((fc.args, exec_res))

                if exec_res.card is not None:
                    card_key = _card_identity_key(exec_res.card)
                    cards = [c for c in cards if _card_identity_key(c) != card_key]
                    cards.append(exec_res.card)
                if exec_res.clarification is not None:
                    clarification_dict = exec_res.clarification
                    if exec_res.payload.get("asked"):
                        asked_in_round = True

                steps.append(
                    AiThoughtStepPayload(
                        id=f"tool_{tool_seq}",
                        label=_TOOL_LABELS.get(fc.name, f"{fc.name} 확인"),
                        status=status_val,
                        detail=exec_res.detail,
                        elapsed_ms=elapsed_ms,
                        is_tool=True,
                        debug_input=(
                            f"{fc.name}({json.dumps(fc.args, ensure_ascii=False)})"
                            if include_debug
                            else None
                        ),
                        debug_output=(
                            json.dumps(exec_res.payload, ensure_ascii=False, indent=2)
                            if include_debug
                            else None
                        ),
                    )
                )
                fn_response: dict[str, Any] = {
                    "name": fc.name,
                    "response": {"result": exec_res.payload},
                }
                if fc.call_id:
                    fn_response["id"] = fc.call_id
                response_parts.append({"functionResponse": fn_response})

            contents.append({"role": "user", "parts": response_parts})

            if is_easy_round and easy.answer is not None:
                final_raw_text = easy.answer
                break
            if len(res.function_calls) == 1 and not cards and should_stop_for_clarification(
                message=req.message,
                tool_name=fc.name,
                args=fc.args,
                result=exec_res,
            ):
                break
            if asked_in_round and cards:
                # 이미 확보한 카드(예: 셔틀)를 답하고 되묻기 선택지를 띄운다. 추가 도구 호출(ask_user/get_train 재호출)을 막는다.
                template_answer = _clarification_card_answer(
                    tool_runs, cards, current_now, is_follow_up=bool(req.history)
                )
                if template_answer:
                    final_raw_text = template_answer
                    answered_by_template = True
                    break
                force_final_answer = True
                continue
            if round_idx == 0 and len(res.function_calls) == 1:
                light_prompt = build_light_prompt(
                    message=req.message,
                    tool_name=fc.name,
                    args=fc.args,
                    result=exec_res,
                    now=current_now,
                    history=req.history,
                    day_notes=_guide_day_notes(db, req, fc.name, current_now),
                )

        # 4) 역질문 전용 처리 또는 시각·정류장 교차 검증
        clarification_model: AiClarificationPayload | None = None
        if clarification_dict is not None:
            clarification_model = AiClarificationPayload.model_validate(clarification_dict)

        if clarification_model is not None and not cards:
            final_text = clarification_model.question
            corrected = False
            correction_reason = None
        else:
            final_text, corrected, correction_reason = _finalize_answer(
                req=req,
                raw_text=final_raw_text,
                cards=cards,
                tool_runs=tool_runs,
                needs_departure=easy is None or easy.asks_ride_time,
            )

        if clarification_model is None or cards:
            debug_in = (
                _build_debug_input(tool_declarations, turn_prompt, light_prompt, easy)
                if include_debug
                else None
            )
            debug_out = (
                (
                    f"[교정: {correction_reason}]\n원본: {final_raw_text}\n교정: {final_text}"
                    if corrected
                    else final_raw_text
                )
                if include_debug
                else None
            )
            steps.append(
                AiThoughtStepPayload(
                    id="compose_answer",
                    label=_compose_label(easy, answered_by_template=answered_by_template),
                    status="done",
                    detail=_compose_detail(
                        easy,
                        light_prompt=light_prompt,
                        model_used=model_used,
                        include_debug=include_debug,
                        answered_by_template=answered_by_template,
                    ),
                    elapsed_ms=compose_elapsed_ms,
                    is_tool=False,
                    debug_input=debug_in,
                    debug_output=debug_out,
                    usage=AiUsagePayload(**compose_usage) if compose_usage else None,
                )
            )

        # 5) 월간 사용량 DB 정산
        turn_cost_krw = _settle_usage(
            db,
            total_in=total_in,
            total_cached_in=total_cached_in,
            total_out=total_out,
            decision_tokens=decision_tokens,
            now=current_now,
        )
        usage_recorded = True
        _count_question(req, all_calls, current_now)
        for miss_args in _unanswered_guide_calls(guide_calls, final_text, only_guides=len(guide_calls) == len(tool_runs)):
            record_guide_miss(
                db, query=miss_args.get("query"), topic=miss_args.get("topic"), now=current_now
            )
    finally:
        if not usage_recorded and (total_in > 0 or total_cached_in > 0 or total_out > 0):
            try:
                _settle_usage(
                    db,
                    total_in=total_in,
                    total_cached_in=total_cached_in,
                    total_out=total_out,
                    decision_tokens=decision_tokens,
                    now=current_now,
                )
            except Exception:
                db.rollback()
                logger.exception("Failed to record partial AI usage in run_ai_chat_turn")

    # 6) 공용 캐시 저장 (실행한 도구와 결과가 캐시 주제와 맞고 실패·역질문이 없을 때만)
    has_failed_step = any(s.status == "failed" for s in steps)
    if (
        cache_key
        and cache_ttl > 0
        and final_text
        and is_cacheable_result(cache_key, tool_runs, cards)
        and clarification_model is None
        and not has_failed_step
    ):
        set_cached_ai_response(
            cache_key,
            {"text": final_text, "cards": cards, "model": model_used},
            ttl=cache_ttl,
        )

    return AiChatResponse(
        text=final_text,
        cards=cards,
        clarification=clarification_model,
        steps=steps,
        usage=AiUsagePayload(
            input_tokens=total_in,
            cached_input_tokens=total_cached_in,
            output_tokens=total_out,
            total_tokens=total_in + total_out,
            estimated_cost_krw=round(turn_cost_krw, 4),
            cache_hit=False,
            model=model_used,
        ),
    )


async def stream_ai_chat_turn(
    *,
    db: Session,
    req: AiChatRequest,
    gemini_client: GeminiRestClient | None = None,
    quota_provider: Callable[[], dict[str, int]] | None = None,
    now: datetime | None = None,
    allow_local_lookup: bool = False,
    allow_taxi_lookup: bool = False,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """서버 주도 호통 AI 1턴 SSE 스트리밍: 도구 진행 단계·카드·답변 텍스트를 실시간 전송한다.

    [allow_local_lookup]이 True면 현재 위치가 필요한 시내버스 질문은 답하지 않고
    `local_lookup` 이벤트로 조회 조건만 보내 앱이 기기 안에서 답하게 한다.
    [allow_taxi_lookup]이 True이고 택시팟을 운영 중이면 택시팟 질문도 같은 방식으로 앱에 넘긴다.
    """
    current_now = (now or datetime.now(KST)).astimezone(KST)
    include_debug = req.include_debug and _debug_telemetry_allowed()

    # 1) 전교생 공용 캐시 확인
    cache_key, cache_ttl = build_public_cache_key(
        db=db,
        message=req.message,
        history_len=len(req.history),
        campus=req.campus,
        now=current_now,
        recent_context=req.recent_context,
    )
    cached = get_cached_ai_response(cache_key)
    if cached is not None:
        record_ai_usage(
            db,
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            cache_hit=True,
            now=current_now,
        )
        _count_question(req, None, current_now)
        yield (
            "step",
            {
                "id": "cache_hit",
                "label": "공용 캐시에서 즉시 응답",
                "status": "done",
                "detail": _cache_hit_detail(include_debug=include_debug),
                "elapsed_ms": 0,
                "is_tool": False,
            },
        )
        for card in list(cached.get("cards") or []):
            yield ("card", card)
        cached_text = str(cached.get("text") or "")
        if cached_text:
            yield ("delta", {"text": cached_text})
        yield (
            "done",
            {
                "text": cached_text,
                "corrected": False,
                "usage": {
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost_krw": 0.0,
                    "cache_hit": True,
                    "model": str(cached.get("model") or get_gemini_model()),
                },
                "quota": quota_provider() if quota_provider else None,
                "fallback_hint": "none",
            },
        )
        return

    client = gemini_client or GeminiRestClient()
    turn_prompt = _build_user_turn_prompt(req, current_now)
    ask_allowed = _ask_user_allowed(req)
    allow_taxi_lookup = allow_taxi_lookup and is_taxi_enabled(db)
    tool_declarations = select_tool_declarations(
        req.message,
        has_history=bool(req.history),
        allow_ask=ask_allowed,
        allow_current_location=allow_local_lookup,
        allow_taxi_party=allow_taxi_lookup,
    )

    contents: list[dict[str, Any]] = []
    for h in req.history[-6:]:
        role = "model" if h.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": h.text}]})
    contents.append({"role": "user", "parts": [{"text": turn_prompt}]})

    cards: list[dict[str, Any]] = []
    clarification_dict: dict[str, Any] | None = None
    local_lookup: dict[str, Any] | None = None
    steps: list[AiThoughtStepPayload] = []

    total_cached_in = 0
    total_out = 0
    model_used = client.model
    final_raw_text = ""
    tool_seq = 0
    light_prompt: str | None = None
    tool_runs: list[tuple[str, ToolExecutionResult]] = []
    guide_calls: list[tuple[dict[str, Any], ToolExecutionResult]] = []
    all_calls: list[tuple[str, dict[str, Any]]] = []
    streamed_any_delta = False
    usage_recorded = False
    turn_cost_krw = 0.0
    round_in_flight = False
    round_rejected_before_output = False
    pending_in = 0
    pending_cached = 0
    pending_out = 0
    pending_est_in = 0
    pending_delta_chars = 0

    easy, decision_tokens, understanding, candidate_tools = await _read_easy_question(
        db=db,
        req=req,
        now=current_now,
        allow_ask=ask_allowed,
        allow_local_lookup=allow_local_lookup,
        allow_taxi_lookup=allow_taxi_lookup,
        include_debug=include_debug,
    )
    if candidate_tools is not None:
        tool_declarations = select_tool_declarations(
            req.message,
            has_history=bool(req.history),
            allow_ask=ask_allowed,
            allow_current_location=allow_local_lookup,
            allow_taxi_party=allow_taxi_lookup,
            allowed_tools=candidate_tools,
        )
    total_in = decision_tokens_as_input(decision_tokens)

    compose_elapsed_ms: int | None = None
    compose_usage: dict[str, Any] | None = None
    deep_step_id = "analyze_deep" if understanding is not None else "analyze_intent"
    deep_in = 0
    deep_cached = 0
    deep_out = 0
    deep_elapsed_ms = 0
    force_final_answer = False
    answered_by_template = False

    # 2) Gemini 스트리밍 <-> 내부 도구 루프
    try:
        if understanding is not None:
            yield ("step", understanding)
        for round_idx in range(MAX_TOOL_ROUNDS + 1):
            is_final_round = force_final_answer or round_idx >= MAX_TOOL_ROUNDS
            is_easy_round = easy is not None and round_idx == 0
            if is_easy_round:
                res = easy.turn
            else:
                res = None
                call_args = _model_call_args(
                    contents=contents,
                    tool_declarations=tool_declarations,
                    is_final_round=is_final_round,
                    light_prompt=light_prompt,
                )
                # 스트림이 중간에 끊겨 usageMetadata를 못 받아도 최소 입력 토큰을 추정 정산한다.
                approx_chars = len(json.dumps(call_args.get("contents") or [], ensure_ascii=False))
                approx_chars += len(str(call_args.get("system_instruction") or ""))
                approx_chars += len(json.dumps(call_args.get("tool_declarations") or [], ensure_ascii=False))
                round_in_flight = True
                round_rejected_before_output = False
                pending_in = 0
                pending_cached = 0
                pending_out = 0
                pending_est_in = max(1, approx_chars // 2)
                pending_delta_chars = 0
                if round_idx == 0:
                    yield (
                        "step",
                        {
                            "id": deep_step_id,
                            "label": "정밀 의도 파악 중",
                            "status": "running",
                            "detail": _model_label(client.model, include_debug=include_debug),
                            "is_tool": False,
                        },
                    )
                elif light_prompt is not None or is_final_round:
                    yield (
                        "step",
                        {
                            "id": "compose_answer",
                            "label": "답변 작성 중",
                            "status": "running",
                            "detail": _compose_detail(
                                None,
                                light_prompt=light_prompt,
                                model_used=client.model,
                                include_debug=include_debug,
                            ),
                            "is_tool": False,
                        },
                    )
                # 외부 LLM 응답 대기 동안 DB 커넥션을 점유하지 않도록 먼저 반납한다.
                db.rollback()
                round_started = time.monotonic()
                try:
                    async for ev_type, ev_val in client.generate_stream(**call_args):
                        if ev_type == "delta":
                            streamed_any_delta = True
                            pending_delta_chars += len(str(ev_val or ""))
                            yield ("delta", {"text": ev_val})
                        elif ev_type == "usage":
                            u_in, u_cached, u_out = ev_val
                            pending_in = max(pending_in, int(u_in or 0))
                            pending_cached = max(pending_cached, int(u_cached or 0))
                            pending_out = max(pending_out, int(u_out or 0))
                        elif ev_type == "result":
                            res = ev_val
                except GeminiClientError as exc:
                    # 429/502 등으로 응답·토큰을 하나도 받기 전에 거절된 경우는 과금되지 않았으므로 추정하지 않는다.
                    if (
                        exc.status_code in (429, 502)
                        and pending_delta_chars == 0
                        and pending_in == 0
                        and pending_cached == 0
                        and pending_out == 0
                    ):
                        round_rejected_before_output = True
                    raise

                round_elapsed_ms = int((time.monotonic() - round_started) * 1000)
                round_in_flight = False
                if res is not None:
                    if res.function_calls:
                        deep_in += res.input_tokens
                        deep_cached += res.cached_input_tokens
                        deep_out += res.output_tokens
                        deep_elapsed_ms += round_elapsed_ms
                        deep_step_payload: dict[str, Any] = {
                            "id": deep_step_id,
                            "label": "정밀 의도 파악 완료",
                            "status": "done",
                            "detail": _model_label(res.model, include_debug=include_debug),
                            "elapsed_ms": deep_elapsed_ms,
                            "is_tool": False,
                        }
                        if include_debug:
                            deep_step_payload["usage"] = _step_usage_dict(
                                model=res.model,
                                input_tokens=deep_in,
                                cached_input_tokens=deep_cached,
                                output_tokens=deep_out,
                            )
                        yield ("step", deep_step_payload)
                    else:
                        if round_idx == 0:
                            yield (
                                "step",
                                {
                                    "id": deep_step_id,
                                    "label": "정밀 의도 파악 완료",
                                    "status": "done",
                                    "detail": _model_label(res.model, include_debug=include_debug),
                                    "elapsed_ms": round_elapsed_ms,
                                    "is_tool": False,
                                },
                            )
                        compose_elapsed_ms = round_elapsed_ms
                        if include_debug:
                            compose_usage = _step_usage_dict(
                                model=res.model,
                                input_tokens=res.input_tokens,
                                cached_input_tokens=res.cached_input_tokens,
                                output_tokens=res.output_tokens,
                            )
            if res is None:
                break

            total_in += res.input_tokens
            total_cached_in += res.cached_input_tokens
            total_out += res.output_tokens
            model_used = res.model

            if not res.function_calls:
                final_raw_text = res.text
                break
            all_calls.extend((fc.name, fc.args) for fc in res.function_calls)

            if allow_local_lookup and round_idx == 0:
                local_lookup = build_city_bus_local_lookup(
                    message=req.message,
                    function_calls=res.function_calls,
                    now=current_now,
                )
                if local_lookup is not None:
                    yield ("local_lookup", local_lookup)
                    break

            if allow_taxi_lookup:
                taxi_lookup = build_taxi_lookup(
                    message=req.message,
                    function_calls=res.function_calls,
                    now=current_now,
                )
                if taxi_lookup is not None:
                    yield ("local_lookup", taxi_lookup)
                    # 택시팟만 물었으면 앱이 답한다. 다른 정보도 물었으면 그 답은 이어서 만든다.
                    if round_idx == 0 and len(res.function_calls) == 1:
                        local_lookup = taxi_lookup
                        break

            contents.append({"role": "model", "parts": res.raw_model_parts})

            response_parts: list[dict[str, Any]] = []
            asked_in_round = False
            for fc in res.function_calls:
                tool_seq += 1
                step_id = f"tool_{tool_seq}"
                running_label = _TOOL_RUNNING_LABELS.get(fc.name, f"{fc.name} 확인 중")
                yield (
                    "step",
                    {
                        "id": step_id,
                        "label": running_label,
                        "status": "running",
                        "is_tool": True,
                        "debug_input": (
                            f"{fc.name}({json.dumps(fc.args, ensure_ascii=False)})"
                            if include_debug
                            else None
                        ),
                    },
                )

                t0 = time.monotonic()
                try:
                    exec_res = easy.result if is_easy_round else await _execute_tool(
                        db=db,
                        tool_name=fc.name,
                        args=fc.args,
                        default_campus=req.campus,
                        user_message=req.message,
                        now=current_now,
                        allow_ask=ask_allowed and round_idx == 0 and len(res.function_calls) == 1,
                        history=" ".join(h.text for h in req.history if h.role == "user"),
                        earlier=[result for _, result in tool_runs],
                    )
                    status_val = "failed" if exec_res.payload.get("error") else "done"
                except Exception:
                    db.rollback()
                    logger.exception("Server AI tool %s failed", fc.name)
                    exec_res = ToolExecutionResult(
                        payload={"error": "도구 조회 중 일시적인 오류가 발생했습니다."},
                        detail="일시적인 조회 오류가 발생했어요",
                    )
                    status_val = "failed"
                elapsed_ms = easy.elapsed_ms if is_easy_round else int((time.monotonic() - t0) * 1000)
                if fc.name != "ask_user":
                    tool_runs.append((fc.name, exec_res))
                if fc.name == "get_campus_guide":
                    guide_calls.append((fc.args, exec_res))

                if exec_res.card is not None:
                    card_key = _card_identity_key(exec_res.card)
                    cards = [c for c in cards if _card_identity_key(c) != card_key]
                    cards.append(exec_res.card)
                    yield ("card", exec_res.card)
                if exec_res.clarification is not None:
                    clarification_dict = exec_res.clarification
                    if exec_res.payload.get("asked"):
                        asked_in_round = True
                    yield ("clarification", exec_res.clarification)

                done_step = AiThoughtStepPayload(
                    id=step_id,
                    label=_TOOL_LABELS.get(fc.name, f"{fc.name} 확인"),
                    status=status_val,
                    detail=exec_res.detail,
                    elapsed_ms=elapsed_ms,
                    is_tool=True,
                    debug_input=(
                        f"{fc.name}({json.dumps(fc.args, ensure_ascii=False)})"
                        if include_debug
                        else None
                    ),
                    debug_output=(
                        json.dumps(exec_res.payload, ensure_ascii=False, indent=2)
                        if include_debug
                        else None
                    ),
                )
                steps.append(done_step)
                yield ("step", done_step.model_dump())

                fn_response: dict[str, Any] = {
                    "name": fc.name,
                    "response": {"result": exec_res.payload},
                }
                if fc.call_id:
                    fn_response["id"] = fc.call_id
                response_parts.append({"functionResponse": fn_response})

            contents.append({"role": "user", "parts": response_parts})

            if is_easy_round and easy.answer is not None:
                final_raw_text = easy.answer
                break
            if len(res.function_calls) == 1 and not cards and should_stop_for_clarification(
                message=req.message,
                tool_name=fc.name,
                args=fc.args,
                result=exec_res,
            ):
                break
            if asked_in_round and cards:
                # 이미 확보한 카드(예: 셔틀)를 답하고 되묻기 선택지를 띄운다. 추가 도구 호출(ask_user/get_train 재호출)을 막는다.
                template_answer = _clarification_card_answer(
                    tool_runs, cards, current_now, is_follow_up=bool(req.history)
                )
                if template_answer:
                    final_raw_text = template_answer
                    answered_by_template = True
                    break
                force_final_answer = True
                continue
            if round_idx == 0 and len(res.function_calls) == 1:
                light_prompt = build_light_prompt(
                    message=req.message,
                    tool_name=fc.name,
                    args=fc.args,
                    result=exec_res,
                    now=current_now,
                    history=req.history,
                    day_notes=_guide_day_notes(db, req, fc.name, current_now),
                )

        # 3) 역질문 처리 또는 시각 교차 검증
        clarification_model: AiClarificationPayload | None = None
        if clarification_dict is not None:
            clarification_model = AiClarificationPayload.model_validate(clarification_dict)

        if local_lookup is not None:
            # 답변은 앱이 만든다. 모델이 도구 호출 전에 흘린 문장이 있어도 버린다.
            final_text, corrected, correction_reason = "", False, None
        elif clarification_model is not None and not cards:
            final_text = clarification_model.question
            corrected = True
            correction_reason = None
            if not streamed_any_delta:
                yield ("delta", {"text": final_text})
        else:
            final_text, corrected, correction_reason = _finalize_answer(
                req=req,
                raw_text=final_raw_text,
                cards=cards,
                tool_runs=tool_runs,
                needs_departure=easy is None or easy.asks_ride_time,
            )
            if not streamed_any_delta and final_text:
                yield ("delta", {"text": final_text})

        if local_lookup is None and (clarification_model is None or cards):
            compose_step: dict[str, Any] = {
                "id": "compose_answer",
                "label": _compose_label(easy, answered_by_template=answered_by_template),
                "status": "done",
                "detail": _compose_detail(
                    easy,
                    light_prompt=light_prompt,
                    model_used=model_used,
                    include_debug=include_debug,
                    answered_by_template=answered_by_template,
                ),
                "elapsed_ms": compose_elapsed_ms,
                "is_tool": False,
            }
            if include_debug:
                compose_step["debug_input"] = _build_debug_input(tool_declarations, turn_prompt, light_prompt, easy)
                compose_step["debug_output"] = (
                    f"[교정: {correction_reason}]\n원본: {final_raw_text}\n교정: {final_text}"
                    if corrected
                    else final_raw_text
                )
                if compose_usage is not None:
                    compose_step["usage"] = compose_usage
            yield ("step", compose_step)

        # 4) 월간 사용량 DB 정산
        turn_cost_krw = _settle_usage(
            db,
            total_in=total_in,
            total_cached_in=total_cached_in,
            total_out=total_out,
            decision_tokens=decision_tokens,
            now=current_now,
        )
        usage_recorded = True
        _count_question(req, all_calls, current_now)
        for miss_args in _unanswered_guide_calls(guide_calls, final_text, only_guides=len(guide_calls) == len(tool_runs)):
            record_guide_miss(
                db, query=miss_args.get("query"), topic=miss_args.get("topic"), now=current_now
            )
    finally:
        if not usage_recorded:
            if round_in_flight and not round_rejected_before_output:
                total_in += pending_in if pending_in > 0 else pending_est_in
                total_cached_in += pending_cached
                total_out += pending_out if pending_out > 0 else (pending_delta_chars // 2)
            if total_in > 0 or total_cached_in > 0 or total_out > 0:
                try:
                    _settle_usage(
                        db,
                        total_in=total_in,
                        total_cached_in=total_cached_in,
                        total_out=total_out,
                        decision_tokens=decision_tokens,
                        now=current_now,
                    )
                except Exception:
                    db.rollback()
                    logger.exception("Failed to record partial AI usage in stream_ai_chat_turn")

    # 5) 공용 캐시 저장 (실행한 도구와 결과가 캐시 주제와 맞고 실패·역질문이 없을 때만)
    has_failed_step = any(s.status == "failed" for s in steps)
    if (
        cache_key
        and cache_ttl > 0
        and final_text
        and is_cacheable_result(cache_key, tool_runs, cards)
        and clarification_model is None
        and not has_failed_step
    ):
        set_cached_ai_response(
            cache_key,
            {"text": final_text, "cards": cards, "model": model_used},
            ttl=cache_ttl,
        )

    yield (
        "done",
        {
            "text": final_text,
            "corrected": bool(corrected),
            "usage": {
                "input_tokens": total_in,
                "cached_input_tokens": total_cached_in,
                "output_tokens": total_out,
                "total_tokens": total_in + total_out,
                "estimated_cost_krw": round(turn_cost_krw, 4),
                "cache_hit": False,
                "model": model_used,
            },
            "quota": quota_provider() if quota_provider else None,
            "fallback_hint": "none",
        },
    )
