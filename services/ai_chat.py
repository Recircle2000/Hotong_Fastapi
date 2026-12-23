from __future__ import annotations

import json
import logging
import os
import time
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
    set_cached_ai_response,
)
from services.ai_gemini import (
    GEMINI_SYSTEM_INSTRUCTION,
    GeminiRestClient,
    get_gemini_model,
    select_tool_declarations,
)
from services.ai_guard import record_ai_usage
from services.ai_time_parser import build_turn_date_time_hint, format_hm, weekday_korean
from services.ai_tools import (
    ToolExecutionResult,
    run_get_city_bus,
    run_get_notices,
    run_get_shuttle,
    run_get_subway,
    run_get_weather,
    verify_answer_against_cards,
)
from services.weather_kma import KST


logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 3

_TOOL_LABELS: dict[str, str] = {
    "get_shuttle": "셔틀 시간표 확인",
    "get_city_bus": "시내버스 정보 확인",
    "get_subway": "1호선 지하철 시간표 확인",
    "get_weather": "캠퍼스 날씨 확인",
    "get_notices": "공지사항 확인",
}


def _debug_telemetry_allowed() -> bool:
    return (os.getenv("AI_DEBUG_TELEMETRY") or "").strip().lower() in ("1", "true", "yes", "on")


def _build_user_turn_prompt(req: AiChatRequest, now: datetime) -> str:
    dt = now.astimezone(KST)
    header = (
        f"[Now: {dt.strftime('%Y-%m-%d')}({weekday_korean(dt.weekday())}) "
        f"{format_hm(dt)} | Campus: {req.campus}]"
    )
    hint = build_turn_date_time_hint(req.message, dt)
    if hint:
        return f"{header}\n{req.message}\n({hint})"
    return f"{header}\n{req.message}"


async def _execute_tool(
    *,
    db: Session,
    tool_name: str,
    args: dict[str, Any],
    default_campus: str,
    user_message: str,
    now: datetime,
) -> ToolExecutionResult:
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
            now=now,
        )
    if tool_name == "get_weather":
        return run_get_weather(
            db=db,
            args=args,
            default_campus=default_campus,
            now=now,
        )
    if tool_name == "get_notices":
        return run_get_notices(
            db=db,
            args=args,
            now=now,
        )
    return ToolExecutionResult(
        payload={"error": f"Unknown tool: {tool_name}"},
        detail="알 수 없는 도구",
    )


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
        return AiChatResponse(
            text=str(cached.get("text") or ""),
            cards=list(cached.get("cards") or []),
            clarification=None,
            steps=[
                AiThoughtStepPayload(
                    id="cache_hit",
                    label="공용 캐시에서 즉시 응답",
                    status="done",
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
    tool_declarations = select_tool_declarations(
        req.message,
        has_history=bool(req.history),
    )

    # 2) 대화 히스토리(텍스트만) + 현재 턴 조립
    contents: list[dict[str, Any]] = []
    for h in req.history[-8:]:
        role = "model" if h.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": h.text}]})
    contents.append({"role": "user", "parts": [{"text": turn_prompt}]})

    cards: list[dict[str, Any]] = []
    clarification_dict: dict[str, Any] | None = None
    steps: list[AiThoughtStepPayload] = []

    total_in = 0
    total_cached_in = 0
    total_out = 0
    model_used = client.model
    final_raw_text = ""
    tool_seq = 0

    # 3) Gemini <-> 내부 도구 루프 (최대 MAX_TOOL_ROUNDS)
    for round_idx in range(MAX_TOOL_ROUNDS + 1):
        round_tools = tool_declarations if round_idx < MAX_TOOL_ROUNDS else []
        res = await client.generate(
            contents=contents,
            tool_declarations=round_tools,
        )
        total_in += res.input_tokens
        total_cached_in += res.cached_input_tokens
        total_out += res.output_tokens
        model_used = res.model

        if not res.function_calls:
            final_raw_text = res.text
            break

        # 모델의 functionCall 파트를 그대로 히스토리에 추가
        contents.append({"role": "model", "parts": res.raw_model_parts})

        response_parts: list[dict[str, Any]] = []
        for fc in res.function_calls:
            tool_seq += 1
            t0 = time.monotonic()
            try:
                exec_res = await _execute_tool(
                    db=db,
                    tool_name=fc.name,
                    args=fc.args,
                    default_campus=req.campus,
                    user_message=req.message,
                    now=current_now,
                )
                status_val = "failed" if exec_res.payload.get("error") else "done"
            except Exception as exc:
                logger.exception("Server AI tool %s failed", fc.name)
                exec_res = ToolExecutionResult(
                    payload={"error": f"도구 조회 중 오류가 발생했습니다: {exc}"},
                    detail=str(exc),
                )
                status_val = "failed"
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            if exec_res.card is not None:
                cards = [c for c in cards if c.get("type") != exec_res.card.get("type")]
                cards.append(exec_res.card)
            if exec_res.clarification is not None:
                clarification_dict = exec_res.clarification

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
            response_parts.append(
                {
                    "functionResponse": {
                        "name": fc.name,
                        "response": {"result": exec_res.payload},
                    }
                }
            )

        contents.append({"role": "user", "parts": response_parts})

    # 4) 역질문 전용 처리 또는 시각·정류장 교차 검증
    clarification_model: AiClarificationPayload | None = None
    if clarification_dict is not None:
        clarification_model = AiClarificationPayload.model_validate(clarification_dict)

    if clarification_model is not None and not cards:
        final_text = clarification_model.question
        corrected = False
        correction_reason = None
    else:
        raw_answer = final_raw_text or "정보를 확인했어요. 아래 카드를 참고해 주세요."
        final_text, corrected, correction_reason = verify_answer_against_cards(
            raw_answer,
            cards,
        )

    if include_debug:
        debug_in = (
            f"=== SYSTEM INSTRUCTION ===\n{GEMINI_SYSTEM_INSTRUCTION}\n\n"
            f"=== REGISTERED TOOLS ({len(tool_declarations)}) ===\n"
            + ", ".join(t["name"] for t in tool_declarations)
            + f"\n\n=== USER TURN PROMPT ===\n{turn_prompt}"
        )
        debug_out = (
            f"[교정: {correction_reason}]\n원본: {final_raw_text}\n교정: {final_text}"
            if corrected
            else final_raw_text
        )
        steps.append(
            AiThoughtStepPayload(
                id="compose_answer",
                label="답변 정리 완료",
                status="done",
                is_tool=False,
                debug_input=debug_in,
                debug_output=debug_out,
            )
        )

    # 5) 월간 사용량 DB 정산
    turn_cost_krw = record_ai_usage(
        db,
        input_tokens=total_in,
        cached_input_tokens=total_cached_in,
        output_tokens=total_out,
        cache_hit=False,
        now=current_now,
    )

    # 6) 공용 캐시 저장 (정상 텍스트+카드가 있고 역질문이 아닐 때만)
    if cache_key and cache_ttl > 0 and final_text and clarification_model is None:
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
