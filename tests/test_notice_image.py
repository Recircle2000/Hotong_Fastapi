import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest import mock

import httpx
from PIL import Image, ImageCms
from PIL.PngImagePlugin import PngInfo
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)
os.environ["FIREBASE_CREDENTIALS_B64"] = ""

from auth_config import SupabaseAuthConfig  # noqa: E402
from database import get_db  # noqa: E402
from models import Base, User  # noqa: E402
from routers import admin_v2  # noqa: E402
from services import notice_image, supabase_storage  # noqa: E402
from services.admin_auth import clear_login_failures  # noqa: E402
from services.supabase_storage import StorageError, StorageObject  # noqa: E402
from utils.security import hash_password  # noqa: E402


PROJECT_URL = "https://example.supabase.co"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 32
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

# FAKE_CONFIG(example 프로젝트)와 같은 프로젝트의 풀러 주소
SAME_PROJECT_DB_URL = "postgresql://postgres.example:pw@aws-1-ap-northeast-2.pooler.supabase.com:5432/postgres"

FAKE_CONFIG = SupabaseAuthConfig(
    project_url=PROJECT_URL,
    issuer=f"{PROJECT_URL}/auth/v1",
    jwks_url=f"{PROJECT_URL}/auth/v1/.well-known/jwks.json",
    service_role_key="test-service-role-key",
)


GPS_LATITUDE = (36.0, 44.0, 12.5)
XMP = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><secret>admin-phone</secret></x:xmpmeta>'
SRGB_ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def private_exif(orientation: int = 1) -> Image.Exif:
    """촬영 위치·기기 정보가 들어 있는 휴대폰 사진 같은 EXIF."""
    exif = Image.Exif()
    exif[0x0112] = orientation  # Orientation
    exif[0x010F] = "PhoneMaker"  # Make
    exif[0x8825] = {1: "N", 2: GPS_LATITUDE}  # GPSInfo
    return exif


def encode(image: Image.Image, fmt: str, **params) -> bytes:
    output = BytesIO()
    image.save(output, format=fmt, **params)
    return output.getvalue()


def landscape(mode: str = "RGB") -> Image.Image:
    # 왼쪽 절반 빨강, 오른쪽 절반 파랑. 회전 결과를 색으로 확인한다.
    image = Image.new(mode, (40, 20), "blue")
    image.paste("red", (0, 0, 20, 20))
    return image


REAL_JPEG = encode(landscape(), "JPEG")
REAL_PNG = encode(landscape(), "PNG")


def assert_no_private_metadata(test: unittest.TestCase, body: bytes) -> Image.Image:
    for marker in (b"PhoneMaker", b"admin-phone", b"secret comment", b"Exif\x00\x00"):
        test.assertNotIn(marker, body)
    image = Image.open(BytesIO(body))
    test.assertEqual(len(image.getexif()), 0)
    for key in ("exif", "xmp", "XML:com.adobe.xmp", "comment", "Comment"):
        test.assertNotIn(key, image.info)
    return image


def image_url(path: str) -> str:
    return f"{PROJECT_URL}/storage/v1/object/public/notice-images/{path}"


class DetectImageTests(unittest.TestCase):
    def test_detects_allowed_formats_by_signature(self):
        self.assertEqual(notice_image.detect_image_extension(PNG[:16]), "png")
        self.assertEqual(notice_image.detect_image_extension(JPEG[:16]), "jpg")
        self.assertEqual(notice_image.detect_image_extension(GIF[:16]), "gif")
        self.assertEqual(notice_image.detect_image_extension(WEBP[:16]), "webp")

    def test_rejects_svg_and_unknown(self):
        self.assertIsNone(notice_image.detect_image_extension(SVG[:16]))
        self.assertIsNone(notice_image.detect_image_extension(b"RIFF\x00\x00\x00\x00WAVE"))
        self.assertIsNone(notice_image.detect_image_extension(b""))


