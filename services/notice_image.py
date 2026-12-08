"""공지·긴급공지 본문에 넣는 이미지.

관리자 편집기가 이미지를 올리면 공개 버킷 notice-images에 저장하고 공개 URL을 돌려준다.
편집기는 그 URL을 마크다운(`![](url)`)으로 본문에 넣으므로 DB에는 별도 컬럼이 없다.

올리기 전에 Pillow로 다시 저장한다. 휴대폰 사진의 EXIF(촬영 위치·기기 정보)·XMP·주석을 버리고,
EXIF 회전 정보는 픽셀에 반영해 세로 사진이 눕지 않게 한다. 정지 이미지는 긴 변을 2048px로 줄인다.
실제로 디코딩되지 않는 파일과 해상도·프레임이 지나치게 큰 파일도 여기서 거절한다.

운영 서버 메모리가 412MB 정도라 처리 메모리를 작게 유지한다. JPEG은 DCT 단계에서 1/2~1/8로 줄여
디코딩(draft)하고, 축소를 회전보다 먼저 해서 큰 이미지의 복사본을 만들지 않는다.

정리는 참조 기반으로 한다. 두 공지 테이블 본문 어디에도 URL이 없고, 올린 지 하루가 지난 파일만 지운다.
수정 때 뺀 이미지, 삭제된 공지의 이미지, 올려 놓고 저장하지 않은 초안 이미지를 한 규칙으로 처리하고,
여러 공지가 같은 이미지를 써도 지우지 않는다.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections.abc import Callable
from io import BytesIO
from datetime import datetime, timedelta, timezone
from typing import Any, BinaryIO, Literal
from urllib.parse import urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from auth_config import SupabaseAuthConfigurationError, get_supabase_auth_config

from models.emergency_notice import EmergencyNotice
from models.notice import Notice
from services import supabase_storage
from services.supabase_storage import StorageError


logger = logging.getLogger(__name__)

BUCKET = "notice-images"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# multipart 경계·헤더·kind 필드 몫으로 여유를 조금 둔다. Content-Length가 이보다 크면 본문을 읽지 않고 거절한다.
MAX_UPLOAD_REQUEST_BYTES = MAX_IMAGE_BYTES + 64 * 1024
ORPHAN_GRACE_PERIOD = timedelta(hours=24)
# 정지 이미지는 긴 변을 이 크기까지 줄여 저장한다(앱 화면에는 충분하고, 내려받는 용량도 준다).
MAX_OUTPUT_SIDE = 2048
# 아래 한도는 처리 중 최대 메모리를 재서 정했다(2026-12-09, Pillow 13).
# JPEG은 줄여서 디코딩하므로 원본 화소가 커도 메모리가 적다: 2,400만 화소 +56MB, 4,800만 화소 +87MB.
MAX_JPEG_PIXELS = 50_000_000
# PNG·WebP·GIF는 원본 크기로 디코딩하고, 축소할 때 복사본이 생긴다.
# 4K(830만 화소)에서 PNG RGBA +94MB, WebP +135MB였다. 600만 화소면 대략 70~100MB.
MAX_PIXELS = 6_000_000
# 움직이는 이미지는 줄이지 않는다. GIF 저장기가 모든 프레임을 들고 있어 전체 화소 ≈ 메모리(바이트)다.
MAX_ANIMATION_FRAMES = 300
MAX_ANIMATION_TOTAL_PIXELS = 30_000_000
# 한 프로세스에서 이미지 처리는 한 번에 하나만 한다. 동시에 올리면 메모리가 겹쳐 쌓이지 않게 차례를 기다린다.
_PROCESSING_SLOT = threading.BoundedSemaphore(1)
JPEG_QUALITY = 90
WEBP_QUALITY = 90

NoticeImageKind = Literal["notice", "emergency"]
FOLDERS: dict[str, str] = {
    "notice": "notices",
    "emergency": "emergency-notices",
}

# 확장자 → Content-Type. 버킷의 allowed_mime_types와 맞춘다.
CONTENT_TYPES = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
}

IMAGE_PATH_PATTERN = re.compile(
    rf"/storage/v1/object/public/{re.escape(BUCKET)}/"
    r"((?:notices|emergency-notices)/[0-9a-f]{32}\.(?:jpg|png|webp|gif))"
)

EMPTY_FILE_MESSAGE = "빈 파일은 올릴 수 없습니다."
TOO_LARGE_MESSAGE = "이미지는 5MB 이하만 올릴 수 있습니다."
UNSUPPORTED_TYPE_MESSAGE = "JPG, PNG, WebP, GIF 이미지만 올릴 수 있습니다."
UNREADABLE_MESSAGE = "이미지 파일을 읽을 수 없습니다. 손상되지 않은 파일인지 확인해 주세요."
TOO_MANY_PIXELS_MESSAGE = "이미지 해상도가 너무 큽니다. 크기를 줄여서 올려 주세요."
TOO_MANY_FRAMES_MESSAGE = "움직이는 이미지의 프레임이 너무 많거나 큽니다."

# 확장자 ↔ Pillow 형식 이름. 휴대폰 JPEG은 깊이·HDR 맵이 붙은 MPO로 열리기도 한다(JPEG 오프너가 MPO로 연다).
PIL_FORMAT_NAMES = {"jpg": "JPEG", "png": "PNG", "webp": "WEBP", "gif": "GIF"}
PIL_OPEN_FORMATS = {"jpg": ["JPEG"], "png": ["PNG"], "webp": ["WEBP"], "gif": ["GIF"]}


class NoticeImageError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def detect_image_extension(head: bytes) -> str | None:
    """파일 앞부분 시그니처로 형식을 판별한다. Content-Type 헤더나 파일명은 믿지 않는다."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def read_limited(stream: BinaryIO, limit: int = MAX_IMAGE_BYTES) -> bytes:
    """limit보다 1바이트만 더 읽어 초과 여부를 판단한다. 큰 파일을 통째로 메모리에 올리지 않는다."""
    body = stream.read(limit + 1)
    if len(body) > limit:
        raise NoticeImageError(TOO_LARGE_MESSAGE, status_code=413)
    if not body:
        raise NoticeImageError(EMPTY_FILE_MESSAGE)
    return body


