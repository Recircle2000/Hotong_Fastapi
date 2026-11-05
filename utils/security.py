import bcrypt
from datetime import datetime, timedelta
import jwt
import os
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from database import get_db
from models import User

SECRET_KEY = os.getenv("SECRET_KEY")
ALGORITHM = "HS256"
BCRYPT_MAX_PASSWORD_BYTES = 72
BCRYPT_ROUNDS = 12

# OAuth2 스키마 정의
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")


def _password_bytes(password: str) -> bytes:
    # bcrypt는 앞 72바이트만 쓴다. passlib은 넘는 부분을 조용히 잘랐고, bcrypt 5는
    # 72바이트를 넘으면 ValueError를 내므로 똑같이 잘라서 기존 해시와 호환을 유지한다.
    return password.encode("utf-8")[:BCRYPT_MAX_PASSWORD_BYTES]


# 비밀번호 해싱 (passlib이 만들던 것과 같은 $2b$12$ 형식)
def hash_password(password: str):
    return bcrypt.hashpw(_password_bytes(password), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")


# 비밀번호 검증
def verify_password(plain_password, hashed_password):
    if not plain_password or not hashed_password:
        return False
    try:
        return bcrypt.checkpw(_password_bytes(plain_password), hashed_password.encode("ascii"))
    except ValueError:
        # bcrypt 형식이 아닌 해시
        return False

# JWT 토큰 생성
def create_access_token(data: dict, expires_delta: timedelta = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

# 토큰 검증 및 현재 사용자 가져오기
async def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="인증에 실패했습니다",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        if email is None:
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception
        
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        raise credentials_exception
    return user

# 관리자 권한 확인
async def get_current_admin(current_user = Depends(get_current_user)):
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, 
            detail="관리자 권한이 필요합니다"
        )
    return current_user
