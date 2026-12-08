"""Supabase Storage REST 호출을 모은 작은 헬퍼.

업로드·목록·삭제는 모두 서비스 롤 키로만 한다. 키는 요청 헤더에만 싣고 에러 메시지나 로그에는 남기지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from auth_config import SupabaseAuthConfigurationError, get_supabase_auth_config


LIST_PAGE_SIZE = 1000


class StorageError(RuntimeError):
    """Storage 요청이 실패했을 때. 라우터에서 502로 바꾼다."""


@dataclass(frozen=True)
class StorageObject:
    path: str
    created_at: datetime | None


def _service_headers() -> tuple[str, dict[str, str]]:
    try:
        config = get_supabase_auth_config()
    except SupabaseAuthConfigurationError as exc:
        raise StorageError(str(exc)) from exc
    if not config.service_role_key:
        raise StorageError("SUPABASE_SERVICE_ROLE_KEY가 없어 Storage를 쓸 수 없습니다.")
    headers = {
        "Authorization": f"Bearer {config.service_role_key}",
        "apikey": config.service_role_key,
    }
    return config.project_url, headers


def public_url(bucket: str, path: str) -> str:
    project_url = get_supabase_auth_config().project_url
    return f"{project_url}/storage/v1/object/public/{bucket}/{path}"


def upload_object(
    bucket: str,
    path: str,
    body: bytes,
    *,
    content_type: str,
    cache_control: str = "max-age=31536000",
) -> str:
    """파일을 올리고 공개 URL을 돌려준다. 같은 경로가 이미 있으면 실패한다."""
    project_url, headers = _service_headers()
    try:
        response = httpx.post(
            f"{project_url}/storage/v1/object/{bucket}/{path}",
            content=body,
            headers={
                **headers,
                "Content-Type": content_type,
                "Cache-Control": cache_control,
                "x-upsert": "false",
            },
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise StorageError(f"Storage 업로드 요청 실패: {exc.__class__.__name__}") from exc
    if response.status_code >= 400:
        raise StorageError(f"Storage 업로드 실패 ({response.status_code}): {response.text[:200]}")
    return public_url(bucket, path)


def _parse_created_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def list_objects(bucket: str, prefix: str) -> list[StorageObject]:
    """prefix 폴더 바로 아래의 파일 목록. 하위 폴더는 건너뛴다."""
    project_url, headers = _service_headers()
    folder = prefix.strip("/")
    objects: list[StorageObject] = []
    offset = 0
    while True:
        try:
            response = httpx.post(
                f"{project_url}/storage/v1/object/list/{bucket}",
                json={
                    "prefix": folder,
                    "limit": LIST_PAGE_SIZE,
                    "offset": offset,
                    "sortBy": {"column": "name", "order": "asc"},
                },
                headers=headers,
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise StorageError(f"Storage 목록 요청 실패: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise StorageError(f"Storage 목록 조회 실패 ({response.status_code}): {response.text[:200]}")
        items = response.json()
        if not isinstance(items, list):
            raise StorageError("Storage 목록 응답 형식이 올바르지 않습니다.")
        for item in items:
            # 폴더는 id가 null로 온다.
            if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
                continue
            objects.append(
                StorageObject(
                    path=f"{folder}/{item['name']}" if folder else item["name"],
                    created_at=_parse_created_at(item.get("created_at")),
                )
            )
        if len(items) < LIST_PAGE_SIZE:
            return objects
        offset += LIST_PAGE_SIZE


def delete_objects(bucket: str, paths: list[str]) -> None:
    if not paths:
        return
    project_url, headers = _service_headers()
    try:
        response = httpx.request(
            "DELETE",
            f"{project_url}/storage/v1/object/{bucket}",
            json={"prefixes": paths},
            headers=headers,
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise StorageError(f"Storage 삭제 요청 실패: {exc.__class__.__name__}") from exc
    if response.status_code >= 400:
        raise StorageError(f"Storage 삭제 실패 ({response.status_code}): {response.text[:200]}")