def fit_within(size: tuple[int, int], max_side: int = MAX_OUTPUT_SIDE) -> tuple[int, int]:
    """비율을 유지한 채 긴 변이 max_side 이하가 되는 크기. 이미 작으면 그대로."""
    width, height = size
    longest = max(width, height)
    if longest <= max_side:
        return width, height
    scale = max_side / longest
    return max(1, round(width * scale)), max(1, round(height * scale))


def _save_still(image: Image.Image, extension: str) -> bytes:
    icc_profile = image.info.get("icc_profile")
    transparency = image.info.get("transparency")
    # MPO는 첫 장(본 사진)만 쓴다.
    image.seek(0)
    target = fit_within(image.size)
    if extension == "jpg":
        # 목표 크기 이상을 유지하는 가장 작은 배율(1/2, 1/4, 1/8)로 디코딩한다.
        image.draft(None, target)
    # 축소를 먼저 한다. 회전(exif_transpose)은 복사본을 만들므로 작아진 이미지에서 해야 메모리가 적다.
    # 회전해도 긴 변 기준 제한은 같다.
    image.thumbnail((MAX_OUTPUT_SIDE, MAX_OUTPUT_SIDE), Image.Resampling.LANCZOS, reducing_gap=None)
    still = ImageOps.exif_transpose(image)
    # 원본에서 넘어온 exif·xmp·comment 등을 저장기가 다시 쓰지 않게 비운다.
    still.info = {}

    params: dict[str, Any] = {}
    if icc_profile:
        # 색 프로필은 남긴다. 버리면 iPhone(Display P3) 사진 색이 바랜다.
        params["icc_profile"] = icc_profile
    if transparency is not None and extension in ("png", "gif"):
        params["transparency"] = transparency

    output = BytesIO()
    if extension == "jpg":
        if still.mode not in ("RGB", "L", "CMYK"):
            still = still.convert("RGB")
        still.save(output, format="JPEG", quality=JPEG_QUALITY, optimize=True, exif=b"", **params)
    elif extension == "png":
        still.save(output, format="PNG", optimize=True, **params)
    elif extension == "webp":
        if still.mode not in ("RGB", "RGBA"):
            still = still.convert("RGBA" if still.has_transparency_data else "RGB")
        still.save(output, format="WEBP", quality=WEBP_QUALITY, exif=b"", xmp=b"", **params)
    else:
        still.save(output, format="GIF", comment=b"", **params)
    return output.getvalue()