class SanitizeTests(unittest.TestCase):
    def test_jpeg_drops_gps_xmp_comment_and_applies_rotation(self):
        # Orientation 6 = 시계 방향 90도 회전해서 보여야 하는 세로 사진
        body = encode(
            landscape(), "JPEG", exif=private_exif(orientation=6), xmp=XMP,
            comment=b"secret comment", icc_profile=SRGB_ICC,
        )
        clean = notice_image.sanitize_image(body, "jpg")

        image = assert_no_private_metadata(self, clean)
        self.assertEqual(image.format, "JPEG")
        self.assertEqual(image.size, (20, 40))
        # 회전 뒤 위쪽은 원래 왼쪽(빨강)이다.
        red, green, blue = image.convert("RGB").getpixel((10, 5))
        self.assertGreater(red, 200)
        self.assertLess(blue, 60)
        # 색 프로필은 남긴다.
        self.assertEqual(image.info.get("icc_profile"), SRGB_ICC)

    def test_mpo_jpeg_keeps_only_main_picture(self):
        depth_map = Image.new("RGB", (40, 20), "gray")
        body = encode(landscape(), "MPO", save_all=True, append_images=[depth_map], exif=private_exif())
        self.assertEqual(notice_image.detect_image_extension(body[:16]), "jpg")

        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "jpg"))
        self.assertEqual(image.format, "JPEG")
        self.assertEqual(getattr(image, "n_frames", 1), 1)

    def test_png_drops_exif_and_text_chunks(self):
        text = PngInfo()
        text.add_text("Comment", "secret comment")
        text.add_itxt("XML:com.adobe.xmp", XMP.decode())
        body = encode(landscape("RGBA"), "PNG", exif=private_exif(), pnginfo=text)

        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "png"))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.mode, "RGBA")

    def test_webp_drops_exif_and_xmp(self):
        body = encode(landscape(), "WEBP", exif=private_exif(orientation=6), xmp=XMP)
        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "webp"))
        self.assertEqual(image.format, "WEBP")
        self.assertEqual(image.size, (20, 40))

    def test_gif_drops_comment(self):
        body = encode(landscape().convert("P"), "GIF", comment=b"secret comment")
        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "gif"))
        self.assertEqual(image.format, "GIF")

    def test_animated_gif_keeps_frames_and_timing(self):
        frames = [Image.new("RGB", (16, 16), color).convert("P") for color in ("red", "green", "blue")]
        body = encode(
            frames[0], "GIF", save_all=True, append_images=frames[1:],
            duration=[100, 200, 300], loop=0, comment=b"secret comment",
        )
        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "gif"))
        self.assertEqual(image.n_frames, 3)
        durations = []
        for index in range(image.n_frames):
            image.seek(index)
            durations.append(image.info["duration"])
        self.assertEqual(durations, [100, 200, 300])

    def test_animated_webp_keeps_frames_and_drops_metadata(self):
        frames = [Image.new("RGB", (16, 16), color) for color in ("red", "green", "blue")]
        body = encode(
            frames[0], "WEBP", save_all=True, append_images=frames[1:],
            duration=100, loop=0, exif=private_exif(), xmp=XMP,
        )
        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "webp"))
        self.assertEqual(image.n_frames, 3)

    def test_fit_within_keeps_ratio_and_small_sizes(self):
        self.assertEqual(notice_image.fit_within((4000, 3000)), (2048, 1536))
        self.assertEqual(notice_image.fit_within((1000, 5000)), (410, 2048))
        self.assertEqual(notice_image.fit_within((800, 600)), (800, 600))

    def big_landscape(self, width: int = 4096, height: int = 2048) -> Image.Image:
        image = Image.new("RGB", (width, height), "blue")
        image.paste("red", (0, 0, width // 2, height))
        return image

    def test_large_rotated_jpeg_is_downscaled_after_rotation(self):
        body = encode(self.big_landscape(), "JPEG", exif=private_exif(orientation=6))
        image = assert_no_private_metadata(self, notice_image.sanitize_image(body, "jpg"))
        # 4096x2048 가로 사진을 세로로 돌리고 긴 변 2048로 줄인다.
        self.assertEqual(image.size, (1024, 2048))
        red, _, blue = image.convert("RGB").getpixel((512, 100))
        self.assertGreater(red, 200)
        self.assertLess(blue, 60)

    def test_jpeg_is_decoded_at_reduced_scale(self):
        body = encode(self.big_landscape(), "JPEG")
        with mock.patch.object(Image.Image, "thumbnail", autospec=True, side_effect=Image.Image.thumbnail) as thumbnail:
            notice_image.sanitize_image(body, "jpg")
        # draft 덕분에 축소 직전 이미지는 원본(4096x2048)이 아니라 1/2 크기다.
        decoded = thumbnail.call_args.args[0]
        self.assertEqual(decoded.size, (2048, 1024))

    def test_large_png_and_webp_are_downscaled(self):
        for fmt, ext in (("PNG", "png"), ("WEBP", "webp")):
            with self.subTest(fmt=fmt):
                body = encode(self.big_landscape(3000, 1000), fmt)
                image = Image.open(BytesIO(notice_image.sanitize_image(body, ext)))
                self.assertEqual(image.size, (2048, 683))
                self.assertEqual(image.format, fmt)

    def test_jpeg_has_higher_pixel_limit_than_other_formats(self):
        jpeg = encode(landscape(), "JPEG")
        with mock.patch.object(notice_image, "MAX_PIXELS", 10):
            notice_image.sanitize_image(jpeg, "jpg")
            with self.assertRaises(notice_image.NoticeImageError):
                notice_image.sanitize_image(REAL_PNG, "png")
        with mock.patch.object(notice_image, "MAX_JPEG_PIXELS", 10):
            with self.assertRaises(notice_image.NoticeImageError):
                notice_image.sanitize_image(jpeg, "jpg")

    def test_rejects_corrupt_and_mismatched_files(self):
        with self.assertRaises(notice_image.NoticeImageError) as corrupt:
            notice_image.sanitize_image(PNG, "png")
        self.assertEqual(corrupt.exception.status_code, 400)
        # 시그니처와 실제 형식이 다르면 거절한다.
        with self.assertRaises(notice_image.NoticeImageError):
            notice_image.sanitize_image(REAL_PNG, "jpg")

    def test_rejects_too_many_pixels_and_frames(self):
        with mock.patch.object(notice_image, "MAX_PIXELS", 40 * 20 - 1):
            with self.assertRaises(notice_image.NoticeImageError) as pixels:
                notice_image.sanitize_image(REAL_PNG, "png")
        self.assertEqual(pixels.exception.status_code, 413)

        frames = [Image.new("RGB", (8, 8), color).convert("P") for color in ("red", "green", "blue")]
        body = encode(frames[0], "GIF", save_all=True, append_images=frames[1:])
        with mock.patch.object(notice_image, "MAX_ANIMATION_FRAMES", 2):
            with self.assertRaises(notice_image.NoticeImageError) as animation:
                notice_image.sanitize_image(body, "gif")
        self.assertEqual(animation.exception.status_code, 413)


class ReferenceTests(unittest.TestCase):
    def test_extracts_only_this_bucket_paths(self):
        path = "notices/" + "a" * 32 + ".png"
        content = (
            f"앞 ![사진]({image_url(path)}) 뒤\n"
            f"![](https://other.example.com/storage/v1/object/public/bus-data/x.png)\n"
            f"![]({image_url('emergency-notices/' + 'b' * 32 + '.webp')})"
        )
        self.assertEqual(
            notice_image.extract_image_paths(content),
            {path, "emergency-notices/" + "b" * 32 + ".webp"},
        )
        self.assertEqual(notice_image.extract_image_paths(None), set())

    def test_unused_needs_grace_period_and_no_reference(self):
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        old = now - timedelta(hours=25)
        objects = [
            StorageObject("notices/old-unused.png", old),
            StorageObject("notices/old-used.png", old),
            StorageObject("notices/fresh-unused.png", now - timedelta(hours=1)),
            StorageObject("notices/unknown-time.png", None),
        ]
        unused = notice_image.find_unused_paths(objects, {"notices/old-used.png"}, now)
        self.assertEqual(unused, ["notices/old-unused.png"])


class SameProjectTests(unittest.TestCase):
    def check(self, db_url: str, project_url: str = PROJECT_URL) -> bool:
        return notice_image.is_same_supabase_project(make_url(db_url), project_url)

    def test_matches_pooler_and_direct_urls_of_same_project(self):
        self.assertTrue(self.check(SAME_PROJECT_DB_URL))
        self.assertTrue(self.check("postgresql://postgres:pw@db.example.supabase.co:5432/postgres"))

    def test_rejects_other_databases(self):
        self.assertFalse(self.check("postgresql://postgres.other:pw@aws-1-ap-northeast-2.pooler.supabase.com:5432/postgres"))
        self.assertFalse(self.check("postgresql://postgres:pw@localhost:5432/postgres"))
        self.assertFalse(self.check("postgresql://example:pw@localhost:5432/postgres"))
        self.assertFalse(self.check("sqlite:///:memory:"))
        self.assertFalse(self.check(SAME_PROJECT_DB_URL, "https://example.com"))


class CleanupTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(notice_image, "get_supabase_auth_config", return_value=FAKE_CONFIG)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_skips_other_database_without_calling_storage(self):
        local_postgres = mock.Mock()
        local_postgres.get_bind.return_value.url = make_url("postgresql://postgres:pw@localhost:5432/postgres")
        with mock.patch.object(supabase_storage, "list_objects") as list_objects:
            self.assertEqual(notice_image.cleanup_unused_notice_images(lambda: local_postgres), [])
        list_objects.assert_not_called()
        local_postgres.close.assert_called_once()

    def test_skips_sqlite_database_without_calling_storage(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=engine)
        factory = sessionmaker(bind=engine)
        with mock.patch.object(supabase_storage, "list_objects") as list_objects:
            self.assertEqual(notice_image.cleanup_unused_notice_images(factory), [])
        list_objects.assert_not_called()
        engine.dispose()

    def _postgres_session(self):
        session = mock.Mock()
        session.get_bind.return_value.url = make_url(SAME_PROJECT_DB_URL)
        return session

    def test_deletes_only_old_unreferenced_objects(self):
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        old = now - timedelta(days=2)
        session = self._postgres_session()

        def fake_list(bucket, folder):
            self.assertEqual(bucket, "notice-images")
            if folder == "notices":
                return [StorageObject("notices/keep.png", old), StorageObject("notices/drop.png", old)]
            return [StorageObject("emergency-notices/drop.gif", old)]

        with (
            mock.patch.object(supabase_storage, "list_objects", side_effect=fake_list),
            mock.patch.object(notice_image, "collect_referenced_paths", return_value={"notices/keep.png"}),
            mock.patch.object(supabase_storage, "delete_objects") as delete_objects,
        ):
            deleted = notice_image.cleanup_unused_notice_images(lambda: session, now=now)

        self.assertEqual(deleted, ["notices/drop.png", "emergency-notices/drop.gif"])
        delete_objects.assert_called_once_with("notice-images", deleted)
        session.close.assert_called_once()

    def test_storage_failure_is_logged_not_raised(self):
        session = self._postgres_session()
        with (
            mock.patch.object(supabase_storage, "list_objects", side_effect=StorageError("down")),
            mock.patch.object(supabase_storage, "delete_objects") as delete_objects,
            self.assertLogs(notice_image.logger, level="WARNING"),
        ):
            self.assertEqual(notice_image.cleanup_unused_notice_images(lambda: session), [])
        delete_objects.assert_not_called()


class StorageClientTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(supabase_storage, "get_supabase_auth_config", return_value=FAKE_CONFIG)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_list_skips_folders_and_parses_times(self):
        items = [
            {"name": "sub", "id": None},
            {"name": "a.png", "id": "1", "created_at": "2026-12-01T00:00:00.000Z"},
        ]
        with mock.patch.object(supabase_storage.httpx, "post", return_value=httpx.Response(200, json=items)) as post:
            objects = supabase_storage.list_objects("notice-images", "notices")

        self.assertEqual(objects, [StorageObject("notices/a.png", datetime(2026, 12, 1, tzinfo=timezone.utc))])
        self.assertEqual(post.call_args.args[0], f"{PROJECT_URL}/storage/v1/object/list/notice-images")
        self.assertEqual(post.call_args.kwargs["json"]["prefix"], "notices")

    def test_upload_sends_service_key_and_returns_public_url(self):
        with mock.patch.object(supabase_storage.httpx, "post", return_value=httpx.Response(200, json={})) as post:
            url = supabase_storage.upload_object("notice-images", "notices/x.png", PNG, content_type="image/png")

        self.assertEqual(url, image_url("notices/x.png"))
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer test-service-role-key")
        self.assertEqual(headers["x-upsert"], "false")
        self.assertEqual(headers["Content-Type"], "image/png")

    def test_missing_service_key_raises_storage_error(self):
        no_key = SupabaseAuthConfig(project_url=PROJECT_URL, issuer="", jwks_url="")
        with mock.patch.object(supabase_storage, "get_supabase_auth_config", return_value=no_key):
            with self.assertRaises(StorageError):
                supabase_storage.upload_object("notice-images", "notices/x.png", PNG, content_type="image/png")


class NoticeImageApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        cls.engine = create_engine(f"sqlite:///{cls.db_path}", connect_args={"check_same_thread": False})
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(bind=cls.engine)

        cls.app = FastAPI()
        cls.app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
        cls.app.include_router(admin_v2.router)

        def override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        cls.app.dependency_overrides[get_db] = override_get_db

    @classmethod
    def tearDownClass(cls):
        Base.metadata.drop_all(bind=cls.engine)
        cls.engine.dispose()
        os.close(cls.db_fd)
        os.unlink(cls.db_path)

    def setUp(self):
        clear_login_failures()
        self.client = TestClient(self.app)
        with self.SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                db.execute(table.delete())
            db.add(User(email="admin@example.com", hashed_password=hash_password("secret123"), is_admin=True))
            db.commit()

    def login(self):
        response = self.client.post(
            "/api/admin-v2/auth/login",
            json={"email": "admin@example.com", "password": "secret123"},
        )
        self.assertEqual(response.status_code, 200)

    def upload(self, body: bytes, kind: str = "notice", filename: str = "photo.png"):
        return self.client.post(
            "/api/admin-v2/notice-images",
            data={"kind": kind},
            files={"file": (filename, body, "image/png")},
        )

    def test_requires_admin_session_before_reading_body(self):
        # 로그인하지 않은 요청은 본문(multipart)을 읽기 전에 거절해야 한다.
        with mock.patch.object(Request, "form") as form:
            self.assertEqual(self.upload(PNG).status_code, 401)
        form.assert_not_called()

    def test_rejects_oversized_request_by_content_length_before_parsing(self):
        self.login()
        with mock.patch.object(Request, "form") as form:
            response = self.client.post(
                "/api/admin-v2/notice-images",
                content=b"x" * (notice_image.MAX_UPLOAD_REQUEST_BYTES + 1),
                headers={"Content-Type": "multipart/form-data; boundary=x"},
            )
        self.assertEqual(response.status_code, 413)
        form.assert_not_called()

    def test_uploads_detected_type_under_kind_folder(self):
        self.login()
        with mock.patch.object(
            supabase_storage, "upload_object", side_effect=lambda b, p, body, content_type: image_url(p)
        ) as upload:
            response = self.upload(
                encode(landscape(), "JPEG", exif=private_exif()), kind="emergency", filename="../../evil.png"
            )

        self.assertEqual(response.status_code, 201)
        path = response.json()["path"]
        # 확장자는 파일명이 아니라 내용으로 정하고, 원본 파일명은 경로에 쓰지 않는다.
        self.assertRegex(path, r"^emergency-notices/[0-9a-f]{32}\.jpg$")
        self.assertEqual(response.json()["url"], image_url(path))
        self.assertEqual(upload.call_args.kwargs["content_type"], "image/jpeg")
        self.assertEqual(upload.call_args.args[0], "notice-images")
        # 저장소에는 메타데이터를 버린 파일이 올라간다.
        assert_no_private_metadata(self, upload.call_args.args[2])

    def test_rejects_svg_large_empty_and_unknown_kind(self):
        self.login()
        with mock.patch.object(supabase_storage, "upload_object") as upload:
            self.assertEqual(self.upload(SVG, filename="a.svg").status_code, 415)
            self.assertEqual(self.upload(PNG + b"\x00" * notice_image.MAX_IMAGE_BYTES).status_code, 413)
            self.assertEqual(self.upload(b"").status_code, 400)
            self.assertEqual(self.upload(PNG, kind="shuttle").status_code, 422)
            no_file = self.client.post("/api/admin-v2/notice-images", data={"kind": "notice"})
            self.assertEqual(no_file.status_code, 422)
            two_files = self.client.post(
                "/api/admin-v2/notice-images",
                data={"kind": "notice"},
                files=[("file", ("a.png", PNG, "image/png")), ("file", ("b.png", PNG, "image/png"))],
            )
            self.assertEqual(two_files.status_code, 400)
        upload.assert_not_called()

    def test_storage_failure_returns_502_without_details(self):
        self.login()
        with mock.patch.object(
            supabase_storage, "upload_object", side_effect=StorageError("Storage 업로드 실패 (500): secret")
        ):
            response = self.upload(REAL_PNG)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("secret", response.json()["detail"])

    def test_notice_writes_schedule_cleanup(self):
        self.login()
        with mock.patch.object(admin_v2, "cleanup_unused_notice_images") as cleanup:
            created = self.client.post(
                "/api/admin-v2/notices",
                json={"title": "사진 공지", "content": f"![]({image_url('notices/' + 'c' * 32 + '.png')})"},
            )
            self.assertEqual(created.status_code, 201)
            notice_id = created.json()["id"]
            self.assertEqual(
                self.client.put(
                    f"/api/admin-v2/notices/{notice_id}", json={"title": "사진 공지", "content": "사진 뺌"}
                ).status_code,
                200,
            )
            self.assertEqual(self.client.delete(f"/api/admin-v2/notices/{notice_id}").status_code, 204)
            emergency = self.client.post(
                "/api/admin-v2/emergency-notices",
                json={
                    "category": "shuttle",
                    "title": "긴급",
                    "content": "내용",
                    "created_at": "2026-12-09T08:00:00",
                    "end_at": "2026-12-09T18:00:00",
                },
            )
            self.assertEqual(emergency.status_code, 201)
            self.assertEqual(
                self.client.delete(f"/api/admin-v2/emergency-notices/{emergency.json()['id']}").status_code, 204
            )
        self.assertEqual(cleanup.call_count, 5)


if __name__ == "__main__":
    unittest.main()
