from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from database import get_db
from models.ai_error_report import AiErrorReport
from schemas.ai import (
    AiChatRequest,
    AiChatResponse,
    AiErrorReportRequest,
    AiErrorReportResponse,
    AiQuotaPayload,
)
from services.ai_chat import run_ai_chat_turn, stream_ai_chat_turn
from services.ai_gemini import GeminiClientError
from services.ai_guard import (
    AiGuardError,
    check_ai_access,
    check_ai_report_access,
    get_device_daily_quota,
)


router = APIRouter(prefix="/api/ai", tags=["AI"])


def _extract_client_ip(request: Request) -> str:
    # nginx가 X-Real-IP를 실제 접속 주소로 덮어쓰므로 X-Forwarded-For 첫 값을 신뢰하지 않는다.
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


@router.get("/quota", response_model=AiQuotaPayload)
def get_ai_quota(
    request: Request,
    response: Response,
    x_install_id: str | None = Header(default=None, alias="X-Install-Id"),
    db: Session = Depends(get_db),
):
    """현재 기기의 오늘 남은 호통 AI 호출 한도를 반환한다 (LLM 호출 없음)."""
    response.headers["Cache-Control"] = "no-store"
    install_id = x_install_id.strip() if x_install_id and x_install_id.strip() else None
    client_ip = _extract_client_ip(request)
    daily_limit, daily_used, daily_remaining = get_device_daily_quota(
        db,
        install_id=install_id,
        client_ip=client_ip,
    )
    return AiQuotaPayload(
        daily_limit=daily_limit,
        daily_used=daily_used,
        daily_remaining=daily_remaining,
    )


@router.post("/chat", response_model=AiChatResponse)
async def post_ai_chat(
    payload: AiChatRequest,
    request: Request,
    response: Response,
    x_install_id: str | None = Header(default=None, alias="X-Install-Id"),
    x_firebase_appcheck: str | None = Header(default=None, alias="X-Firebase-AppCheck"),
    db: Session = Depends(get_db),
):
    """호통 AI 서버 채팅 엔드포인트 (Gemini 3.1 Flash-Lite + 서버 내 도구 실행).

    위치정보법 준수를 위해 요청 바디는 위치 좌표를 받지 않으며,
    운영 스위치 · Firebase App Check · 레이트 리밋 · 월간 예산 하드캡을 통과한 요청만 처리한다.
    """
    response.headers["Cache-Control"] = "no-store"
    install_id = payload.install_id or (x_install_id.strip() if x_install_id else None)
    client_ip = _extract_client_ip(request)

    try:
        await check_ai_access(
            db=db,
            install_id=install_id,
            client_ip=client_ip,
            app_check_token=x_firebase_appcheck,
        )
    except AiGuardError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": exc.message,
                "fallback_hint": exc.fallback_hint,
            },
        ) from exc

    try:
        chat_res = await run_ai_chat_turn(db=db, req=payload)
    except GeminiClientError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": "ai_upstream_error",
                "message": "AI 응답을 가져오는 중 일시적인 문제가 발생했어요. 잠시 후 다시 시도해 주세요.",
                "fallback_hint": "on_device",
            },
        ) from exc

    daily_limit, daily_used, daily_remaining = get_device_daily_quota(
        db,
        install_id=install_id,
        client_ip=client_ip,
    )
    chat_res.quota = AiQuotaPayload(
        daily_limit=daily_limit,
        daily_used=daily_used,
        daily_remaining=daily_remaining,
    )
    return chat_res