def _save_animation(image: Image.Image, extension: str) -> bytes:
    """프레임을 한 장씩 읽어 다시 쓴다. 프레임별 표시 시간은 저장기가 원본 프레임에서 가져온다."""
    params: dict[str, Any] = {"save_all": True, "format": PIL_FORMAT_NAMES[extension]}
    if "loop" in image.info:
        params["loop"] = image.info["loop"]
    if extension == "gif":
        params["comment"] = b""
    elif extension == "webp":
        params.update(quality=WEBP_QUALITY, exif=b"", xmp=b"")
    elif extension == "png":
        params.update(exif=b"")
    # 첫 프레임의 메타데이터가 전체 파일 정보로 다시 쓰이지 않게 비운다.
    for key in ("exif", "xmp", "XML:com.adobe.xmp", "comment", "icc_profile"):
        image.info.pop(key, None)
    output = BytesIO()
    image.save(output, **params)
    return output.getvalue()


def sanitize_image(body: bytes, extension: str) -> bytes:
    """회전을 반영하고 메타데이터를 버린 채(정지 이미지는 줄여서) 같은 형식으로 다시 저장한다."""
    try:
        with _PROCESSING_SLOT, Image.open(BytesIO(body), formats=PIL_OPEN_FORMATS[extension]) as image:
            width, height = image.size
            pixel_limit = MAX_JPEG_PIXELS if extension == "jpg" else MAX_PIXELS
            if width * height > pixel_limit:
                raise NoticeImageError(TOO_MANY_PIXELS_MESSAGE, status_code=413)
            frame_count = getattr(image, "n_frames", 1)
            # JPEG(MPO)의 추가 장은 깊이·HDR 맵이라 애니메이션이 아니다.
            # 움직이는 이미지는 줄이지 않고, 프레임 수·전체 화소로만 제한한다.
            if frame_count > 1 and extension != "jpg":
                if frame_count > MAX_ANIMATION_FRAMES or width * height * frame_count > MAX_ANIMATION_TOTAL_PIXELS:
                    raise NoticeImageError(TOO_MANY_FRAMES_MESSAGE, status_code=413)
                output = _save_animation(image, extension)
            else:
                output = _save_still(image, extension)
    except NoticeImageError:
        raise
    except Image.DecompressionBombError as exc:
        raise NoticeImageError(TOO_MANY_PIXELS_MESSAGE, status_code=413) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError, IndexError) as exc:
        raise NoticeImageError(UNREADABLE_MESSAGE) from exc

    if len(output) > MAX_IMAGE_BYTES:
        raise NoticeImageError(TOO_LARGE_MESSAGE, status_code=413)
    return output


def handle_notice_image_upload(kind: Any, file: Any) -> dict[str, str]:
    """multipart에서 꺼낸 값을 검사해 올린다. 라우터가 인증을 마친 뒤 스레드풀에서 부른다."""
    if not isinstance(kind, str) or kind not in FOLDERS:
        raise NoticeImageError("kind는 notice 또는 emergency여야 합니다.", status_code=422)
    if not isinstance(file, UploadFile):
        raise NoticeImageError("이미지 파일이 없습니다.", status_code=422)
    return upload_notice_image(kind, read_limited(file.file))


def build_image_path(kind: NoticeImageKind, extension: str) -> str:
    return f"{FOLDERS[kind]}/{uuid.uuid4().hex}.{extension}"


def upload_notice_image(kind: NoticeImageKind, body: bytes) -> dict[str, str]:
    if kind not in FOLDERS:
        raise NoticeImageError("알 수 없는 이미지 구분입니다.")
    if not body:
        raise NoticeImageError(EMPTY_FILE_MESSAGE)
    if len(body) > MAX_IMAGE_BYTES:
        raise NoticeImageError(TOO_LARGE_MESSAGE, status_code=413)
    extension = detect_image_extension(body[:16])
    if extension is None:
        raise NoticeImageError(UNSUPPORTED_TYPE_MESSAGE, status_code=415)

    clean_body = sanitize_image(body, extension)
    path = build_image_path(kind, extension)
    url = supabase_storage.upload_object(BUCKET, path, clean_body, content_type=CONTENT_TYPES[extension])
    return {"url": url, "path": path}


