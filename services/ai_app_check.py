from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from utils.redis_client import get_cache, set_cache


logger = logging.getLogger(__name__)

FIREBASE_APP_CHECK_JWKS_URL = "https://firebaseappcheck.googleapis.com/v1/jwks"
JWKS_CACHE_KEY = "ai:firebase_app_check:jwks"
JWKS_CACHE_TTL_SECONDS = 6 * 60 * 60  # 6시간

_jwks_lock = threading.Lock()
_jwks_memory_cache: tuple[dict[str, Any], float] | None = None
_last_force_refresh_at: float = 0.0
_FORCE_REFRESH_MIN_INTERVAL_SECONDS = 30.0


@dataclass(frozen=True)
class AppCheckVerificationResult:
    ok: bool
    mode: str
    reason: str | None = None
    app_id: str | None = None


def clear_app_check_jwks_cache() -> None:
    global _jwks_memory_cache, _last_force_refresh_at
    with _jwks_lock:
        _jwks_memory_cache = None
        _last_force_refresh_at = 0.0


def _get_firebase_project_number() -> str:
    return (os.getenv("FIREBASE_PROJECT_NUMBER") or "").strip()


async def _fetch_jwks(force_refresh: bool = False) -> dict[str, Any]:
    global _jwks_memory_cache, _last_force_refresh_at
    now = time.monotonic()

    if force_refresh:
        with _jwks_lock:
            if (
                _jwks_memory_cache is not None
                and now - _last_force_refresh_at < _FORCE_REFRESH_MIN_INTERVAL_SECONDS
            ):
                return _jwks_memory_cache[0]
            _last_force_refresh_at = now
    else:
        with _jwks_lock:
            if _jwks_memory_cache is not None and _jwks_memory_cache[1] > now:
                return _jwks_memory_cache[0]
        cached = get_cache(JWKS_CACHE_KEY)
        if isinstance(cached, dict) and cached.get("keys"):
            with _jwks_lock:
                _jwks_memory_cache = (cached, now + JWKS_CACHE_TTL_SECONDS)
            return cached

    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
        resp = await client.get(FIREBASE_APP_CHECK_JWKS_URL)
        resp.raise_for_status()
        jwks = resp.json()

    if not isinstance(jwks, dict) or not jwks.get("keys"):
        raise ValueError("Invalid Firebase App Check JWKS payload")

    with _jwks_lock:
        _jwks_memory_cache = (jwks, now + JWKS_CACHE_TTL_SECONDS)
    set_cache(JWKS_CACHE_KEY, jwks, expire=JWKS_CACHE_TTL_SECONDS)
    return jwks


def _find_public_key(jwks: dict[str, Any], kid: str) -> Any | None:
    for key_dict in jwks.get("keys", []):
        if key_dict.get("kid") == kid:
            return RSAAlgorithm.from_jwk(key_dict)
    return None


async def verify_app_check_token(
    token: str | None,
    *,
    mode: str,
    project_number: str | None = None,
    jwks_override: dict[str, Any] | None = None,
) -> AppCheckVerificationResult:
    """Firebase App Check JWT(X-Firebase-AppCheck)를 RS256 JWKS로 검증한다.

    - mode == "off": 검증을 건너뛴다.
    - mode == "monitor": 실패/누락 시 경고 로그만 남기고 요청을 통과시킨다.
    - mode == "enforce": 유효하지 않으면 ok=False를 반환해 401로 차단한다.
    """
    normalized_mode = (mode or "monitor").strip().lower()
    if normalized_mode == "off":
        return AppCheckVerificationResult(ok=True, mode="off")

    proj_num = (project_number if project_number is not None else _get_firebase_project_number()).strip()
    if not proj_num:
        reason = "firebase_project_number_missing"
        if normalized_mode == "monitor":
            logger.warning("App Check monitor: %s", reason)
            return AppCheckVerificationResult(ok=True, mode="monitor", reason=reason)
        return AppCheckVerificationResult(ok=False, mode="enforce", reason=reason)

    raw_token = (token or "").strip()
    if not raw_token:
        reason = "missing_app_check_token"
        if normalized_mode == "monitor":
            logger.warning("App Check monitor: %s", reason)
            return AppCheckVerificationResult(ok=True, mode="monitor", reason=reason)
        return AppCheckVerificationResult(ok=False, mode="enforce", reason=reason)

    try:
        header = jwt.get_unverified_header(raw_token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise jwt.InvalidTokenError("Unsupported App Check JWT header")
        kid = str(header["kid"])

        jwks = jwks_override if jwks_override is not None else await _fetch_jwks()
        public_key = _find_public_key(jwks, kid)
        if public_key is None and jwks_override is None:
            jwks = await _fetch_jwks(force_refresh=True)
            public_key = _find_public_key(jwks, kid)
        if public_key is None:
            raise jwt.InvalidTokenError(f"Unknown App Check key id: {kid}")

        expected_issuer = f"https://firebaseappcheck.googleapis.com/{proj_num}"
        expected_audience = f"projects/{proj_num}"
        claims = jwt.decode(
            raw_token,
            key=public_key,
            algorithms=["RS256"],
            audience=expected_audience,
            issuer=expected_issuer,
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
        return AppCheckVerificationResult(
            ok=True,
            mode=normalized_mode,
            app_id=str(claims.get("sub") or ""),
        )
    except Exception as exc:
        reason = f"invalid_app_check_token:{type(exc).__name__}"
        if normalized_mode == "monitor":
            logger.warning("App Check monitor failed (%s): %s", reason, exc)
            return AppCheckVerificationResult(ok=True, mode="monitor", reason=reason)
        logger.warning("App Check enforce rejected request (%s): %s", reason, exc)
        return AppCheckVerificationResult(ok=False, mode="enforce", reason=reason)
