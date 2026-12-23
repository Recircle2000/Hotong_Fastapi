from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.orm import Session

from database import get_db
from schemas.ai import AiChatRequest, AiChatResponse
from services.ai_chat import run_ai_chat_turn
from services.ai_gemini import GeminiClientError
from services.ai_guard import AiGuardError, check_ai_access


router = APIRouter(prefix="/api/ai", tags=["AI"])


def _extract_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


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
        return await run_ai_chat_turn(db=db, req=payload)
    except GeminiClientError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": "ai_upstream_error",
                "message": "AI 응답을 가져오는 중 일시적인 문제가 발생했어요. 잠시 후 다시 시도해 주세요.",
                "fallback_hint": "on_device",
            },
        ) from exc