def extract_image_paths(content: str | None) -> set[str]:
    if not content:
        return set()
    return set(IMAGE_PATH_PATTERN.findall(content))


def collect_referenced_paths(db: Session) -> set[str]:
    referenced: set[str] = set()
    for (content,) in db.query(Notice.content).all():
        referenced |= extract_image_paths(content)
    for (content,) in db.query(EmergencyNotice.content).all():
        referenced |= extract_image_paths(content)
    return referenced


def find_unused_paths(
    objects: list[supabase_storage.StorageObject],
    referenced: set[str],
    now: datetime,
) -> list[str]:
    cutoff = now - ORPHAN_GRACE_PERIOD
    unused = []
    for item in objects:
        # 시각을 모르는 파일은 작성 중일 수도 있으니 남긴다.
        if item.created_at is None:
            continue
        created_at = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=timezone.utc)
        if created_at <= cutoff and item.path not in referenced:
            unused.append(item.path)
    return unused


def _project_ref(project_url: str) -> str | None:
    host = urlsplit(project_url).hostname or ""
    if not host.endswith(".supabase.co"):
        return None
    ref = host.removesuffix(".supabase.co")
    return ref if re.fullmatch(r"[a-z0-9]+", ref) else None


def is_same_supabase_project(db_url: URL, project_url: str) -> bool:
    """DB와 Storage가 같은 Supabase 프로젝트인지 본다.

    Supabase DB 주소에는 프로젝트 ref가 들어 있다(풀러: 사용자명 postgres.<ref>, 직접 연결: 호스트 db.<ref>.supabase.co).
    """
    if db_url.get_backend_name() != "postgresql":
        return False
    ref = _project_ref(project_url)
    if not ref:
        return False
    username = db_url.username or ""
    host = db_url.host or ""
    return username.endswith(f".{ref}") or host == f"db.{ref}.supabase.co"


def cleanup_unused_notice_images(
    session_factory: Callable[[], Session] | None = None,
    *,
    now: datetime | None = None,
) -> list[str]:
    """쓰이지 않는 이미지를 지우고 지운 경로를 돌려준다. 실패해도 예외를 던지지 않는다.

    공지 저장·삭제 응답 뒤 BackgroundTasks로 돌린다. 공지 저장 결과에는 영향이 없다.
    """
    if session_factory is None:
        from database import SessionLocal

        session_factory = SessionLocal

    try:
        db = session_factory()
        try:
            # 참조는 이 DB에서 세고 삭제는 SUPABASE_PROJECT_URL의 버킷에서 한다. 둘이 다른 곳이면
            # (테스트 SQLite, 로컬 Postgres + 운영 키 등) 운영 이미지가 전부 "안 쓰임"으로 보여 지워지므로 건너뛴다.
            try:
                project_url = get_supabase_auth_config().project_url
            except SupabaseAuthConfigurationError:
                return []
            if not is_same_supabase_project(db.get_bind().url, project_url):
                logger.info("DB와 Storage가 같은 Supabase 프로젝트가 아니라 공지 이미지 정리를 건너뜁니다.")
                return []

            objects: list[supabase_storage.StorageObject] = []
            for folder in FOLDERS.values():
                objects.extend(supabase_storage.list_objects(BUCKET, folder))
            if not objects:
                return []

            # 목록을 먼저 받고 참조를 나중에 읽는다. 그 사이 저장된 공지의 이미지를 놓치지 않기 위해서다.
            referenced = collect_referenced_paths(db)
        finally:
            db.close()

        unused = find_unused_paths(objects, referenced, now or datetime.now(timezone.utc))
        supabase_storage.delete_objects(BUCKET, unused)
    except StorageError as exc:
        logger.warning("공지 이미지 정리 실패: %s", exc)
        return []
    except Exception:
        logger.exception("공지 이미지 정리 중 예상하지 못한 오류")
        return []

    if unused:
        logger.info("쓰이지 않는 공지 이미지 %d개를 지웠습니다.", len(unused))
    return unused
