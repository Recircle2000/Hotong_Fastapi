from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SESSION_SECRET_KEY", "test-secret-key")

from database import get_db
from models import Base
from models.ai_error_report import AiErrorReport
from routers.admin_v2 import get_admin_api_user, router as admin_v2_router
from routers.ai import router as ai_router
from services.ai_guard import clear_memory_rate_limits
from services.app_settings import set_ai_app_check_mode


class AiErrorReportTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_memory_rate_limits()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine)

        self.app = FastAPI()
        self.app.include_router(ai_router)
        self.app.include_router(admin_v2_router)

        def _override_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        self.app.dependency_overrides[get_db] = _override_db
        self.app.dependency_overrides[get_admin_api_user] = lambda: SimpleNamespace(
            id=1, username="admin", is_admin=True
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.app.dependency_overrides.clear()
        self.engine.dispose()
        clear_memory_rate_limits()

    def _valid_payload(self, **overrides):
        body = {
            "consent": True,
            "reason": "wrong_timetable",
            "comment": "천안역 물어봤는데 아산역으로 답했어요",
            "user_message": "그럼 지하철은?",
            "ai_answer": "15:45에 출발하는 광운대행 지하철을 타시면 돼요.",
            "history": [
                {"role": "user", "text": "천안역 기차 알려줘"},
                {"role": "assistant", "text": "15:53 ITX-새마을 열차를 타시면 돼요."},
            ],
            "steps": [
                {
                    "id": "classify",
                    "label": "질문 의도 분류 완료",
                    "status": "done",
                    "detail": "Gemini Decision 2 · 지하철",
                    "elapsed_ms": 620,
                    "is_tool": False,
                },
            ],
            "cards": [
                {
                    "type": "subway",
                    "title": "아산역 1호선",
                    "subtitle": "상행 15:45",
                }
            ],
            "campus": "아산",
            "app_version": "1.4.0+10",
            "platform": "ios",
            "install_id": "test-device-1",
        }
        body.update(overrides)
        return body

    def test_requires_consent_and_forbids_extra_fields(self) -> None:
        res_no_consent = self.client.post(
            "/api/ai/report",
            json=self._valid_payload(consent=False),
        )
        self.assertEqual(res_no_consent.status_code, 422)

        res_extra = self.client.post(
            "/api/ai/report",
            json=self._valid_payload(latitude=36.736, longitude=127.074),
        )
        self.assertEqual(res_extra.status_code, 422)

    @patch("services.ai_guard.redis_available", return_value=False)
    def test_app_check_enforce_blocks_missing_token(self, _mock_redis) -> None:
        with self.SessionLocal() as db:
            set_ai_app_check_mode(db, "enforce", admin_id=1)

        res = self.client.post("/api/ai/report", json=self._valid_payload())
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json()["detail"]["code"], "app_check_required")

    @patch("services.ai_guard.redis_available", return_value=False)
    def test_create_report_and_admin_v2_crud(self, _mock_redis) -> None:
        with self.SessionLocal() as db:
            set_ai_app_check_mode(db, "monitor", admin_id=1)

        create_res = self.client.post("/api/ai/report", json=self._valid_payload())
        self.assertEqual(create_res.status_code, 201)
        created = create_res.json()
        self.assertEqual(created["status"], "open")
        report_id = created["id"]

        list_res = self.client.get("/api/admin-v2/ai/reports?status=open")
        self.assertEqual(list_res.status_code, 200)
        items = list_res.json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], report_id)
        self.assertEqual(items[0]["reason"], "wrong_timetable")
        self.assertEqual(items[0]["user_message"], "그럼 지하철은?")
        self.assertEqual(len(items[0]["history"]), 2)
        self.assertEqual(len(items[0]["steps"]), 1)
        self.assertEqual(len(items[0]["cards"]), 1)

        detail_res = self.client.get(f"/api/admin-v2/ai/reports/{report_id}")
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(detail_res.json()["comment"], "천안역 물어봤는데 아산역으로 답했어요")

        patch_res = self.client.patch(
            f"/api/admin-v2/ai/reports/{report_id}",
            json={"status": "resolved", "admin_note": "후속 대화 역 유지 수정 완료"},
        )
        self.assertEqual(patch_res.status_code, 200)
        patched = patch_res.json()
        self.assertEqual(patched["status"], "resolved")
        self.assertEqual(patched["admin_note"], "후속 대화 역 유지 수정 완료")
        self.assertIsNotNone(patched["reviewed_at"])

        clear_note_res = self.client.patch(
            f"/api/admin-v2/ai/reports/{report_id}",
            json={"admin_note": ""},
        )
        self.assertEqual(clear_note_res.status_code, 200)
        cleared = clear_note_res.json()
        self.assertIsNone(cleared["admin_note"])
        self.assertEqual(cleared["status"], "resolved")

        delete_res = self.client.delete(f"/api/admin-v2/ai/reports/{report_id}")
        self.assertEqual(delete_res.status_code, 204)

        with self.SessionLocal() as db:
            self.assertIsNone(db.get(AiErrorReport, report_id))

    @patch("services.ai_guard.redis_available", return_value=False)
    def test_report_rate_limit_blocks_fourth_request(self, _mock_redis) -> None:
        with self.SessionLocal() as db:
            set_ai_app_check_mode(db, "off", admin_id=1)

        for _ in range(3):
            res = self.client.post("/api/ai/report", json=self._valid_payload())
            self.assertEqual(res.status_code, 201)

        fourth = self.client.post("/api/ai/report", json=self._valid_payload())
        self.assertEqual(fourth.status_code, 429)
        self.assertEqual(fourth.json()["detail"]["code"], "report_rate_limit_exceeded")

    @patch("services.ai_guard.redis_available", return_value=False)
    def test_report_ip_limit_does_not_increment_device_daily_counter(self, _mock_redis) -> None:
        from datetime import datetime, timezone
        from services import ai_guard

        now = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)
        day_bucket = now.astimezone(ai_guard.KST).strftime("%Y%m%d")

        with patch.dict("os.environ", {"AI_REPORT_IP_PER_HOUR_LIMIT": "1"}):
            ai_guard.check_report_rate_limits(device_key="dev-a", client_ip="1.2.3.4", now=now)
            with self.assertRaises(ai_guard.AiGuardError) as ctx:
                ai_guard.check_report_rate_limits(device_key="dev-b", client_ip="1.2.3.4", now=now)
            self.assertEqual(ctx.exception.code, "report_ip_rate_limit_exceeded")

        # IP 한도에 걸린 dev-b는 기기 일일 카운터가 증가하지 않아야 한다.
        self.assertEqual(ai_guard._get_counter(f"ai:report:rl:dev_d:dev-b:{day_bucket}"), 0)
        self.assertEqual(ai_guard._get_counter(f"ai:report:rl:dev_d:dev-a:{day_bucket}"), 1)


if __name__ == "__main__":
    unittest.main()
