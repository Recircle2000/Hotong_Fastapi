from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from database import get_db
from models import User
from schemas.auth import UserCreate
from services.admin_auth import (
    LOGIN_RATE_LIMITED_MESSAGE,
    AdminAuthError,
    clear_login_failures,
    ensure_login_allowed,
    record_login_failure,
)
from utils.security import create_access_token, hash_password, verify_password

router = APIRouter()


# 회원가입 API
@router.post("/register")
def register(user: UserCreate, db: Session = Depends(get_db)):
    """
    새로운 사용자를 등록합니다.
    이미 등록된 이메일인 경우 400 오류를 반환합니다.
    """
    existing_user = db.query(User).filter(User.email == user.email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")

    hashed_password = hash_password(user.password)
    new_user = User(email=user.email, hashed_password=hashed_password)
    db.add(new_user)
    db.commit()
    db.refresh(new_user)  # Refresh to get the new user's ID and other fields

    return {"message": "User registered successfully"}


# 로그인 API (OAuth2 호환)
@router.post("/login")
async def login(
    request: Request,
    db: Session = Depends(get_db)
):
    """
    사용자 인증을 수행하고 JWT 토큰을 발급합니다.
    폼 데이터(OAuth2 password 폼 포함)나 JSON 데이터로 요청할 수 있습니다.
    """
    # 요청 타입 확인
    content_type = request.headers.get("Content-Type", "")

    # 폼 데이터 요청인 경우
    if "application/x-www-form-urlencoded" in content_type:
        form_data = await request.form()
        username = form_data.get("username") or form_data.get("email")
        password = form_data.get("password")
    # JSON 요청인 경우
    elif "application/json" in content_type:
        json_data = await request.json()
        username = json_data.get("username") or json_data.get("email")
        password = json_data.get("password")
    else:
        # 다른 요청 타입은 지원하지 않음
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="지원하지 않는 요청 형식입니다"
        )

    # 유효성 검사
    if not username or not password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="이메일(아이디)와 비밀번호를 입력해주세요",
        )

    try:
        ensure_login_allowed(request)
    except AdminAuthError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=LOGIN_RATE_LIMITED_MESSAGE,
        )

    # 사용자 인증
    user_record = db.query(User).filter(User.email == username).first()
    if not user_record or not verify_password(password, user_record.hashed_password):
        record_login_failure(request)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="아이디 또는 비밀번호가 틀렸습니다",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 관리자 권한 체크
    if not getattr(user_record, "is_admin", False):
        record_login_failure(request)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="관리자 권한이 필요합니다",
        )

    clear_login_failures(request)

    # JWT 토큰 생성
    access_token = create_access_token(data={"sub": user_record.email}, expires_delta=timedelta(hours=2))

    # 세션 로그인 처리 (admin-v2 API는 세션 쿠키도 받는다)
    request.session["user_id"] = user_record.id

    # 토큰 반환
    return {"access_token": access_token, "token_type": "bearer"}


# 세션 상태 확인 API
@router.get("/auth/session-status")
async def check_session_status(request: Request, db: Session = Depends(get_db)):
    """
    현재 세션의 인증 상태를 확인합니다.
    인증되지 않은 경우 401 오류를 반환합니다.
    """
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증이 필요합니다",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user or not getattr(user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증이 필요합니다",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {"status": "authenticated", "user_id": user_id}


# 토큰 갱신 API
@router.post("/auth/token/refresh")
async def refresh_token(request: Request, db: Session = Depends(get_db)):
    """
    세션 기반으로 새 JWT 토큰을 발급합니다.
    인증되지 않은 경우 401 오류를 반환합니다.
    """
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증이 필요합니다",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user or not getattr(user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증이 필요합니다",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 새 액세스 토큰 생성
    access_token = create_access_token(
        data={"sub": user.email},
        expires_delta=timedelta(hours=2)
    )

    return {"access_token": access_token, "token_type": "bearer"}