@router.post("/chat/stream")
async def post_ai_chat_stream(
    payload: AiChatRequest,
    request: Request,
    x_install_id: str | None = Header(default=None, alias="X-Install-Id"),
    x_firebase_appcheck: str | None = Header(default=None, alias="X-Firebase-AppCheck"),
    x_ai_local_lookup: str | None = Header(default=None, alias="X-AI-Local-Lookup"),
    db: Session = Depends(get_db),
):
    """호통 AI 서버 SSE 스트리밍 채팅 엔드포인트 (`text/event-stream`).

    도구 실행 단계(`step`), 정보 카드(`card`), 답변 텍스트(`delta`), 최종 정산(`done`)을 실시간 전송한다.
    인증·한도·예산 가드레일 위반 시에는 스트림을 열기 전에 기존과 동일한 HTTP 오류(401/429/503)를 반환한다.
    `X-AI-Local-Lookup`은 앱이 처리할 수 있는 `local_lookup` 이벤트의 버전 표시이며 위치 정보가 아니다.
    1은 현재 위치 시내버스, 2는 택시팟 찾기까지 지원한다.
    """
    install_id = payload.install_id or (x_install_id.strip() if x_install_id else None)
    lookup_version = (x_ai_local_lookup or "").strip()
    client_ip = _extract_client_ip(request)

    try:
        await check_ai_access(
            db=db,
            install_id=install_id,
            client_ip=client_ip,
            app_check_token=x_firebase_appcheck,
        )
    except AiGuardError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": exc.message,
                "fallback_hint": exc.fallback_hint,
            },
        ) from exc

    def _current_quota() -> dict[str, int]:
        daily_limit, daily_used, daily_remaining = get_device_daily_quota(
            db,
            install_id=install_id,
            client_ip=client_ip,
        )
        return {
            "daily_limit": daily_limit,
            "daily_used": daily_used,
            "daily_remaining": daily_remaining,
        }

    async def _event_generator():
        try:
            async for event_name, event_data in stream_ai_chat_turn(
                db=db,
                req=payload,
                quota_provider=_current_quota,
                allow_local_lookup=lookup_version in ("1", "2"),
                allow_taxi_lookup=lookup_version == "2",
            ):
                serialized = json.dumps(event_data, ensure_ascii=False)
                yield f"event: {event_name}\ndata: {serialized}\n\n"
        except GeminiClientError as exc:
            err_payload = {
                "status_code": exc.status_code,
                "code": "ai_upstream_error",
                "message": "AI 응답을 가져오는 중 일시적인 문제가 발생했어요. 잠시 후 다시 시도해 주세요.",
                "fallback_hint": "on_device",
            }
            yield f"event: error\ndata: {json.dumps(err_payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/report",
    response_model=AiErrorReportResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_ai_error_report(
    payload: AiErrorReportRequest,
    request: Request,
    response: Response,
    x_install_id: str | None = Header(default=None, alias="X-Install-Id"),
    x_firebase_appcheck: str | None = Header(default=None, alias="X-Firebase-AppCheck"),
    db: Session = Depends(get_db),
):
    """사용자 동의 하에 호통 AI 대화 오류 제보를 DB에 저장한다.

    Firebase App Check와 제보 전용 레이트 리밋을 통과한 앱 요청만 수용하며,
    기기 식별자·IP·계정 정보는 DB에 남기지 않는다.
    """
    response.headers["Cache-Control"] = "no-store"
    install_id = payload.install_id or (x_install_id.strip() if x_install_id else None)
    client_ip = _extract_client_ip(request)

    try:
        await check_ai_report_access(
            db=db,
            install_id=install_id,
            client_ip=client_ip,
            app_check_token=x_firebase_appcheck,
        )
    except AiGuardError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": exc.message,
                "fallback_hint": exc.fallback_hint,
            },
        ) from exc

    row = AiErrorReport(
        reason=payload.reason,
        comment=payload.comment,
        user_message=payload.user_message,
        ai_answer=payload.ai_answer,
        history=[h.model_dump() for h in payload.history],
        steps=[s.model_dump() for s in payload.steps],
        cards=[c.model_dump() for c in payload.cards],
        campus=payload.campus,
        app_version=payload.app_version,
        platform=payload.platform,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return AiErrorReportResponse(
        id=row.id,
        status=row.status,
        created_at=row.created_at,
    )
