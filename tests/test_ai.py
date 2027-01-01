import asyncio
import json
import os
import time
import unittest
from datetime import date, datetime, time as dt_time, timedelta, timezone
from unittest.mock import AsyncMock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ["SUPABASE_URL"] = "sqlite:///:memory:"
os.environ.pop("SUPABASE_PASSWORD", None)
os.environ["REDIS_ENABLED"] = "false"
# .env에 진짜 키가 있어도 테스트가 유료 API를 부르지 않게 한다.
os.environ["AI_DECISION_CREDENTIALS_FILE"] = os.environ["AI_DECISION_CREDENTIALS_B64"] = ""

from database import get_db  # noqa: E402
from models import (  # noqa: E402
    AiGuide,
    AiMonthlyUsage,
    Base,
    CityBusRoute,
    Notice,
    ScheduleType,
    ShuttleRoute,
    ShuttleStation,
    SubwaySchedule,
    User,
)
from models.notice import NoticeType  # noqa: E402
from models.shuttle import Schedule, ScheduleStop  # noqa: E402
from routers import admin_v2, ai, app_config, bus as bus_router  # noqa: E402
from services import ai_cache, ai_chat, ai_guard  # noqa: E402
from services.ai_app_check import (  # noqa: E402
    clear_app_check_jwks_cache,
    verify_app_check_token,
)
from services.ai_gemini import (  # noqa: E402
    GeminiFunctionCall,
    GeminiTurnResult,
    select_tool_declarations,
)
from services.ai_guides import load_active_guides, record_guide_miss  # noqa: E402
from services.ai_light import LIGHT_SYSTEM_INSTRUCTION, build_light_prompt  # noqa: E402
from services.ai_time_parser import (  # noqa: E402
    parse_korean_clock,
    parse_shuttle_constraints,
    resolve_korean_date,
)
from services.ai_local_lookup import (  # noqa: E402
    build_city_bus_local_lookup,
    build_taxi_lookup,
)
from services.ai_tools import (  # noqa: E402
    ToolExecutionResult,
    run_get_campus_guide,
    verify_answer_against_guides,
)
from services.app_settings import (  # noqa: E402
    clear_app_settings_cache,
    set_ai_app_check_mode,
    set_ai_daily_device_limit,
    set_ai_enabled,
    set_ai_monthly_budget_krw,
    set_weather_enabled,
)
from schemas.weather import (  # noqa: E402
    WeatherDay,
    WeatherForecastResponse,
    WeatherHour,
    WeatherNow,
)
from services.weather_kma import KST  # noqa: E402


def kst(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str).replace(tzinfo=KST)


class FakeGeminiClient:
    """테스트용 가짜 Gemini 3.1 Flash-Lite 클라이언트."""

    def __init__(self, turns: list[GeminiTurnResult]) -> None:
        self.turns = list(turns)
        self.calls: list[dict] = []
        self.model = "gemini-3.1-flash-lite-preview"

    async def generate(
        self, *, contents, tool_declarations, disable_tool_calling=False, system_instruction=None
    ):
        self.calls.append(
            {
                "contents": json.loads(json.dumps(contents)),
                "tools": [t["name"] for t in tool_declarations],
                "disable_tool_calling": disable_tool_calling,
                "system_instruction": system_instruction,
            }
        )
        if not self.turns:
            return GeminiTurnResult(
                text="답변이 준비되지 않았어요.",
                function_calls=[],
                raw_model_parts=[],
                input_tokens=100,
                cached_input_tokens=0,
                output_tokens=20,
                model=self.model,
            )
        return self.turns.pop(0)

    async def generate_stream(
        self, *, contents, tool_declarations, disable_tool_calling=False, system_instruction=None
    ):
        res = await self.generate(
            contents=contents,
            tool_declarations=tool_declarations,
            disable_tool_calling=disable_tool_calling,
            system_instruction=system_instruction,
        )
        if res.text:
            yield ("delta", res.text)
        yield ("result", res)


class TestAiServer(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

        clear_app_settings_cache()
        ai_guard.clear_memory_rate_limits()
        clear_app_check_jwks_cache()

        self._seed_data()

        self.app = FastAPI()
        self.app.include_router(app_config.router)
        self.app.include_router(ai.router)
        self.app.include_router(admin_v2.router)

        def override_db():
            session = self.SessionLocal()
            try:
                yield session
            finally:
                session.close()

        self.app.dependency_overrides[get_db] = override_db
        self.admin_user = User(id=1, email="admin@hoseo.edu", hashed_password="x", is_admin=True)
        self.app.dependency_overrides[admin_v2.get_admin_api_user] = lambda: self.admin_user
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        clear_app_settings_cache()
        ai_guard.clear_memory_rate_limits()
        clear_app_check_jwks_cache()

    def _seed_data(self) -> None:
        # 셔틀 기본 데이터 (아산캠퍼스 -> 천안아산역(KTX))
        self.db.add_all(
            [
                ScheduleType(schedule_type="Weekday", schedule_type_name="평일", is_activate=True),
                ScheduleType(schedule_type="Saturday", schedule_type_name="토요일", is_activate=True),
            ]
        )
        self.db.add_all(
            [
                ShuttleStation(id=1, name="아산캠퍼스 [출발]", latitude=36.7363, longitude=127.0745, is_active=True),
                ShuttleStation(id=7, name="천안아산역(KTX)", latitude=36.7944, longitude=127.1044, is_active=True),
                ShuttleStation(id=5, name="천안역", latitude=36.8099, longitude=127.1465, is_active=True),
            ]
        )
        self.db.add(ShuttleRoute(id=10, route_name="KTX 순환", direction="DOWN"))
        self.db.flush()

        for sched_id, stype, dep, arr in [
            (101, "Weekday", dt_time(8, 0), dt_time(8, 25)),
            (102, "Weekday", dt_time(14, 20), dt_time(14, 45)),
            (103, "Weekday", dt_time(14, 50), dt_time(15, 15)),
            (104, "Weekday", dt_time(16, 30), dt_time(16, 55)),
            (201, "Saturday", dt_time(9, 10), dt_time(9, 35)),
        ]:
            self.db.add(
                Schedule(
                    id=sched_id,
                    route_id=10,
                    schedule_type=stype,
                    start_time=dep,
                    end_time=arr,
                )
            )
            self.db.add_all(
                [
                    ScheduleStop(schedule_id=sched_id, station_id=1, stop_order=1, arrival_time=dep),
                    ScheduleStop(schedule_id=sched_id, station_id=7, stop_order=2, arrival_time=arr),
                ]
            )

        # 시내버스 정류장 정적 데이터 (천안 24_UP / 81_DOWN)
        self.db.add_all(
            [
                CityBusRoute(
                    route_key="24_UP",
                    sort_order=1,
                    origin="동우아파트",
                    terminus="각원사 회차지",
                    times=["16:10"],
                    stops_json={
                        "response": {
                            "body": {
                                "items": {
                                    "item": [
                                        {"nodenm": "동우아파트", "nodeord": 1},
                                        {"nodenm": "방죽안오거리", "nodeord": 19},
                                        {"nodenm": "종합터미널", "nodeord": 20},
                                        {"nodenm": "호서대(천안)", "nodeord": 24},
                                        {"nodenm": "각원사회차지", "nodeord": 30},
                                    ]
                                }
                            }
                        }
                    },
                ),
                CityBusRoute(
                    route_key="81_DOWN",
                    sort_order=2,
                    origin="각원사 회차지",
                    terminus="차암2통",
                    times=["16:30"],
                    stops_json={
                        "response": {
                            "body": {
                                "items": {
                                    "item": [
                                        {"nodenm": "각원사회차지", "nodeord": 1},
                                        {"nodenm": "호서대(천안)", "nodeord": 4},
                                        {"nodenm": "고속터미널", "nodeord": 9},
                                        {"nodenm": "에드워드", "nodeord": 28},
                                        {"nodenm": "차암2통", "nodeord": 30},
                                    ]
                                }
                            }
                        }
                    },
                ),
            ]
        )

        # 지하철 시간표
        self.db.add(
            SubwaySchedule(
                station_name="아산",
                day_type="평일",
                up_down_type="상행",
                train_no="K101",
                departure_time="15:05:00",
                arrival_station="청량리",
                is_express=False,
            )
        )

        # 공지사항
        self.db.add(
            Notice(
                id=1,
                title="동계 방학 셔틀 시간표 안내",
                content="방학 기간 동안 아산캠퍼스와 천안캠퍼스 셔틀 운행 시간이 일부 조정됩니다. 자세한 내용은 시간표 화면을 확인하세요.",
                notice_type=NoticeType.SHUTTLE,
                is_pinned=True,
                created_at=kst("2026-12-20T09:00:00"),
            )
        )
        self.db.commit()

    def test_korean_time_and_date_parser(self) -> None:
        monday = kst("2026-12-21T13:00:00")
        self.assertEqual(resolve_korean_date("토요일 셔틀", monday).date_str, "2026-12-26")
        self.assertEqual(resolve_korean_date("다음 주 수요일", monday).date_str, "2026-12-30")
        self.assertEqual(resolve_korean_date("모레 첫차", monday).date_str, "2026-12-23")

        walk = parse_shuttle_constraints("정류장까지 15분 걸리는데 다음 차 언제야?", monday)
        self.assertEqual(walk.after_time, "13:15")
        self.assertEqual(walk.intent, "next")

        class_end = parse_shuttle_constraints("2시 수업 75분짜리 끝나고 천안아산역 가는 차", monday)
        self.assertEqual(class_end.after_time, "15:15")

        arrive = parse_shuttle_constraints("2시 반 KTX 10분 전까지 도착하려면?", monday)
        self.assertEqual(arrive.intent, "arriveBy")
        self.assertEqual(arrive.arrive_by, "14:20")

        # 앞자리 0이 붙은 24시간 표기("05:16")는 새벽에도 오후(17:16)로 뒤집히지 않아야 한다.
        dawn = kst("2026-12-24T05:16:00")
        parsed_dawn = parse_korean_clock(dawn, "05:16", now=dawn, infer_campus_am_pm=True)
        self.assertIsNotNone(parsed_dawn)
        self.assertEqual((parsed_dawn.hour, parsed_dawn.minute), (5, 16))

        # "5시간 뒤에 수업 끝나는데", "다섯 시간 반 뒤에" 같은 시간 단위 상대 오프셋 계산
        five_hours = parse_shuttle_constraints("나 5시간 뒤에 수업 끝나는데 그 이후 셔틀 있어?", dawn)
        self.assertEqual(five_hours.after_time, "10:16")
        self.assertEqual(five_hours.offset_minutes, 300)

        korean_hours = parse_shuttle_constraints("다섯 시간 반 정도 뒤에 셔틀 있어?", dawn)
        self.assertEqual(korean_hours.after_time, "10:46")
        self.assertEqual(korean_hours.offset_minutes, 330)

    def test_schema_forbids_location_fields_for_lbs_compliance(self) -> None:
        # 위치 좌표 필드가 들어오면 422로 즉시 거부해야 한다.
        resp = self.client.post(
            "/api/ai/chat",
            json={
                "message": "천안역 다음 셔틀 알려줘",
                "campus": "아산",
                "location": {"latitude": 36.7944, "longitude": 127.1044},
            },
        )
        self.assertEqual(resp.status_code, 422)

        resp_lat = self.client.post(
            "/api/ai/chat",
            json={"message": "셔틀", "latitude": 36.7, "longitude": 127.1},
        )
        self.assertEqual(resp_lat.status_code, 422)

    def test_guardrails_disabled_budget_and_rate_limit(self) -> None:
        # 1) 기본 비활성 상태 -> 503 ai_disabled
        resp = self.client.post("/api/ai/chat", json={"message": "안녕"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["detail"]["code"], "ai_disabled")
        self.assertEqual(resp.json()["detail"]["fallback_hint"], "on_device")

        # app-config에 ai_enabled 노출 확인
        cfg = self.client.get("/api/app-config").json()
        self.assertFalse(cfg["ai_enabled"])

        # 관리자 설정으로 활성화 + app_check=off
        set_ai_enabled(self.db, True, admin_id=1)
        set_ai_app_check_mode(self.db, "off", admin_id=1)
        set_ai_monthly_budget_krw(self.db, 12000, admin_id=1)

        cfg2 = self.client.get("/api/app-config").json()
        self.assertTrue(cfg2["ai_enabled"])

        # 2) 월간 예산 초과 -> 429 monthly_budget_exceeded + fallback_hint=on_device
        ym = ai_guard.current_year_month()
        self.db.add(AiMonthlyUsage(year_month=ym, estimated_cost_krw=12000, request_count=100))
        self.db.commit()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            resp_budget = self.client.post("/api/ai/chat", json={"message": "안녕"})
        self.assertEqual(resp_budget.status_code, 429)
        self.assertEqual(resp_budget.json()["detail"]["code"], "monthly_budget_exceeded")
        self.assertEqual(resp_budget.json()["detail"]["fallback_hint"], "on_device")

        # 예산 여유 회복 후 일일 기기 제한(2회) 테스트
        self.db.query(AiMonthlyUsage).delete()
        self.db.commit()
        set_ai_daily_device_limit(self.db, 2, admin_id=1)

        fake_turn = GeminiTurnResult(
            text="안녕하세요!",
            function_calls=[],
            raw_model_parts=[{"text": "안녕하세요!"}],
            input_tokens=120,
            cached_input_tokens=0,
            output_tokens=15,
            model="gemini-3.1-flash-lite-preview",
        )
        # 일일 한도 조회 API가 사용 전 2/2를 반환하고 호출마다 정확히 차감된다.
        q0 = self.client.get("/api/ai/quota", headers={"X-Install-Id": "dev-1"})
        self.assertEqual(q0.status_code, 200)
        self.assertEqual(q0.json(), {"daily_limit": 2, "daily_used": 0, "daily_remaining": 2})

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch("services.ai_chat.GeminiRestClient", side_effect=lambda: FakeGeminiClient([fake_turn])),
        ):
            r1 = self.client.post("/api/ai/chat", json={"message": "안녕", "install_id": "dev-1"})
            r2 = self.client.post("/api/ai/chat", json={"message": "반가워", "install_id": "dev-1"})
            r3 = self.client.post("/api/ai/chat", json={"message": "세 번째", "install_id": "dev-1"})

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["quota"], {"daily_limit": 2, "daily_used": 1, "daily_remaining": 1})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["quota"], {"daily_limit": 2, "daily_used": 2, "daily_remaining": 0})
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.json()["detail"]["code"], "daily_limit_exceeded")

        q_after = self.client.get("/api/ai/quota", headers={"X-Install-Id": "dev-1"})
        self.assertEqual(q_after.status_code, 200)
        self.assertEqual(q_after.json(), {"daily_limit": 2, "daily_used": 2, "daily_remaining": 0})

        # 한도 초과 상태에서 거부된 요청은 카운터를 늘리지 않아야 하므로,
        # 이후 한도를 5회로 올렸을 때 3회가 남아야 한다.
        set_ai_daily_device_limit(self.db, 5, admin_id=1)
        q_raised = self.client.get("/api/ai/quota", headers={"X-Install-Id": "dev-1"})
        self.assertEqual(q_raised.status_code, 200)
        self.assertEqual(q_raised.json(), {"daily_limit": 5, "daily_used": 2, "daily_remaining": 3})

    def test_firebase_app_check_verification_modes(self) -> None:
        # 테스트용 RSA 키쌍 및 JWKS 생성
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
        public_jwk["kid"] = "test-kid-1"
        jwks = {"keys": [public_jwk]}
        proj = "1234567890"
        now_ts = int(time.time())

        valid_token = jwt.encode(
            {
                "iss": f"https://firebaseappcheck.googleapis.com/{proj}",
                "aud": f"projects/{proj}",
                "sub": "1:1234567890:ios:abcdef",
                "iat": now_ts - 10,
                "exp": now_ts + 300,
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "test-kid-1"},
        )
        expired_token = jwt.encode(
            {
                "iss": f"https://firebaseappcheck.googleapis.com/{proj}",
                "aud": f"projects/{proj}",
                "sub": "1:1234567890:ios:abcdef",
                "iat": now_ts - 600,
                "exp": now_ts - 10,
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "test-kid-1"},
        )

        # enforce 모드: 누락/만료 차단, 유효 토큰 통과
        res_missing = asyncio.run(
            verify_app_check_token(None, mode="enforce", project_number=proj, jwks_override=jwks)
        )
        self.assertFalse(res_missing.ok)

        res_expired = asyncio.run(
            verify_app_check_token(expired_token, mode="enforce", project_number=proj, jwks_override=jwks)
        )
        self.assertFalse(res_expired.ok)

        res_ok = asyncio.run(
            verify_app_check_token(valid_token, mode="enforce", project_number=proj, jwks_override=jwks)
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.app_id, "1:1234567890:ios:abcdef")

        # monitor 모드: 누락되어도 통과
        res_monitor = asyncio.run(
            verify_app_check_token(None, mode="monitor", project_number=proj, jwks_override=jwks)
        )
        self.assertTrue(res_monitor.ok)

    def test_shuttle_agent_loop_grounding_verifier_and_usage_recording(self) -> None:
        set_ai_enabled(self.db, True, admin_id=1)
        set_ai_app_check_mode(self.db, "off", admin_id=1)

        # 고정 도구 스키마 주입 확인: 프리픽스 캐싱 및 누락 방지를 위해 항상 5개 도구를 주입한다.
        single_tools = select_tool_declarations("천안아산역 가는 다음 셔틀 알려줘", has_history=False)
        self.assertEqual(len(single_tools), 8)
        multi_tools = select_tool_declarations("천안아산역 가는 제일 빠른 방법 알려줘", has_history=False)
        self.assertEqual(len(multi_tools), 8)

        fake_client = FakeGeminiClient(
            [
                GeminiTurnResult(
                    text="",
                    function_calls=[
                        GeminiFunctionCall(
                            name="get_shuttle",
                            args={"origin": "아캠", "destination": "KTX역"},
                        )
                    ],
                    raw_model_parts=[
                        {"functionCall": {"name": "get_shuttle", "args": {"origin": "아캠", "destination": "KTX역"}}}
                    ],
                    input_tokens=450,
                    cached_input_tokens=0,
                    output_tokens=28,
                    model="gemini-3.1-flash-lite-preview",
                ),
                # 일부러 카드(14:20)에 없는 환각 시각(14:05)을 출력 -> 교차 검증기가 14:20으로 교정해야 함
                GeminiTurnResult(
                    text="다음 셔틀은 14:05에 출발해요.",
                    function_calls=[],
                    raw_model_parts=[{"text": "다음 셔틀은 14:05에 출발해요."}],
                    input_tokens=720,
                    cached_input_tokens=400,
                    output_tokens=32,
                    model="gemini-3.1-flash-lite-preview",
                ),
            ]
        )

        fixed_now = kst("2026-12-21T13:00:00")
        with patch.dict(os.environ, {"AI_DEBUG_TELEMETRY": "true"}):
            res = asyncio.run(
                ai_chat.run_ai_chat_turn(
                    db=self.db,
                    req=ai.AiChatRequest(
                        message="3시까지 천안아산역 도착하려면 몇 시 셔틀 타야 돼?",
                        campus="아산",
                        include_debug=True,
                    ),
                    gemini_client=fake_client,
                    now=fixed_now,
                )
            )

        # 3시(15:00) 이전 도착 가능한 가장 늦은 출발편: 14:20 (14:45 도착)
        self.assertEqual(len(res.cards), 1)
        self.assertEqual(res.cards[0]["type"], "shuttle_journey")
        self.assertEqual(res.cards[0]["journeys"][0]["departureTime"], "14:20")
        self.assertEqual(res.cards[0]["journeys"][0]["arrivalTime"], "14:45")
        # 환각 14:05가 14:20으로 교정됨
        self.assertIn("14:20", res.text)
        self.assertNotIn("14:05", res.text)
        # 2왕복 토큰 합산 검증 (450+720=1170, out 28+32=60)
        self.assertEqual(res.usage.input_tokens, 1170)
        self.assertEqual(res.usage.cached_input_tokens, 400)
        self.assertEqual(res.usage.output_tokens, 60)
        self.assertFalse(res.usage.cache_hit)

        # DB 월간 사용량 누적 확인
        usage_resp = self.client.get("/api/admin-v2/ai/usage", params={"year_month": "2026-12"})
        self.assertEqual(usage_resp.status_code, 200)
        usage_json = usage_resp.json()
        self.assertEqual(usage_json["request_count"], 1)
        self.assertEqual(usage_json["input_tokens"], 1170)
        self.assertEqual(usage_json["output_tokens"], 60)

    def test_city_bus_live_location_uses_asked_stop_not_terminus(self) -> None:
        fixed_now = kst("2026-12-21T16:20:00")
        fake_live = {
            "24_UP": [
                {"nodenm": "방죽안오거리", "nodeord": 19},  # 종합터미널(20) 1정거장 전 -> 포함
                {"nodenm": "호서대(천안)", "nodeord": 24},   # 이미 지남 -> 제외
            ],
            "81_DOWN": [
                {"nodenm": "에드워드", "nodeord": 28},       # 호서대(천안)(4) 이미 지남 -> 제외
            ],
        }
        fake_client = FakeGeminiClient(
            [
                GeminiTurnResult(
                    text="",
                    function_calls=[
                        GeminiFunctionCall(
                            name="get_city_bus",
                            args={"campus": "천안", "destination": "천안터미널"},
                        )
                    ],
                    raw_model_parts=[
                        {"functionCall": {"name": "get_city_bus", "args": {"campus": "천안", "destination": "천안터미널"}}}
                    ],
                    input_tokens=400,
                    cached_input_tokens=0,
                    output_tokens=20,
                    model="gemini-3.1-flash-lite-preview",
                ),
                GeminiTurnResult(
                    text="지금 24번 버스가 방죽안오거리(종합터미널까지 1정거장 전)에 있어요.",
                    function_calls=[],
                    raw_model_parts=[{"text": "지금 24번 버스가 방죽안오거리(종합터미널까지 1정거장 전)에 있어요."}],
                    input_tokens=600,
                    cached_input_tokens=0,
                    output_tokens=30,
                    model="gemini-3.1-flash-lite-preview",
                ),
            ]
        )

        async def noop_ensure(_routes):
            return None

        with (
            patch.object(bus_router, "ensure_unchecked_route_data", side_effect=noop_ensure),
            patch.object(bus_router, "get_latest_bus_data", side_effect=lambda k: fake_live.get(k, [])),
            patch.object(bus_router, "read_current_timetable", return_value={"24_UP": {"종점": "각원사 회차지"}}),
        ):
            res = asyncio.run(
                ai_chat.run_ai_chat_turn(
                    db=self.db,
                    req=ai.AiChatRequest(message="천안터미널 시내버스 위치좀", campus="천안"),
                    gemini_client=fake_client,
                    now=fixed_now,
                )
            )

        self.assertEqual(len(res.cards), 1)
        card = res.cards[0]
        self.assertEqual(card["type"], "city_bus")
        self.assertTrue(card["locationMode"])
        self.assertEqual(card["referenceStopName"], "종합터미널")
        self.assertEqual(len(card["livePositions"]), 1)
        self.assertEqual(card["livePositions"][0]["routeName"], "24")
        self.assertEqual(card["livePositions"][0]["stopsUntilTarget"], 1)

    def test_subway_mapping_and_weather_public_cache_hit(self) -> None:
        set_weather_enabled(self.db, True, admin_id=1)
        fixed_now = kst("2026-12-21T14:00:00")

        # 1) 지하철: 천안아산역 -> 아산역 매핑
        sub_client = FakeGeminiClient(
            [
                GeminiTurnResult(
                    text="",
                    function_calls=[GeminiFunctionCall(name="get_subway", args={"stationName": "천안아산역"})],
                    raw_model_parts=[{"functionCall": {"name": "get_subway", "args": {"stationName": "천안아산역"}}}],
                    input_tokens=300,
                    cached_input_tokens=0,
                    output_tokens=15,
                    model="gemini-3.1-flash-lite-preview",
                ),
                GeminiTurnResult(
                    text="아산역 1호선 상행 다음 열차는 15:05 청량리행이에요.",
                    function_calls=[],
                    raw_model_parts=[{"text": "아산역 1호선 상행 다음 열차는 15:05 청량리행이에요."}],
                    input_tokens=450,
                    cached_input_tokens=0,
                    output_tokens=25,
                    model="gemini-3.1-flash-lite-preview",
                ),
            ]
        )
        sub_res = asyncio.run(
            ai_chat.run_ai_chat_turn(
                db=self.db,
                req=ai.AiChatRequest(message="천안아산역 1호선 시간표", campus="아산"),
                gemini_client=sub_client,
                now=fixed_now,
            )
        )
        self.assertEqual(sub_res.cards[0]["type"], "subway")
        self.assertEqual(sub_res.cards[0]["stationName"], "아산")

        # 2) 날씨 공용 캐시 테스트 (메모리 캐시 모킹)
        mem_cache: dict[str, dict] = {}
        fake_forecast = WeatherForecastResponse(
            campus="asan",
            enabled=True,
            available=True,
            source="kma",
            current=WeatherNow(
                temperature=4,
                condition="clear",
                is_day=True,
                humidity=45,
                wind_speed=2.1,
            ),
            hourly=[
                WeatherHour(
                    time=fixed_now + timedelta(hours=1),
                    temperature=5,
                    condition="clear",
                    is_day=True,
                    precipitation_probability=10,
                )
            ],
            daily=[
                WeatherDay(
                    date=date(2026, 12, 21),
                    min_temperature=-1,
                    max_temperature=7,
                    am_condition="clear",
                    pm_condition="clear",
                    am_precipitation_probability=10,
                    pm_precipitation_probability=10,
                )
            ],
        )
        weather_client = FakeGeminiClient(
            [
                GeminiTurnResult(
                    text="",
                    function_calls=[GeminiFunctionCall(name="get_weather", args={"campus": "아산"})],
                    raw_model_parts=[{"functionCall": {"name": "get_weather", "args": {"campus": "아산"}}}],
                    input_tokens=300,
                    cached_input_tokens=0,
                    output_tokens=15,
                    model="gemini-3.1-flash-lite-preview",
                ),
                GeminiTurnResult(
                    text="아산캠퍼스는 현재 맑고 4도예요.",
                    function_calls=[],
                    raw_model_parts=[{"text": "아산캠퍼스는 현재 맑고 4도예요."}],
                    input_tokens=500,
                    cached_input_tokens=0,
                    output_tokens=20,
                    model="gemini-3.1-flash-lite-preview",
                ),
            ]
        )

        with (
            patch("services.ai_tools.build_forecast_view", return_value=fake_forecast),
            patch.object(ai_cache, "get_cache", side_effect=lambda k: mem_cache.get(k)),
            patch.object(ai_cache, "set_cache", side_effect=lambda k, v, expire=None: mem_cache.__setitem__(k, v)),
        ):
            w1 = asyncio.run(
                ai_chat.run_ai_chat_turn(
                    db=self.db,
                    req=ai.AiChatRequest(message="오늘 아산캠퍼스 날씨 어때?", campus="아산"),
                    gemini_client=weather_client,
                    now=fixed_now,
                )
            )
            w2 = asyncio.run(
                ai_chat.run_ai_chat_turn(
                    db=self.db,
                    req=ai.AiChatRequest(message="아산캠퍼스 오늘 날씨 알려줘", campus="아산"),
                    gemini_client=weather_client,
                    now=fixed_now,
                )
            )

        self.assertFalse(w1.usage.cache_hit)
        self.assertEqual(len(weather_client.calls), 2)
        # 2회차는 캐시 적중 -> Gemini 추가 호출 0회, 비용 0원!
        self.assertTrue(w2.usage.cache_hit)
        self.assertEqual(w2.usage.estimated_cost_krw, 0.0)
        self.assertEqual(len(weather_client.calls), 2)
        self.assertEqual(w2.text, "아산캠퍼스는 현재 맑고 4도예요.")

    def test_admin_ai_settings_update_roundtrip(self) -> None:
        resp = self.client.put(
            "/api/admin-v2/app-settings",
            json={
                "ai_enabled": True,
                "ai_monthly_budget_krw": 11000,
                "ai_daily_device_limit": 40,
                "ai_app_check_mode": "enforce",
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ai_enabled"])
        self.assertEqual(data["ai_monthly_budget_krw"], 11000)
        self.assertEqual(data["ai_daily_device_limit"], 40)
        self.assertEqual(data["ai_app_check_mode"], "enforce")

    def test_sse_stream_endpoint_emits_steps_card_deltas_and_done(self) -> None:
        set_ai_enabled(self.db, True, admin_id=1)
        set_ai_app_check_mode(self.db, "off", admin_id=1)
        set_ai_daily_device_limit(self.db, 10, admin_id=1)

        fake_client = FakeGeminiClient(
            [
                GeminiTurnResult(
                    text="",
                    function_calls=[
                        GeminiFunctionCall(
                            name="get_shuttle",
                            args={"origin": "아캠", "destination": "KTX역"},
                        )
                    ],
                    raw_model_parts=[
                        {"functionCall": {"name": "get_shuttle", "args": {"origin": "아캠", "destination": "KTX역"}}}
                    ],
                    input_tokens=400,
                    cached_input_tokens=0,
                    output_tokens=20,
                    model="gemini-3.1-flash-lite",
                ),
                GeminiTurnResult(
                    text="다음 셔틀은 14:20에 출발해요.",
                    function_calls=[],
                    raw_model_parts=[{"text": "다음 셔틀은 14:20에 출발해요."}],
                    input_tokens=600,
                    cached_input_tokens=0,
                    output_tokens=30,
                    model="gemini-3.1-flash-lite",
                ),
            ]
        )

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return kst("2026-12-24T14:00:00").astimezone(tz) if tz else kst("2026-12-24T14:00:00")

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch("services.ai_chat.datetime", _FixedDatetime),
            patch("services.ai_chat.GeminiRestClient", return_value=fake_client),
        ):
            resp = self.client.post(
                "/api/ai/chat/stream",
                json={"message": "천안아산역 다음 셔틀", "campus": "아산", "install_id": "dev-sse"},
            )

        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers.get("content-type", ""))
        body = resp.text
        self.assertIn("event: step", body)
        self.assertIn('"status": "running"', body)
        self.assertIn('"status": "done"', body)
        self.assertIn("event: card", body)
        self.assertIn("event: delta", body)
        self.assertIn("event: done", body)
        self.assertIn('"daily_remaining": 9', body)

    @staticmethod
    def _tool_turn(name: str, args: dict, more: bool = False) -> GeminiTurnResult:
        args = {**args, "needsMore": more}
        return GeminiTurnResult(
            text="",
            function_calls=[GeminiFunctionCall(name=name, args=args)],
            raw_model_parts=[{"functionCall": {"name": name, "args": args}}],
            input_tokens=600,
            cached_input_tokens=0,
            output_tokens=20,
            model="gemini-3.1-flash-lite",
        )

    @staticmethod
    def _text_turn(text: str) -> GeminiTurnResult:
        return GeminiTurnResult(
            text=text,
            function_calls=[],
            raw_model_parts=[{"text": text}],
            input_tokens=150,
            cached_input_tokens=0,
            output_tokens=30,
            model="gemini-3.1-flash-lite",
        )

    def _run_turn(self, message: str, turns: list[GeminiTurnResult], history: list[dict] | None = None):
        client = FakeGeminiClient(turns)
        res = asyncio.run(
            ai_chat.run_ai_chat_turn(
                db=self.db,
                req=ai.AiChatRequest(message=message, campus="아산", history=history or []),
                gemini_client=client,
                now=kst("2026-12-21T13:00:00"),
            )
        )
        return res, client.calls

    def _run_stream(
        self,
        message: str,
        turns: list[GeminiTurnResult],
        *,
        allow_local_lookup: bool = False,
        allow_taxi_lookup: bool = False,
    ):
        client = FakeGeminiClient(turns)

        async def collect():
            return [
                event
                async for event in ai_chat.stream_ai_chat_turn(
                    db=self.db,
                    req=ai.AiChatRequest(message=message, campus="아산"),
                    gemini_client=client,
                    now=kst("2026-12-21T13:00:00"),
                    allow_local_lookup=allow_local_lookup,
                    allow_taxi_lookup=allow_taxi_lookup,
                )
            ]

        return asyncio.run(collect()), client.calls

    def test_current_location_city_bus_is_handed_to_app_without_answer(self) -> None:
        def ask(message: str, args: dict, *, tool: str = "get_city_bus", allow: bool = True, more: bool = False):
            with patch.object(
                ai_chat, "_execute_tool", new=AsyncMock(return_value=ToolExecutionResult(payload={}))
            ):
                events, calls = self._run_stream(
                    message,
                    [self._tool_turn(tool, args, more), self._text_turn("확인했어요.")],
                    allow_local_lookup=allow,
                )
            lookup = next((data for name, data in events if name == "local_lookup"), None)
            return lookup, events, calls

        lookup, events, calls = ask("24번 언제 와?", {"useCurrentLocation": True, "campus": "천안"})
        self.assertEqual(lookup, {"tool": "get_city_bus", "args": {"campus": "천안", "route": "24"}})
        # 답변용 2차 호출 없이 끝나고, 첫 호출 사용량은 정산된다.
        self.assertEqual(len(calls), 1)
        self.assertEqual([name for name, _ in events], ["step", "step", "local_lookup", "done"])
        self.assertEqual(events[-1][1]["text"], "")
        self.assertEqual(events[-1][1]["usage"]["input_tokens"], 600)

        # 출발지 칸에 "여기"를 적어도 현재 위치로 보고, 이전 대화의 노선은 인자에서 읽는다.
        self.assertEqual(
            ask("여기서 아캠 가는 버스", {"origin": "여기", "destination": "아산캠퍼스"})[0]["args"],
            {"destination": "아산캠퍼스"},
        )
        self.assertEqual(
            ask("지금은 어디야?", {"useCurrentLocation": True, "route": "순환5"})[0]["args"],
            {"route": "순환5"},
        )

        self.assertEqual(
            ask("학교 가는 버스 언제 와?", {"useCurrentLocation": True, "destination": "아산캠퍼스"})[0]["args"],
            {"destination": "학교"},
        )

        # 앞 답변에 나온 노선으로 좁히지 않고, 노선마다 나눠 부른 호출은 하나로 합친다.
        compare = "아니 그래서 가장 빨리 출발하는게 뭔데"
        station = {"useCurrentLocation": True, "destination": "천안아산역"}
        self.assertEqual(
            ask(compare, {**station, "route": "1000"})[0]["args"], {"destination": "천안아산역"}
        )

        def merge(message: str, *args: dict) -> dict | None:
            return build_city_bus_local_lookup(
                message=message,
                function_calls=[GeminiFunctionCall(name="get_city_bus", args={"needsMore": False, **a}) for a in args],
                now=datetime(2026, 12, 26, 10, 30, tzinfo=KST),
            )

        both = ({**station, "route": "1000"}, {**station, "route": "순환5"})
        for message in (compare, "그럼 둘 다 언제 와?"):
            self.assertEqual(merge(message, *both)["args"], {"destination": "천안아산역"})
        self.assertEqual(merge("24번이랑 81번 언제 와?", {"useCurrentLocation": True})["args"], {})
        self.assertIsNone(merge("버스 언제 와?", station, {**station, "destination": "천안역"}))
        self.assertIsNone(merge("버스 언제 와?", station, {"origin": "천안역"}))

        # 출발지를 말했거나, 기점 시간표·다른 도구가 필요한 질문은 서버가 그대로 답한다.
        for message, args in (
            ("천안역에서 24번 언제 와?", {"useCurrentLocation": True, "origin": "천안역"}),
            ("학교에서 천안아산역 가는 버스", {"useCurrentLocation": True, "destination": "천안아산역"}),
            ("24번 막차 몇 시야?", {"useCurrentLocation": True}),
            ("내일 24번 시간표", {"useCurrentLocation": True}),
            ("시내버스 알려줘", {}),
        ):
            with self.subTest(message=message):
                self.assertIsNone(ask(message, args)[0])
        self.assertIsNone(ask("버스 놓치면 셔틀 탈 수 있어?", {"useCurrentLocation": True}, more=True)[0])
        self.assertIsNone(ask("셔틀 언제 와?", {"useCurrentLocation": True}, tool="get_shuttle")[0])
        # 신호를 모르는 앱에는 보내지 않는다.
        self.assertIsNone(ask("24번 언제 와?", {"useCurrentLocation": True}, allow=False)[0])

    def test_current_location_argument_is_offered_only_to_supporting_apps(self) -> None:
        def bus_properties(**kwargs) -> dict:
            tools = select_tool_declarations("24번 언제 와?", has_history=False, **kwargs)
            return next(t for t in tools if t["name"] == "get_city_bus")["parameters"]["properties"]

        self.assertIn("useCurrentLocation", bus_properties(allow_current_location=True))
        self.assertNotIn("useCurrentLocation", bus_properties())

        seen: list[tuple[bool, bool]] = []

        async def fake_stream(**kwargs):
            seen.append((kwargs["allow_local_lookup"], kwargs["allow_taxi_lookup"]))
            yield ("done", {"text": ""})

        with patch.object(ai, "stream_ai_chat_turn", fake_stream), patch.object(
            ai, "check_ai_access", new=AsyncMock()
        ):
            for headers in ({"X-AI-Local-Lookup": "2"}, {"X-AI-Local-Lookup": "1"}, {}):
                self.client.post(
                    "/api/ai/chat/stream", json={"message": "24번 언제 와?"}, headers=headers
                )
        self.assertEqual(seen, [(True, True), (True, False), (False, False)])

    def test_taxi_party_question_is_handed_to_app(self) -> None:
        args = {"departure": "아산캠퍼스", "destination": "천안아산역", "time": "18:00"}
        lookup = {
            "tool": "find_taxi_party",
            "args": {
                "departure": "아산캠퍼스",
                "destination": "천안아산역",
                "date": "2026-12-21",
                "time": "18:00",
            },
        }

        def ask(calls: list[GeminiFunctionCall], *, enabled: bool = True, allow: bool = True):
            turn = GeminiTurnResult(
                text="",
                function_calls=calls,
                raw_model_parts=[],
                input_tokens=600,
                cached_input_tokens=0,
                output_tokens=20,
                model="fake",
            )
            with patch.object(ai_chat, "is_taxi_enabled", return_value=enabled):
                return self._run_stream(
                    "6시에 천안아산역 택시팟 있어?",
                    [turn, self._text_turn("18시 이후 셔틀은 없어요.")],
                    allow_taxi_lookup=allow,
                )

        taxi = GeminiFunctionCall(name="find_taxi_party", args=args)
        events, calls = ask([taxi])
        self.assertEqual([name for name, _ in events], ["step", "step", "local_lookup", "done"])
        self.assertEqual(next(data for name, data in events if name == "local_lookup"), lookup)
        self.assertEqual(events[-1][1]["text"], "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tools"][-2:], ["find_taxi_party", "ask_user"])

        # 다른 정보도 함께 물으면 그 답은 서버가 만들고 택시팟 조건만 따로 넘긴다.
        with patch.object(ai_chat, "_execute_tool", wraps=ai_chat._execute_tool) as execute:
            events, calls = ask([GeminiFunctionCall(name="get_shuttle", args={"afterTime": "18:00"}), taxi])
        self.assertEqual(execute.call_args_list[0].kwargs["args"], {"afterTime": "18:00"})
        self.assertIn(("local_lookup", lookup), events)
        self.assertEqual(events[-1][1]["text"], "18시 이후 셔틀은 없어요.")
        self.assertEqual(len(calls), 2)

        # 운영을 껐거나 지원하지 않는 앱에는 도구 자체를 주지 않는다.
        for options in ({"enabled": False}, {"allow": False}):
            events, calls = ask([taxi], **options)
            self.assertNotIn("find_taxi_party", calls[0]["tools"])
            self.assertNotIn("local_lookup", [name for name, _ in events])

    def test_transport_conditions_are_required_and_empty_values_are_dropped(self) -> None:
        tools = {t["name"]: t for t in select_tool_declarations("", has_history=False)}
        self.assertEqual(
            tools["get_shuttle"]["parameters"]["required"], ["origin", "destination", "afterTime", "needsMore"]
        )
        self.assertEqual(tools["get_subway"]["parameters"]["required"], ["direction", "date", "afterTime", "needsMore"])
        self.assertTrue(all("needsMore" in t["parameters"]["required"] for n, t in tools.items() if n != "ask_user"))

        now = kst("2026-12-21T13:00:00")
        for args, expected in (
            ({"afterTime": "none", "beforeTime": "None", "arriveBy": ""}, {}),
            ({"afterTime": "13:00"}, {}),
            ({"afterTime": "00:00", "date": "2026-12-22"}, {"date": "2026-12-22"}),
            ({"afterTime": "13:00", "date": "2026-12-21"}, {"date": "2026-12-21"}),
            ({"afterTime": "13:00", "date": "2026-12-22"}, {"afterTime": "13:00", "date": "2026-12-22"}),
            ({"afterTime": "12:00", "beforeTime": "14:00"}, {"afterTime": "12:00", "beforeTime": "14:00"}),
            ({"origin": "none", "destination": "아산역"}, {"destination": "아산역"}),
            ({"needsMore": False, "destination": "아산역"}, {"destination": "아산역"}),
        ):
            with self.subTest(args=args):
                self.assertEqual(ai_chat._drop_empty_args(args, now), expected)

    def test_question_kinds_are_counted_without_question_text(self) -> None:
        from schemas.ai import AiChatRequest
        from services import ai_question_stats as stats

        now = kst("2026-12-22T14:00:00")
        for calls, expected in (
            ([], "no_tool"),
            ([("get_shuttle", {}), ("get_subway", {})], "multiple"),
            ([("get_weather", {"campus": "아산", "date": "2026-12-22"})], "weather_now"),
            ([("get_weather", {"date": "2026-12-23"})], "weather_other"),
            ([("get_weather", {"time": "18:00"})], "weather_other"),
            ([("get_notices", {"limit": 3})], "notices_latest"),
            ([("get_notices", {"keyword": "홍길동"})], "notices_search"),
            ([("get_campus_guide", {"topic": "shuttle_fare", "query": "셔틀 요금"})], "guide:shuttle_fare"),
            # 모델이 정해 둔 이름이 아닌 값을 써도 그대로 남기지 않는다.
            ([("get_campus_guide", {"topic": "010-1234-5678"})], "guide:other"),
            ([("홍길동", {})], "unknown"),
        ):
            with self.subTest(expected=expected, calls=calls):
                self.assertEqual(stats.question_kind(calls, now), expected)

        async def stream(message: str, turns: list, **kwargs) -> None:
            async for _ in ai_chat.stream_ai_chat_turn(
                db=self.db,
                req=AiChatRequest(message=message, campus="아산", **kwargs),
                gemini_client=FakeGeminiClient(turns),
                now=now,
            ):
                pass

        history = [{"role": "user", "text": "안녕"}, {"role": "assistant", "text": "안녕하세요"}]
        with patch("services.ai_question_stats.increment_counter") as count:
            self._run_turn("고마워", [self._text_turn("천만에요!")])
            asyncio.run(stream("고마워", [self._text_turn("천만에요!")], history=history))
            shuttle = {"origin": "아산캠퍼스", "destination": "천안아산역", "afterTime": "none"}
            asyncio.run(stream("홍길동 셔틀", [self._tool_turn("get_shuttle", shuttle), self._text_turn("네")]))
            with patch("services.ai_chat.get_cached_ai_response", return_value={"text": "맑아요", "cards": []}):
                asyncio.run(stream("오늘 날씨", []))
        self.assertEqual(
            [c.args[1] for c in count.call_args_list],
            ["first|no_tool", "follow_up|no_tool", "first|get_shuttle", "first|cached"],
        )
        self.assertNotIn("홍길동", str(count.call_args_list))
        self.assertEqual({c.args[0][:-7] for c in count.call_args_list}, {"ai:question-kinds:"})

        text = stats.format_question_kinds({"first|get_shuttle": 3, "first|weather_now": 1})
        self.assertIn("첫 질문 4건\n  get_shuttle: 3건 (75%)\n  weather_now: 1건 (25%)", text)
        self.assertIn("이어진 질문 0건", text)

    def test_tool_calls_must_follow_schema(self) -> None:
        import httpx

        from services import ai_gemini

        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(400, text="stop")

        real_client = httpx.AsyncClient
        client = ai_gemini.GeminiRestClient(api_key="test", provider="gemini", api_base="http://gemini.test")

        async def call(**kwargs) -> None:
            with self.assertRaises(ai_gemini.GeminiClientError):
                await client.generate(contents=[], **kwargs)
            with self.assertRaises(ai_gemini.GeminiClientError):
                async for _ in client.generate_stream(contents=[], **kwargs):
                    pass

        tools = select_tool_declarations("", has_history=False)
        with patch.object(
            ai_gemini.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
        ):
            asyncio.run(call(tool_declarations=tools))
            asyncio.run(call(tool_declarations=tools, disable_tool_calling=True))
            asyncio.run(call(tool_declarations=[]))
        modes = [b.get("toolConfig", {}).get("functionCallingConfig", {}).get("mode") for b in bodies]
        self.assertEqual(modes, ["VALIDATED", "VALIDATED", "NONE", "NONE", None, None])

    def test_tomorrow_subway_does_not_start_from_now(self) -> None:
        self.db.add_all(
            SubwaySchedule(
                station_name="천안", day_type="평일", up_down_type="상행",
                departure_time=f"{hour:02d}:05:00", arrival_station="광운대", is_express=False,
            )
            for hour in (6, 12, 14, 15, 16)
        )
        self.db.commit()

        def trains(message: str, **args) -> tuple[list[str], dict]:
            res = asyncio.run(
                ai_chat._execute_tool(
                    db=self.db, tool_name="get_subway", args={"stationName": "천안", "direction": "상행", **args},
                    default_campus="천안", user_message=message, now=kst("2026-12-21T13:00:00"),
                )
            )
            return [t["departureTime"] for t in res.payload["upcomingByDirection"]["상행"]], res.payload

        times, payload = trains("내일 천안역 상행 지하철")
        self.assertEqual(times, ["06:05", "12:05", "14:05"])
        self.assertEqual(payload["date"], "2026-12-22(화)")
        self.assertTrue(payload["moreTrainsLater"])
        self.assertEqual(trains("내일 2시쯤 천안역 상행 지하철", afterTime="13:30")[0], ["14:05", "15:05", "16:05"])
        # 날짜를 다시 말하지 않은 이어지는 질문은 모델이 넘긴 날짜의 시간표를 쓴다.
        times, payload = trains("그거 말고 오후는?", date="2026-12-22", dayType="주말", afterTime="15:00")
        self.assertEqual((times, payload["dayType"], payload["date"]), (["15:05", "16:05"], "평일", "2026-12-22(화)"))
        # 질문에서 말한 날짜가 모델이 넘긴 날짜보다 먼저다.
        self.assertEqual(trains("내일 천안역 상행 지하철", date="2026-12-23")[1]["date"], "2026-12-22(화)")
        # 오늘이면 앞선 시각을 넘겨도 이미 떠난 열차는 빼고, 다른 날이면 그대로 쓴다.
        times, payload = trains("오늘 오후 천안역 상행 지하철", afterTime="12:00")
        self.assertEqual(times, ["14:05", "15:05", "16:05"])
        self.assertNotIn("afterTime", payload)
        self.assertEqual(trains("내일 오후 천안역 상행 지하철", afterTime="12:00")[0], ["12:05", "14:05", "15:05"])
        times, payload = trains("천안역 상행 지하철")
        self.assertEqual(times, ["14:05", "15:05", "16:05"])
        self.assertNotIn("moreTrainsLater", payload)

    def test_taxi_lookup_reads_time_from_message(self) -> None:
        def times(message: str, now: str = "2026-12-21T13:00:00", **args) -> dict:
            lookup = build_taxi_lookup(
                message=message,
                function_calls=[GeminiFunctionCall(name="find_taxi_party", args=args)],
                now=kst(now),
            )
            return lookup["args"]

        today, tomorrow = "2026-12-21", "2026-12-22"
        for message, args, expected in (
            # 모델이 오전으로 잘못 적어도 질문에서 다시 읽는다.
            ("6시 택시팟 있어?", {"time": "06:00"}, {"date": today, "time": "18:00"}),
            ("6시쯤 택시팟", {"afterTime": "18:00"}, {"date": today, "time": "18:00"}),
            ("내일 아침 8시 택시팟", {}, {"date": tomorrow, "time": "08:00"}),
            ("내일 9시 택시팟", {}, {"date": tomorrow, "time": "09:00"}),
            ("6시 이후 택시팟", {}, {"date": today, "afterTime": "18:00"}),
            ("7시 전에 출발하는 택시팟", {}, {"date": today, "beforeTime": "19:00"}),
            (
                "6시에서 7시 사이 택시팟",
                {"afterTime": "18:00", "beforeTime": "19:00"},
                {"date": today, "afterTime": "18:00", "beforeTime": "19:00"},
            ),
            ("30분 뒤에 출발하는 택시팟", {}, {"date": today, "time": "13:30"}),
            ("지금 택시 같이 탈 사람", {}, {"date": today}),
            # 시각을 말하지 않았는데 모델이 현재 시각을 채우면 조건으로 쓰지 않는다.
            ("천안아산역 택시팟 있어?", {"time": "13:00"}, {"date": today}),
            ("천안아산역 택시팟 있어?", {"afterTime": "13:00"}, {"date": today}),
            ("내일 택시팟 있어?", {"time": "13:00"}, {"date": tomorrow}),
            ("오후 1시 택시팟 있어?", {"time": "13:00"}, {"date": today, "time": "13:00"}),
            # 이어 묻는 질문은 모델이 읽은 앞 대화의 조건을 쓴다.
            ("그 시간에 택시팟은?", {"date": tomorrow, "time": "18:30"}, {"date": tomorrow, "time": "18:30"}),
            # 여기·현재 위치는 장소로 넘기지 않는다.
            ("여기서 택시팟 있어?", {"departure": "여기"}, {"date": today}),
            ("택시팟 있어?", {"time": "이따", "date": "내일쯤"}, {"date": today}),
        ):
            with self.subTest(message=message):
                self.assertEqual(times(message, **args), expected)

        for message in ("새벽 1시 택시팟", "밤 12시 택시팟", "12시 택시팟"):
            with self.subTest(message=message):
                late = times(message, now="2026-12-21T22:00:00")
                self.assertEqual(late["date"], tomorrow)
                self.assertIn(late["time"], ("01:00", "00:00"))

    def test_simple_question_uses_light_second_call(self) -> None:
        args = {"origin": "아캠", "destination": "KTX역"}
        answer = "천안아산역 가는 다음 셔틀은 14:20에 있어요!"

        def turns():
            return [self._tool_turn("get_shuttle", args), self._text_turn(answer)]

        res, calls = self._run_turn("KTX역 가는 다음 셔틀버스 언제야?", turns())
        events, stream_calls = self._run_stream("KTX역 가는 다음 셔틀버스 언제야?", turns())

        self.assertEqual(res.text, answer)
        self.assertIn(("delta", {"text": answer}), events)
        for recorded in (calls, stream_calls):
            self.assertEqual(len(recorded), 2)
            self.assertEqual(len(recorded[0]["tools"]), 8)
            light = recorded[1]
            self.assertEqual(light["tools"], [])
            self.assertEqual(light["system_instruction"], LIGHT_SYSTEM_INSTRUCTION)
            self.assertEqual(len(light["contents"]), 1)
            prompt = light["contents"][0]["parts"][0]["text"]
            self.assertIn("14:20 출발→14:45 도착, 80분 남음", prompt)
            self.assertNotIn("functionResponse", json.dumps(light["contents"]))

    def test_upper_limit_the_user_never_said_does_not_hide_next_shuttle(self) -> None:
        from services.ai_tools import run_get_shuttle

        def departures(message: str, **args) -> list[str]:
            result = run_get_shuttle(
                db=self.db,
                args={"origin": "아캠", "destination": "KTX역", **args},
                default_campus="아산",
                user_message=message,
                now=kst("2026-12-21T13:00:00"),
            )
            return [j["departureTime"] for j in result.card["journeys"]]

        self.assertEqual(departures("1시 반쯤 셔틀", afterTime="13:30", beforeTime="14:00")[:1], ["14:20"])
        self.assertEqual(departures("오후 2시 전 셔틀", afterTime="13:30", beforeTime="14:00"), [])

    def test_answer_is_checked_against_every_transport_card(self) -> None:
        from services.ai_tools import verify_answer_against_cards

        shuttle = {
            "type": "shuttle_departures", "campus": "아산", "dateLabel": "내일 · 12월 22일(화)", "intent": "next",
            "departures": [{"departureTime": "14:20", "routeName": "아캠 → 천캠"}], "lastDeparture": "18:30",
        }
        bus = {
            "type": "city_bus", "campus": "아산", "locationMode": False, "intent": "last", "lastDeparture": "21:40",
            "departures": [{"departureTime": "21:40", "routeName": "810"}],
        }
        live = {
            "type": "city_bus", "campus": "아산", "locationMode": True, "departures": [], "referenceStopName": "호서대",
            "livePositions": [
                {"routeName": "810", "currentStation": "배방역", "statusLabel": "4정거장 전", "stopsUntilTarget": 4}
            ],
        }
        none = {**shuttle, "departures": []}
        for card, good, bad, fixed in (
            (shuttle, "내일 오후 2시 20분에 있어요.", "15:10에 있어요.", "내일 · 12월 22일(화) 아산캠퍼스 다음 셔틀은 14:20"),
            (shuttle, "14:20이에요.", "셔틀이 있어요.", "14:20"),
            (none, "조건에 맞는 셔틀이 없어요.", "셔틀이 운행해요.", "없어요. (막차 18:30)"),
            (bus, "막차는 21:40 810번이에요.", "막차는 22:10이에요.", "마지막 시내버스는 810번 21:40"),
            (live, "810번이 배방역에 있고 4정거장 남았어요.", "810번이 배방역에 있고 2정거장 남았어요.", "배방역(4정거장 전)"),
            (live, "810번이 배방역에 있어요.", "810번이 배방역이고 다음 정류장이에요.", "4정거장 전"),
            ({**live, "livePositions": []}, "접근 중인 버스가 없어요.", "곧 도착해요.", "없어요"),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(verify_answer_against_cards(good, [card]), (good, False, None))
                text, corrected, _ = verify_answer_against_cards(bad, [card])
                self.assertTrue(corrected)
                self.assertIn(fixed, text)

        # 카드 없이 함께 찾은 안내에 나온 시각은 지어낸 것이 아니다.
        both = "셔틀은 14:20이고 도서관은 22:00까지예요."
        guide = ToolExecutionResult(payload={"guides": [{"content": "도서관은 22:00까지 엽니다."}]})
        self.assertTrue(verify_answer_against_cards(both, [shuttle])[1])
        self.assertEqual(verify_answer_against_cards(both, [shuttle], [guide]), (both, False, None))

    def test_train_question_shows_card_and_checks_times(self) -> None:
        from datetime import timedelta

        from services import train_timetable
        from services.train_timetable import Train

        leaves = kst("2026-12-21T14:08:00")
        trains = [Train(34, "KTX", "천안아산", "서울", leaves, leaves + timedelta(minutes=43))]
        args = {"origin": "none", "destination": "서울역", "trainType": "KTX", "pick": "next", "date": "none"}
        good = "다음 KTX는 14:08에 출발해서 14:51에 서울에 도착해요."
        with (
            patch.object(train_timetable, "load_stations", AsyncMock(return_value={"천안아산": "A", "서울": "B"})),
            patch.object(train_timetable, "load_trains", AsyncMock(return_value=trains)),
        ):
            for answer, expected in ((good, good), ("다음 KTX는 15:30이에요.", "14:08 출발(14:51 서울 도착, KTX)")):
                turns = [self._tool_turn("get_train", args), self._text_turn(answer)]
                res, calls = self._run_turn("서울역 가는 KTX", turns)
                self.assertIn(expected, res.text)
                self.assertNotIn("15:30", res.text)
                self.assertEqual([card["type"] for card in res.cards], ["train"])
                self.assertEqual(calls[1]["tools"], [])
                self.assertIn("14:08→14:51 서울", calls[1]["contents"][0]["parts"][0]["text"])
            for more in (False, True):
                asked = self._tool_turn("get_train", {"trainType": "KTX"}, more)
                res, calls = self._run_turn("KTX 시간표 알려줘", [asked])
                self.assertEqual(res.clarification.question, "어디로 가는 열차를 볼까요?")
                self.assertEqual(len(calls), 1)

    def test_model_decides_whether_to_look_up_more(self) -> None:
        args = {"origin": "아캠", "destination": "KTX역"}
        # 문장의 단어가 아니라 모델의 표시로만 정하고, 표시가 없으면 더 찾을 수 있게 둔다.
        unmarked = self._tool_turn("get_shuttle", args)
        del unmarked.function_calls[0].args["needsMore"]
        for first, tools in (
            (self._tool_turn("get_shuttle", args, more=True), 8),
            (self._tool_turn("get_shuttle", args), 0),
            (unmarked, 8),
        ):
            _, calls = self._run_turn("KTX역 셔틀 말고 다른 거 있어?", [first, self._text_turn("14:20 셔틀이 있어요.")])
            self.assertEqual(len(calls[1]["tools"]), tools)

        history = [
            {"role": "user", "text": "천안역 셔틀 있어?"},
            {"role": "assistant", "text": "14:20에 있어요."},
        ]

        def follow_up(message: str, tool: str = "get_shuttle", tool_args: dict | None = None, past=history, more=False):
            _, calls = self._run_turn(
                message,
                [
                    self._tool_turn(tool, args if tool_args is None else tool_args, more),
                    self._text_turn("14:20 셔틀이 있어요."),
                ],
                history=past,
            )
            return calls[1]

        for message in ("그럼 KTX역 셔틀은?", "KTX역은?"):
            with self.subTest("이어지는 질문은 최근 대화를 붙인 가벼운 호출", message=message):
                call = follow_up(message)
                self.assertEqual(call["tools"], [])
                prompt = call["contents"][0]["parts"][0]["text"]
                self.assertIn("사용자: 천안역 셔틀 있어?\n호통: 14:20에 있어요.\n질문: " + message, prompt)

        with self.subTest("최근 대화는 4개까지, 긴 답변은 잘라서 보낸다"):
            past = [
                {"role": "user", "text": "오래된 셔틀 질문"},
                {"role": "assistant", "text": "오래된 답변"},
                *history,
                {"role": "user", "text": "온양은?"},
                {"role": "assistant", "text": "가" * 250},
            ]
            prompt = follow_up("KTX역은?", past=past)["contents"][0]["parts"][0]["text"]
            self.assertNotIn("오래된", prompt)
            self.assertIn("호통: " + "가" * 100 + "…", prompt)

        with self.subTest("모델이 더 찾아야 한다고 표시하면 전체 호출"):
            self.assertEqual(len(follow_up("KTX역은 뭐가 더 빨라?", more=True)["tools"]), 8)

        from schemas.ai import AiHistoryMessage

        def why(matched: bool) -> str | None:
            guide = {"category": "셔틀 운행", "title": "주말·공휴일 운행", "content": "공휴일에는 운행하지 않습니다."}
            return build_light_prompt(
                message="왜 없어?",
                tool_name="get_campus_guide",
                args={"needsMore": False},
                result=ToolExecutionResult(
                    card=None, payload={"mode": "faq", "matched": matched, "guides": [guide] if matched else []}
                ),
                now=kst("2026-12-24T21:00:00"),
                history=[AiHistoryMessage(**h) for h in history],
            )

        with self.subTest("맞는 안내를 찾은 이어지는 질문만 가벼운 호출"):
            self.assertIn("공휴일에는 운행하지 않습니다.", why(True))
            self.assertIsNone(why(False))

        with self.subTest("안내로 답할 때는 대화 속 날짜의 공휴일 여부를 함께 보낸다"):
            from models.ai_guide import AiGuide
            from models.holiday import Holiday

            guide = AiGuide(category="shuttle_policy", title="주말·공휴일 운행", content="날짜 유형에 따라 다릅니다.")
            self.db.add_all([guide, Holiday(holiday_date=date(2026, 12, 25), name="기독탄신일")])
            self.db.commit()
            past = [history[0], {"role": "assistant", "text": "내일 · 12월 25일(금) 아산캠퍼스 셔틀 운행이 없어요."}]
            call = follow_up("왜 없어?", "get_campus_guide", {"topic": "shuttle_policy", "query": "셔틀 운행"}, past=past)
            self.assertEqual(call["tools"], [])
            self.assertIn("날짜 정보: 12월 25일은 공휴일(기독탄신일)", call["contents"][0]["parts"][0]["text"])

        late = {**args, "afterTime": "23:00"}
        with self.subTest("이어지는 질문의 0건"):
            self.assertEqual(follow_up("밤 11시 이후는?", tool_args=late)["tools"], [])
            self.assertEqual(len(follow_up("밤 11시 이후는?", tool_args=late, more=True)["tools"]), 8)

        with self.subTest("수단을 직접 말했으면 0건도 가벼운 호출"):
            _, calls = self._run_turn(
                "KTX역 가는 밤 11시 이후 셔틀",
                [
                    self._tool_turn("get_shuttle", {**args, "afterTime": "23:00"}),
                    self._text_turn("23시 이후 셔틀은 없어요."),
                ],
            )
            self.assertEqual(calls[1]["tools"], [])

        with self.subTest("지하철 막차도 도구가 확정하므로 가벼운 호출"):
            for message, expected in (("아산역 지하철 막차", 0), ("아산역 다음 지하철", 0)):
                _, calls = self._run_turn(
                    message,
                    [
                        self._tool_turn("get_subway", {"stationName": "아산"}),
                        self._text_turn("15:05 청량리행이 있어요."),
                    ],
                )
                self.assertEqual(len(calls[1]["tools"]), expected)

    def test_shuttle_defaults_use_departure_stop_and_opposite_campus(self) -> None:
        from services.ai_tools import run_get_shuttle

        self.db.add_all(
            [
                ShuttleStation(id=8, name="천안캠퍼스 [도착]", latitude=36.8296, longitude=127.1813, is_active=True),
                ShuttleStation(id=14, name="천안캠퍼스 [출발]", latitude=36.8296, longitude=127.1813, is_active=True),
                ShuttleStation(id=13, name="아산캠퍼스 [도착]", latitude=36.7363, longitude=127.0745, is_active=True),
                ShuttleRoute(id=20, route_name="아캠행", direction="UP"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                Schedule(id=301, route_id=20, schedule_type="Weekday", start_time=dt_time(18, 30), end_time=dt_time(19, 18)),
                Schedule(id=302, route_id=10, schedule_type="Weekday", start_time=dt_time(17, 0), end_time=dt_time(17, 48)),
            ]
        )
        self.db.flush()
        for sid, station, clock, order in (
            (301, 14, dt_time(18, 30), 1), (301, 7, dt_time(19, 3), 2), (301, 13, dt_time(19, 18), 3),
            (302, 1, dt_time(17, 0), 1), (302, 8, dt_time(17, 48), 2),
        ):
            self.db.add(ScheduleStop(schedule_id=sid, station_id=station, arrival_time=clock, stop_order=order))
        self.db.commit()

        def ask(message: str, campus: str = "아산", **args: str) -> dict:
            return run_get_shuttle(
                db=self.db, args=args, default_campus=campus, user_message=message, now=kst("2026-12-21T13:00:00")
            ).card

        # 천안캠퍼스 출발 시간표에 [도착] 시각(17:48)이 섞이지 않는다.
        card = ask("셔틀 시간표좀", campus="천안")
        self.assertEqual([d["departureTime"] for d in card["departures"]], ["18:30"])

        # 기본 출발 캠퍼스가 목적지면 반대편 캠퍼스에서 출발한다.
        card = ask("아캠 가는 셔틀 언제 와?", destination="아캠")
        self.assertEqual((card["origin"], card["destination"]), ("천안캠퍼스", "아산캠퍼스"))
        self.assertEqual(card["journeys"][0]["departureTime"], "18:30")

        # 역에서 출발하는데 목적지가 없으면 캠퍼스 방면을 보여 준다.
        card = ask("천안아산역 출발 셔틀", origin="천안아산역")
        self.assertEqual((card["origin"], card["destination"]), ("천안아산역(KTX)", "아산캠퍼스"))
        self.assertEqual(card["journeys"][0]["departureTime"], "19:03")

        # 하루 종일 운행이 없는 날은 직통 노선이 없다고 하지 않고 빈 시간표를 보여 준다.
        self.db.add(ScheduleType(schedule_type="Holiday", schedule_type_name="휴일", is_activate=True))
        self.db.commit()
        card = ask("일요일 천안아산역 가는 셔틀", destination="천안아산역")
        self.assertEqual((card["destination"], card["journeys"], card["lastDeparture"]), ("천안아산역(KTX)", [], None))

    def test_ask_user_returns_choices_only_when_defaults_cannot_answer(self) -> None:
        ask = {"question": "어떤 막차를 찾으세요?", "options": ["셔틀", "시내버스", "셔틀", "지하철 (1호선)"]}
        names = lambda call: call["tools"]

        # 무엇을 묻는지 모를 때는 모델을 한 번만 부르고 선택지로 끝낸다.
        res, calls = self._run_turn("막차 몇 시야?", [self._tool_turn("ask_user", ask)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(res.text, "어떤 막차를 찾으세요?")
        self.assertEqual([s.label for s in res.clarification.suggestions], ["셔틀", "시내버스", "지하철 1호선"])
        self.assertEqual(res.clarification.suggestions[0].prompt, "막차 몇 시야?\n(셔틀)")
        events, stream_calls = self._run_stream("막차 몇 시야?", [self._tool_turn("ask_user", ask)])
        self.assertEqual(len(stream_calls), 1)
        self.assertEqual(dict(events)["clarification"]["question"], res.text)
        self.assertEqual(events[-1][1]["text"], res.text)

        # 수단을 말했으면 모델이 되물으려 해도 기본값으로 답한다.
        shuttle = {"origin": "아캠", "destination": "KTX역"}
        turns = lambda: [
            self._tool_turn("ask_user", ask),
            self._tool_turn("get_shuttle", shuttle),
            self._text_turn("14:20에 있어요."),
        ]
        res, _ = self._run_turn("셔틀 막차 몇 시야?", turns())
        self.assertIsNone(res.clarification)
        self.assertEqual(len(res.cards), 1)
        events, _ = self._run_stream("셔틀 막차 몇 시야?", turns())
        self.assertNotIn("clarification", [name for name, _ in events])

        # 선택지를 골랐거나 방금 되물은 뒤에는 역질문 도구 자체를 주지 않는다.
        for message, history in (
            ("막차 몇 시야?\n(셔틀)", None),
            ("천안역", [{"role": "user", "text": "거기 언제 가?"}]),
        ):
            _, calls = self._run_turn(message, [self._text_turn("안내할게요.")], history=history)
            self.assertNotIn("ask_user", names(calls[0]))
        _, calls = self._run_turn(
            "막차는?",
            [self._text_turn("안내할게요.")],
            history=[{"role": "user", "text": "셔틀 언제 와?"}, {"role": "assistant", "text": "14:20이에요."}],
        )
        self.assertEqual(names(calls[0])[-1], "ask_user")

        # 선택지가 모자라거나 요청이 길어도 깨지지 않는다.
        from services.ai_tools import run_ask_user

        bad = run_ask_user(args={"question": "뭐요?", "options": ["하나"]}, user_message="음", allowed=True)
        self.assertIsNone(bad.clarification)
        long = run_ask_user(args=ask, user_message="가" * 300, allowed=True)
        ai.AiChatRequest(message=long.clarification["suggestions"][2]["prompt"], campus="아산")

    def test_subway_first_and_last_train_use_whole_service_day(self) -> None:
        from services.ai_tools import run_get_subway

        for day_type, direction, clock in (
            ("평일", "상행", "05:20:00"),
            ("평일", "상행", "23:33:00"),
            ("평일", "상행", "00:01:00"),
            ("평일", "하행", "23:46:00"),
            ("주말", "상행", "23:23:00"),
        ):
            self.db.add(
                SubwaySchedule(
                    station_name="아산", day_type=day_type, up_down_type=direction,
                    train_no=f"T{clock}{direction}", departure_time=clock, arrival_station="구로", is_express=False,
                )
            )
        self.db.commit()

        def ask(message: str, now: str, **args: str) -> tuple[ToolExecutionResult, dict[str, list[str]]]:
            result = run_get_subway(
                db=self.db, args={"stationName": "아산", **args}, default_campus="아산",
                user_message=message, now=kst(now),
            )
            return result, {
                direction: [t["departureTime"] for t in trains]
                for direction, trains in result.card["trainsByDirection"].items()
            }

        # 자정을 넘긴 00:01 열차가 그날의 막차다.
        # 질문에 방향이 없으면 모델이 상행만 골라도 두 방향을 모두 돌려준다.
        last, times = ask("지하철 막차 몇 시야?", "2026-12-24T19:20:00", direction="양방향")
        self.assertEqual(times, {"상행": ["00:01"], "하행": ["23:46"]})
        self.assertEqual(last.card["trainsByDirection"]["상행"][0]["minutesLeft"], 281)
        self.assertEqual(last.payload["intent"], "last")
        prompt = build_light_prompt(
            message="지하철 막차 몇 시야?", tool_name="get_subway", args={"needsMore": False}, result=last,
            now=kst("2026-12-24T19:20:00"),
        )
        self.assertIn("막차", prompt.split("정보: ")[1])

        # 질문의 단어와 상관없이 모델이 고른 방향을 따른다.
        for direction, expected in (("양방향", {"상행", "하행"}), ("", {"상행", "하행"}), ("하행", {"하행"})):
            _, times = ask("지하철 시간표좀", "2026-12-24T14:00:00", direction=direction)
            self.assertEqual(set(times), expected)
        _, times = ask("그다음은?", "2026-12-24T14:00:00", direction="상행")
        self.assertEqual(set(times), {"상행"})

        # 자정을 넘긴 00:01 열차는 시간표 맨 앞이 아니라 그날 운행의 맨 끝에 둔다.
        for message, now, args, expected in (
            ("내일 상행 시간표", "2026-12-23T14:00:00", {}, ["05:20", "15:05", "23:33", "00:01"]),
            ("내일 밤 상행", "2026-12-23T14:00:00", {"afterTime": "22:00"}, ["23:33", "00:01"]),
            ("내일 저녁 상행", "2026-12-23T14:00:00", {"afterTime": "18:00", "beforeTime": "23:40"}, ["23:33"]),
            # 막차 전 밤에는 곧 올 열차로, 자정 직후에는 오늘 새벽 열차로 보여 준다.
            ("다음 상행 지하철", "2026-12-23T23:50:00", {}, ["00:01"]),
            ("다음 상행 지하철", "2026-12-24T00:00:00", {}, ["00:01", "05:20", "15:05", "23:33"]),
            ("다음 상행 지하철", "2026-12-24T00:30:00", {}, ["05:20", "15:05", "23:33"]),
        ):
            with self.subTest(message=message, now=now):
                result, times = ask(message, now, direction="상행", **args)
                self.assertEqual(times.get("상행"), expected)
        night, _ = ask("다음 상행 지하철", "2026-12-23T23:50:00", direction="상행")
        self.assertEqual(night.card["trainsByDirection"]["상행"][0]["minutesLeft"], 11)

        _, times = ask("지하철 막차 몇 시야?", "2026-12-25T00:00:00")
        self.assertEqual(times["상행"], ["00:01"])

        first, times = ask("내일 상행 지하철 첫차", "2026-12-23T19:20:00", direction="상행")
        self.assertEqual(times, {"상행": ["05:20"]})
        self.assertNotIn("minutesLeft", first.card["trainsByDirection"]["상행"][0])
        self.assertEqual(first.payload["date"], "2026-12-24(목)")

        weekend, times = ask("토요일 마지막 지하철", "2026-12-24T19:20:00")
        self.assertEqual((weekend.card["dayType"], times), ("주말", {"상행": ["23:23"]}))
        self.assertNotIn("minutesLeft", weekend.card["trainsByDirection"]["상행"][0])

    def test_clarification_stops_unless_model_needs_more(self) -> None:
        turn = self._tool_turn("get_shuttle", {"origin": "아캠", "destination": "서울역"})

        res, calls = self._run_turn("서울역 가는 셔틀 있어?", [turn])
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(res.clarification)
        self.assertEqual(res.text, res.clarification.question)
        self.assertEqual(res.usage.input_tokens, 600)

        events, stream_calls = self._run_stream("서울역 가는 셔틀 있어?", [turn])
        self.assertEqual(len(stream_calls), 1)
        self.assertIn(("delta", {"text": res.text}), events)
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1]["text"], res.text)

        turn = self._tool_turn("get_shuttle", {"origin": "아캠", "destination": "서울역"}, more=True)
        _, open_calls = self._run_turn("서울역 어떻게 가?", [turn, self._text_turn("직통은 없어요.")])
        self.assertEqual(len(open_calls), 2)
        self.assertEqual(len(open_calls[1]["tools"]), 8)

    def test_empty_result_uses_light_call_unless_model_needs_more(self) -> None:
        now = kst("2026-12-24T21:00:00")

        def prompt(message: str, tool: str, card: dict, more: bool = False) -> str | None:
            return build_light_prompt(
                message=message, tool_name=tool, args={"needsMore": more},
                result=ToolExecutionResult(card=card, payload={}), now=now,
            )

        shuttle = {
            "type": "shuttle_departures", "campus": "아산", "dateLabel": "오늘 · 12월 24일(목)",
            "scheduleType": "방학(월-금)", "intent": "next", "departures": [], "lastDeparture": "18:30",
        }
        # 막차가 지난 날과 아예 운행이 없는 날을 구분한다.
        ended = prompt("곧 출발하는 셔틀 알려줘", "get_shuttle", shuttle)
        self.assertIn("이날 막차는 18:30 출발", ended)
        none = prompt("셔틀 있어?", "get_shuttle", {**shuttle, "lastDeparture": None})
        self.assertIn("이날 운행 없음", none)

        # 방학 평일에는 셔틀이 다니므로, 공휴일이면 방학이 아니라 공휴일을 이유로 전달한다.
        from models.holiday import Holiday
        from services.ai_tools import _off_day_kind, off_day_notes

        self.db.add(Holiday(holiday_date=date(2026, 12, 25), name="기독탄신일"))
        self.db.commit()
        day_kind = _off_day_kind(self.db, date(2026, 12, 25))
        self.assertEqual(day_kind, "공휴일(기독탄신일)")
        self.assertEqual(_off_day_kind(self.db, date(2026, 12, 26)), "토요일")
        self.assertIsNone(_off_day_kind(self.db, date(2026, 12, 28)))
        # 대화 속 날짜의 공휴일·주말만 알려 주고, 연말에 말한 1월은 다음 해로 본다.
        self.db.add(Holiday(holiday_date=date(2027, 1, 1), name="1월1일"))
        self.db.commit()
        self.assertEqual(
            off_day_notes(self.db, "내일 · 12월 25일(금): 없음 | 12월 28일(월) | 1월 1일 | 13월 40일", date(2026, 12, 24)),
            "12월 25일은 공휴일(기독탄신일), 1월 1일은 공휴일(1월1일)",
        )
        holiday = build_light_prompt(
            message="내일 셔틀 있어?",
            tool_name="get_shuttle",
            args={"needsMore": False},
            result=ToolExecutionResult(
                card={**shuttle, "scheduleType": "셔틀버스 미운행(방학)", "lastDeparture": None},
                payload={"dayKind": day_kind},
            ),
            now=now,
        )
        self.assertIn("공휴일(기독탄신일)", holiday)
        self.assertNotIn("방학", holiday)

        journey = {
            "type": "shuttle_journey", "origin": "아산캠퍼스", "destination": "천안역",
            "dateLabel": "오늘", "scheduleType": "방학(월-금)", "journeys": [], "lastDeparture": None,
        }
        self.assertIn("아산캠퍼스→천안역", prompt("천안역 가는 셔틀", "get_shuttle", journey))

        live = {
            "type": "city_bus", "locationMode": True, "referenceStopName": "호서대천캠", "livePositions": [],
            "departures": [{"routeName": "24", "departureTime": "21:30", "origin": "각원사"}],
        }
        bus = prompt("24번 버스 어디야?", "get_city_bus", live)
        self.assertIn("접근 중인 버스 없음", bus)
        self.assertIn("24번 21:30 각원사 출발", bus)

        # 0건이어도 모델이 다른 수단을 더 찾아봐야 한다고 했으면 전체 호출로 남긴다.
        self.assertIsNone(prompt("천안역 가는 거 있어?", "get_shuttle", journey, more=True))

    def test_light_facts_keep_forecast_and_bus_origin_notes(self) -> None:
        weather = ToolExecutionResult(
            card={"type": "weather"},
            payload={
                "campus": "아산",
                "current": {"tempC": 4, "cond": "clear", "humidity": 45, "windMs": None},
                "hourlyNext4": [{"time": "14:00", "temp": 5, "cond": "rain", "rainProb": 70}],
                "dailyNext3": [
                    {
                        "date": "12-22", "min": -1, "max": 7, "am": "rain", "pm": "clear",
                        "amRain": 80, "pmRain": 10,
                    }
                ],
            },
        )
        now = kst("2026-12-21T13:00:00")
        prompt = build_light_prompt(message="내일 비 와?", tool_name="get_weather", args={"needsMore": False}, result=weather, now=now)
        self.assertIn("14:00 5° rain 강수 70%", prompt)
        self.assertIn("12-22 -1°~7° 오전 rain 80%, 오후 clear 10%", prompt)
        self.assertIn("바람 정보없음", prompt)

        bus = ToolExecutionResult(
            card={
                "type": "city_bus",
                "intent": "last",
                "matchingCount": 1,
                "departures": [
                    {
                        "routeName": "24", "departureTime": "16:10",
                        "origin": "각원사", "destination": "동우아파트",
                    }
                ],
            },
            payload={},
        )
        prompt = build_light_prompt(message="24번 막차", tool_name="get_city_bus", args={"needsMore": False}, result=bus, now=now)
        self.assertIn("막차", prompt)
        self.assertIn("기점 출발 기준", prompt)

    def test_weather_tool_targets_specific_hour_and_7day_date(self) -> None:
        from services.ai_tools import run_get_weather

        set_weather_enabled(self.db, True, admin_id=1)
        morning = kst("2026-12-24T08:20:00")
        hourly = [
            WeatherHour(
                time=kst("2026-12-24T09:00:00") + timedelta(hours=i),
                temperature=2 + (i % 8),
                condition="rain" if i == 7 else "clear",  # i=7 -> 16:00
                is_day=9 <= (9 + i) % 24 <= 17,
                precipitation_probability=80 if i == 7 else 10,
            )
            for i in range(48)
        ]
        daily = [
            WeatherDay(
                date=date(2026, 12, 24) + timedelta(days=i),
                min_temperature=-2 + i,
                max_temperature=6 + i,
                am_condition="snow" if i == 5 else "clear",
                pm_condition="snow" if i == 5 else "cloudy",
                am_precipitation_probability=70 if i == 5 else 10,
                pm_precipitation_probability=60 if i == 5 else 20,
            )
            for i in range(7)
        ]
        fake_forecast = WeatherForecastResponse(
            campus="asan",
            enabled=True,
            available=True,
            source="kma",
            current=WeatherNow(
                temperature=1,
                condition="clear",
                is_day=True,
                humidity=80,
                wind_speed=1.2,
            ),
            hourly=hourly,
            daily=daily,
        )

        with patch("services.ai_tools.build_forecast_view", return_value=fake_forecast):
            # 1) 아침 8시에 "오후 4시 날씨"를 물으면 15~18시 창과 16:00 targetHour를 반환해야 한다.
            res_16 = run_get_weather(
                db=self.db,
                args={"campus": "아산", "time": "16:00"},
                default_campus="아산",
                user_message="오후 4시 날씨 어때?",
                now=morning,
            )
            self.assertEqual(res_16.payload["targetHour"]["time"], "16:00")
            self.assertEqual(res_16.payload["targetHour"]["cond"], "rain")
            self.assertEqual(res_16.payload["targetHour"]["rainProb"], 80)
            self.assertIn("16:00", [h["time"] for h in res_16.payload["hourly"]])
            self.assertEqual(res_16.card["targetLabel"], "오늘 16:00 예보")
            self.assertEqual(res_16.card["condition"], "rain")
            self.assertEqual(res_16.card["rainProbability"], 80)
            self.assertTrue(any(h["isTarget"] and h["time"] == "16:00" for h in res_16.card["hourlyItems"]))

            # 2) 시간 미지정 오늘 날씨도 9~12시만 자르지 않고 오후 강수 피크(16:00)를 포함한다.
            res_today = run_get_weather(
                db=self.db,
                args={"campus": "아산"},
                default_campus="아산",
                user_message="오늘 비 와?",
                now=morning,
            )
            self.assertIn("16:00", [h["time"] for h in res_today.payload["hourly"]])

            # 3) 5일 뒤(12-29 화요일) 질문도 7일 예보에서 정확히 가져온다.
            res_future = run_get_weather(
                db=self.db,
                args={"campus": "아산", "date": "2026-12-29"},
                default_campus="아산",
                user_message="다음 주 화요일 날씨 어때?",
                now=morning,
            )
            daily_dates = [d["date"] for d in res_future.payload["daily"]]
            self.assertTrue(any(d.startswith("12-29") for d in daily_dates))

    def test_shuttle_previous_journey_and_departure(self) -> None:
        from services.ai_tools import run_get_shuttle

        # 첫차 이전 조회: 직전 셔틀 없음
        before_first = kst("2026-12-24T07:00:00")
        j_first = run_get_shuttle(
            db=self.db,
            args={"origin": "아산캠퍼스", "destination": "천안아산역"},
            default_campus="아산",
            user_message="천안아산역 가는 셔틀 알려줘",
            now=before_first,
        )
        self.assertIsNotNone(j_first.card)
        self.assertEqual(j_first.card["type"], "shuttle_journey")
        self.assertNotIn("previousJourney", j_first.card)

        d_first = run_get_shuttle(
            db=self.db,
            args={"origin": "아산캠퍼스"},
            default_campus="아산",
            user_message="아캠에서 출발하는 셔틀 알려줘",
            now=before_first,
        )
        self.assertIsNotNone(d_first.card)
        self.assertEqual(d_first.card["type"], "shuttle_departures")
        self.assertNotIn("previousDeparture", d_first.card)

        # 중간 시간대 조회: 직전 1편(08:00) 포함
        mid_day = kst("2026-12-24T14:00:00")
        j_mid = run_get_shuttle(
            db=self.db,
            args={"origin": "아산캠퍼스", "destination": "천안아산역"},
            default_campus="아산",
            user_message="천안아산역 가는 셔틀 알려줘",
            now=mid_day,
        )
        self.assertIsNotNone(j_mid.card)
        self.assertEqual(j_mid.card["previousJourney"]["departureTime"], "08:00")

        d_mid = run_get_shuttle(
            db=self.db,
            args={"origin": "아산캠퍼스"},
            default_campus="아산",
            user_message="아캠에서 출발하는 셔틀 알려줘",
            now=mid_day,
        )
        self.assertIsNotNone(d_mid.card)
        self.assertEqual(d_mid.card["previousDeparture"]["departureTime"], "08:00")

    def test_enriched_shuttle_subway_city_bus_and_notices_cards(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock

        from models.emergency_notice import EmergencyNotice, EmergencyNoticeCategory
        from services.ai_tools import run_get_city_bus, run_get_notices, run_get_shuttle, run_get_subway

        now = kst("2026-12-24T14:00:00")

        # 1) 셔틀 구간 카드: 막차 플래그 isLastBus 포함
        sh = run_get_shuttle(
            db=self.db,
            args={"origin": "아산캠퍼스", "destination": "천안아산역"},
            default_campus="아산",
            user_message="천안아산역 가는 셔틀 알려줘",
            now=now,
        )
        self.assertIsNotNone(sh.card)
        self.assertEqual(sh.card["lastDeparture"], "16:30")
        self.assertTrue(any(j["departureTime"] == "16:30" and j["isLastBus"] for j in sh.card["journeys"]))

        # 2) 지하철 카드: afterTime + 현재 기준 조회 시 realtimeArrivals 포함
        fake_rt = [
            {"updnLine": "상행", "trainLineNm": "청량리행 - 쌍용방면", "arvlMsg2": "전역 도착"},
            {"updnLine": "하행", "trainLineNm": "신창행 - 배방방면", "arvlMsg2": "5분 후"},
        ]
        with patch("services.ai_tools.subway_router.get_latest_subway_data", return_value=fake_rt):
            sub_now = run_get_subway(
                db=self.db,
                args={"stationName": "아산", "direction": "상행"},
                default_campus="아산",
                now=now,
            )
            self.assertEqual(len(sub_now.card["realtimeArrivals"]), 1)
            self.assertEqual(sub_now.card["realtimeArrivals"][0]["message"], "전역 도착")

            sub_after = run_get_subway(
                db=self.db,
                args={"stationName": "아산", "afterTime": "15:00"},
                default_campus="아산",
                now=now,
            )
            self.assertEqual(sub_after.card["afterTime"], "15:00")
            self.assertNotIn("realtimeArrivals", sub_after.card)

        # 3) 시내버스 카드: 실시간 모드 기점 다음 출발 + 시간표 모드 realtimeCount/isLastBus
        fake_tt = {
            "24_UP": {"출발지": "동우아파트", "종점": "각원사 회차지", "시간표": ["14:10", "16:10"]},
            "81_DOWN": {"출발지": "각원사 회차지", "종점": "차암2통", "시간표": ["14:30", "16:30"]},
        }
        with (
            patch("services.ai_tools.bus_router.read_current_timetable", return_value=fake_tt),
            patch("services.ai_tools.bus_router.ensure_unchecked_route_data", new=AsyncMock()),
            patch("services.ai_tools.bus_router.get_latest_bus_data", return_value=[{"nodenm": "방죽안오거리", "nodeord": 19}]),
        ):
            live_bus = asyncio.run(
                run_get_city_bus(
                    db=self.db,
                    args={"origin": "종합터미널", "destination": "천안캠퍼스"},
                    default_campus="천안",
                    user_message="터미널에서 천캠 가는 버스 어디야?",
                    now=now,
                )
            )
            self.assertTrue(live_bus.card["locationMode"])
            self.assertEqual(len(live_bus.card["departures"]), 1)
            self.assertEqual(live_bus.card["departures"][0]["departureTime"], "14:10")

            tt_bus = asyncio.run(
                run_get_city_bus(
                    db=self.db,
                    args={"campus": "천안", "afterTime": "14:00"},
                    default_campus="천안",
                    user_message="천캠에서 나가는 81번 2시 이후 시간표",
                    now=now,
                )
            )
            self.assertEqual(tt_bus.card["realtimeCount"], 1)
            self.assertTrue(any(d["departureTime"] == "16:30" and d["isLastBus"] for d in tt_bus.card["departures"]))

        # 4) 공지사항 카드: 활성 긴급 공지 + 고정 공지 포함
        self.db.add(
            EmergencyNotice(
                id=99,
                category=EmergencyNoticeCategory.SHUTTLE,
                title="폭설로 인한 셔틀 지연 안내",
                content="기상 악화로 10분 지연 운행됩니다.",
                created_at=kst("2026-12-24T08:00:00").replace(tzinfo=None),
                end_at=kst("2026-12-25T23:59:00").replace(tzinfo=None),
            )
        )
        self.db.commit()
        noti = run_get_notices(db=self.db, args={}, now=now)
        self.assertEqual(len(noti.card["emergencyNotices"]), 1)
        self.assertEqual(noti.card["emergencyNotices"][0]["title"], "폭설로 인한 셔틀 지연 안내")
        self.assertTrue(noti.card["notices"][0]["isPinned"])

    def test_recent_context_injected_into_user_turn_header(self) -> None:
        from schemas.ai import AiChatRequest
        from services.ai_chat import _build_user_turn_prompt

        req = AiChatRequest(
            message="내려서 지하철 언제 타?",
            campus="아산",
            recent_context="셔틀 아산캠퍼스→천안아산역(오늘): 16:10→16:23, 17:10→17:23",
        )
        prompt = _build_user_turn_prompt(req, kst("2026-12-24T14:00:00"))
        self.assertIn("[RecentShown: 셔틀 아산캠퍼스→천안아산역(오늘): 16:10→16:23, 17:10→17:23]", prompt)
        self.assertIn("내려서 지하철 언제 타?", prompt)

    def test_campus_guide_faq_stations_light_and_admin_crud(self) -> None:
        from models.ai_guide import AiGuide
        from services.ai_cache import build_public_cache_key
        from services.ai_light import build_light_prompt
        from services.ai_tools import run_get_campus_guide

        # 1) Admin v2 CRUD 왕복 + 빈 본문은 자동 비활성 검증
        r_create = self.client.post(
            "/api/admin-v2/ai/guides",
            json={
                "category": "shuttle_fare",
                "title": "셔틀버스 요금 안내",
                "keywords": ["요금", "얼마", "가격", "무료"],
                "content": "교내 무료 셔틀은 없으며, 모든 노선 요금은 1,300원입니다.",
                "is_active": True,
                "sort_order": 10,
            },
        )
        self.assertEqual(r_create.status_code, 201)
        fare_id = r_create.json()["id"]

        r_blank = self.client.post(
            "/api/admin-v2/ai/guides",
            json={
                "category": "academic_calendar",
                "title": "학사일정 및 개강 셔틀 안내",
                "keywords": ["학사일정", "개강", "방학"],
                "content": "",
                "is_active": True,
                "sort_order": 40,
            },
        )
        self.assertEqual(r_blank.status_code, 201)
        self.assertFalse(r_blank.json()["is_active"])

        # 2) FAQ 요금 조회 -> 카드 없음 + 가벼운 2차 호출 가능
        res_fare = run_get_campus_guide(
            db=self.db,
            args={"topic": "shuttle_fare", "query": "요금 얼마"},
            user_message="셔틀버스는 얼마야?",
        )
        self.assertIsNone(res_fare.card)
        self.assertTrue(res_fare.payload["matched"])
        self.assertIn("1,300원", res_fare.payload["guides"][0]["content"])
        lp_fare = build_light_prompt(
            message="셔틀버스는 얼마야?",
            tool_name="get_campus_guide",
            args={"needsMore": False},
            result=res_fare,
            now=kst("2026-12-24T15:00:00"),
        )
        self.assertIsNotNone(lp_fare)
        self.assertIn("1,300원", lp_fare)

        # 3) 미작성/비활성 학사일정 조회 -> 다른 카테고리(shuttle_policy '운행')로 오답 폴백하지 않고 matched=False
        self.db.add(
            AiGuide(
                category="shuttle_policy",
                title="주말·방학 셔틀 운행 안내",
                keywords=["주말", "방학", "운행", "시간표"],
                content="요일별 시간표가 달라집니다.",
                is_active=True,
                sort_order=50,
            )
        )
        self.db.commit()
        res_cal = run_get_campus_guide(
            db=self.db,
            args={"topic": "academic_calendar", "query": "개강 셔틀"},
            user_message="개강 셔틀 언제 운행해?",
        )
        self.assertIsNone(res_cal.card)
        self.assertFalse(res_cal.payload["matched"])

        # 3-1) 복합 질문에서 topic="shuttle_fare"가 원문의 '정류장' 때문에 정류장 분기로 납치되지 않아야 한다.
        res_comp = run_get_campus_guide(
            db=self.db,
            args={"topic": "shuttle_fare", "query": "셔틀 요금"},
            user_message="셔틀 요금이랑 천안아산역 정류장 위치 알려줘",
        )
        self.assertEqual(res_comp.payload["mode"], "faq")
        self.assertIsNone(res_comp.card)

        # 4) 셔틀 정류장 위치: 전체 / 단일 카드 검증 + 별칭 없는 정류장 토큰 매칭
        st_all = run_get_campus_guide(
            db=self.db,
            args={"topic": "shuttle_stations"},
            user_message="모든 셔틀 정류장 위치 알려줘",
        )
        self.assertEqual(st_all.card["type"], "shuttle_stations")
        self.assertEqual(st_all.payload["scope"], "all")
        self.assertGreaterEqual(len(st_all.card["stations"]), 2)

        st_one = run_get_campus_guide(
            db=self.db,
            args={"topic": "shuttle_stations", "stationName": "천안아산역"},
            user_message="천안아산역 셔틀 어디서 타?",
        )
        self.assertEqual(st_one.card["type"], "shuttle_stations")
        self.assertEqual(st_one.payload["scope"], "single")
        self.assertEqual(len(st_one.card["stations"]), 1)

        # 5) 공용 캐시 키 생성 + 오적중 방지 검증
        fare_key, fare_ttl = build_public_cache_key(
            db=self.db,
            message="셔틀버스는 얼마야?",
            history_len=0,
            campus="아산",
            now=kst("2026-12-24T15:00:00"),
        )
        self.assertIsNotNone(fare_key)
        self.assertTrue(fare_key.startswith("ai:cache:guide:v2:shuttle_fare:"))
        self.assertGreater(fare_ttl, 0)

        for non_cached in (
            "지하철 요금 얼마야?",
            "택시 얼마야?",
            "셔틀 요금이랑 탑승 조건 알려줘",
            "모든 셔틀 정류장 위치랑 요금 알려줘",
        ):
            bad_key, bad_ttl = build_public_cache_key(
                db=self.db,
                message=non_cached,
                history_len=0,
                campus="아산",
                now=kst("2026-12-24T15:00:00"),
            )
            self.assertIsNone(bad_key, msg=f"오적중 캐시 금지: {non_cached}")
            self.assertEqual(bad_ttl, 0)

        st_key, _ = build_public_cache_key(
            db=self.db,
            message="셔틀 정류장 위치 알려줘",
            history_len=0,
            campus="아산",
            now=kst("2026-12-24T15:00:00"),
        )
        self.assertIsNotNone(st_key)
        self.assertTrue(st_key.startswith("ai:cache:stations:all:"))

        # 6) 수정 & 삭제 확인
        r_upd = self.client.put(
            f"/api/admin-v2/ai/guides/{fare_id}",
            json={
                "category": "shuttle_fare",
                "title": "셔틀버스 요금 안내",
                "keywords": ["요금", "얼마"],
                "content": "모든 노선 1,300원 (교통카드 결제)",
                "is_active": True,
                "sort_order": 5,
            },
        )
        self.assertEqual(r_upd.status_code, 200)
        self.assertEqual(self.client.get("/api/admin-v2/ai/guides?category=shuttle_fare").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/admin-v2/ai/guides/{fare_id}").status_code, 204)
        self.assertIsNone(self.db.get(AiGuide, fare_id))

    # ------------------------------------------------------------------
    # 안내(FAQ) 정확도: 캐시 격리, 안내 선택, 답변 검증, 노출 기간, 미답변 집계
    # ------------------------------------------------------------------
    def _seed_guides(self) -> dict[str, int]:
        rows = {
            "fare": AiGuide(
                category="shuttle_fare", title="셔틀버스 요금 안내",
                keywords=["요금", "얼마", "가격", "무료", "카드", "셔틀"],
                content="모든 셔틀 노선 요금은 1,300원입니다.", sort_order=10,
            ),
            "boarding": AiGuide(
                category="boarding_rules", title="셔틀버스 탑승 방법",
                keywords=["탑승", "방법", "교통카드", "셔틀"],
                content="승차 시 교통카드만 태그하면 됩니다.", sort_order=20,
            ),
            "holiday": AiGuide(
                category="shuttle_policy", title="주말·공휴일·방학 셔틀 운행 안내",
                keywords=["주말", "공휴일", "방학", "운행"],
                content="날짜에 따라 시간표가 달라집니다.", sort_order=50,
            ),
            "city_fare": AiGuide(
                category="city_bus_guide", title="시내버스 요금 및 환승 안내",
                keywords=["시내버스", "환승", "요금"],
                content="하차 태그를 해야 무료 환승됩니다.", sort_order=90,
            ),
            "travel_time": AiGuide(
                category="city_bus_guide", title="아산캠퍼스 시내버스 소요시간 안내",
                keywords=["소요시간", "1000", "순환5"],
                content="순환5번은 약 50분, 1000번은 약 20분 소요", sort_order=100,
            ),
            "taxi": AiGuide(
                category="app_guide", title="호통 택시팟(동승) 이용 안내",
                keywords=["택시팟", "동승"], content="채팅으로 정산을 조율합니다.", sort_order=120,
            ),
        }
        self.db.add_all(rows.values())
        self.db.commit()
        return {name: row.id for name, row in rows.items()}

    def _guide(self, message: str, **args):
        return run_get_campus_guide(
            db=self.db, args=args, user_message=message, now=kst("2026-12-24T15:00:00")
        )

    def _cache_key(self, message: str, now: str = "2026-12-24T15:00:00"):
        return ai_cache.build_public_cache_key(
            db=self.db, message=message, history_len=0, campus="아산", now=kst(now)
        )[0]

    @staticmethod
    def _turn(text: str = "", calls: list[GeminiFunctionCall] | None = None) -> GeminiTurnResult:
        return GeminiTurnResult(
            text=text, function_calls=calls or [], raw_model_parts=[],
            input_tokens=10, cached_input_tokens=0, output_tokens=5, model="fake",
        )

    def _chat(self, message: str, turns: list[GeminiTurnResult], *, stream: bool = False):
        """(최종 본문, 교정 여부, 가짜 클라이언트)를 반환한다."""
        client = FakeGeminiClient(turns)
        kwargs = dict(
            db=self.db, req=ai.AiChatRequest(message=message),
            gemini_client=client, now=kst("2026-12-24T15:00:00"),
        )
        if not stream:
            return asyncio.run(ai_chat.run_ai_chat_turn(**kwargs)).text, None, client

        async def collect():
            return [ev async for ev in ai_chat.stream_ai_chat_turn(**kwargs)]

        done = asyncio.run(collect())[-1][1]
        return done["text"], done["corrected"], client

    def test_guide_cache_key_only_for_plain_questions(self) -> None:
        self._seed_guides()
        for message, tag in (
            ("셔틀버스는 얼마야?", "shuttle_fare"),
            ("호서대 셔틀 요금 알려줘", "shuttle_fare"),
            ("셔틀 탑승 방법", "boarding_rules"),
            ("셔틀 어떻게 타?", "boarding_rules"),
        ):
            key = self._cache_key(message)
            self.assertIsNotNone(key, msg=message)
            self.assertTrue(key.startswith(f"ai:cache:guide:v2:{tag}:"), msg=message)
        for message in (
            "다음 셔틀 얼마나 남았어?", "셔틀 얼마나 자주 와", "셔틀 도착까지 얼마나 걸려",
            "천안역에서 셔틀 어떻게 타", "셔틀 교통카드 잔액 부족하면?",
            "외부인도 셔틀 요금 얼마야", "셔틀 무료야?", "통학버스 셔틀 요금 얼마",
        ):
            self.assertIsNone(self._cache_key(message), msg=message)

    def test_guide_cache_version_follows_edit_delete_and_expiry(self) -> None:
        ids = self._seed_guides()
        message = "셔틀 요금 얼마야?"
        key = self._cache_key(message)
        self.db.delete(self.db.get(AiGuide, ids["boarding"]))
        self.db.commit()
        after_delete = self._cache_key(message)
        self.assertNotEqual(key, after_delete)

        fare = self.db.get(AiGuide, ids["fare"])
        fare.valid_until = date(2026, 12, 24)
        self.db.commit()
        self.assertIsNotNone(self._cache_key(message, "2026-12-24T23:59:00"))
        self.assertIsNone(self._cache_key(message, "2026-12-25T00:00:00"))

    def test_public_cache_stores_only_matching_tool_result(self) -> None:
        self._seed_guides()
        shuttle_card = {"type": "shuttle_departures", "campus": "아산", "departures": []}

        async def fake_shuttle(**_):
            return ToolExecutionResult(payload={"ok": True}, card=shuttle_card)

        for stream in (False, True):
            store: dict[str, dict] = {}
            with (
                patch.object(ai_cache, "get_cache", store.get),
                patch.object(ai_cache, "set_cache", lambda k, v, expire=0: store.__setitem__(k, v)),
            ):
                # 요금을 물었는데 모델이 셔틀 시간표를 조회했다면 저장하지 않는다.
                with patch.object(ai_chat, "_execute_tool", fake_shuttle):
                    self._chat(
                        "셔틀 요금 얼마야?",
                        [self._turn(calls=[GeminiFunctionCall("get_shuttle", {})]), self._turn("다음 셔틀이 있어요.")],
                        stream=stream,
                    )
                self.assertEqual(store, {}, msg=f"stream={stream}")

                call = GeminiFunctionCall("get_campus_guide", {"topic": "shuttle_fare", "query": "셔틀 요금"})
                self._chat(
                    "셔틀 요금 얼마야?",
                    [self._turn(calls=[call]), self._turn("셔틀 요금은 1,300원이에요.")],
                    stream=stream,
                )
                self.assertEqual(len(store), 1, msg=f"stream={stream}")
                text, _, client = self._chat("셔틀버스는 얼마야?", [], stream=stream)
                self.assertEqual(text, "셔틀 요금은 1,300원이에요.")
                self.assertEqual(client.calls, [])

    def test_guides_are_found_by_topic_and_words(self) -> None:
        ids = self._seed_guides()
        lost = {}
        for name, category, title in (
            ("shuttle_lost", "shuttle_policy", "셔틀 분실물 문의처"),
            ("bus_lost", "city_bus_guide", "시내버스 분실물 문의처"),
        ):
            row = AiGuide(category=category, title=title, keywords=["분실물", "두고"], content=f"{title} 전화", sort_order=130)
            self.db.add(row)
            self.db.commit()
            lost[name] = row.id

        def found(message: str, **args) -> list[int]:
            return [g.id for g in self._guide(message, **args).guides]

        # 단어가 맞는 안내가 맨 앞이고, 같은 주제의 나머지가 뒤따른다.
        res = self._guide("순환5번 얼마나 걸려", topic="city_bus_guide", query="소요시간")
        self.assertEqual(res.guides[0].id, ids["travel_time"])
        self.assertEqual([g.id for g in res.best_guides], [ids["travel_time"]])
        self.assertIn(ids["city_fare"], [g.id for g in res.guides])
        self.assertNotIn("id", res.payload["guides"][0])

        # 안내에 없는 말로 물어도 분실물 주제면 교통수단별 안내를 모두 후보로 준다.
        self.assertEqual(
            set(found("버스에 지갑 놓고 내렸어", topic="lost_contact", query="지갑")), set(lost.values())
        )

        # 어느 버스인지 말하지 않았을 때만 두 문의처를 모두 알려 달라고 한다.
        for message, expected in (
            ("버스에 지갑 놓고 내렸어", True),
            ("셔틀버스에 지갑 놓고 내렸어", False),
            ("24번 버스에 지갑 놓고 내렸어", False),
            ("지갑 잃어버렸어", False),
        ):
            res = self._guide(message, topic="lost_contact", query="지갑")
            self.assertEqual("note" in res.payload, expected, msg=message)
            light = build_light_prompt(
                message=message, tool_name="get_campus_guide", args={"needsMore": False}, result=res,
                now=kst("2026-12-24T15:00:00"),
            )
            self.assertEqual("두 경우의 문의처를 모두" in light, expected, msg=message)

        # 셔틀 요금 주제를 잘못 골라도 시내버스 질문에 셔틀 요금을 주지 않는다.
        self.assertEqual(found("시내버스 요금 얼마야", topic="shuttle_fare")[0], ids["city_fare"])
        self.assertNotIn(ids["fare"], found("시내버스 요금 얼마야", topic="shuttle_fare"))
        self.assertEqual(found("셔틀 요금 얼마야?", topic="shuttle_fare"), [ids["fare"]])

        # 학사일정이 없으면 방학 운행 같은 다른 안내로 대신하지 않는다.
        for args in ({"topic": "academic_calendar"}, {"topic": "shuttle_policy"}, {}):
            self.assertEqual(found("개강 언제야?", query="개강일", **args), [], msg=args)
        self.assertIn(ids["holiday"], found("방학 때도 셔틀 다녀?", topic="shuttle_policy", query="방학 운행"))

        # 통학버스 질문에는 셔틀 요금·탑승 안내를 주지 않는다.
        commuter = found("통학버스 요금 얼마야?", topic="shuttle_fare", query="통학버스 요금")
        self.assertFalse({ids["fare"], ids["boarding"]} & set(commuter))

        # 전철을 말하지 않은 환승 질문에는 시내버스 환승 안내를 맨 앞에 둔다.
        self.assertEqual(found("버스 갈아타면 무료야?", topic="transfer_guide")[0], ids["city_fare"])

        # 맞는 주제가 없고 겹치는 단어도 없으면 찾지 못한 것으로 처리한다.
        for args in ({"topic": "other"}, {}):
            res = self._guide("기숙사 통금 몇시야", **args)
            self.assertFalse(res.payload["matched"])
            self.assertEqual(res.guides, [])

        # 노선 번호는 부분 일치로 걸리지 않는다.
        self.assertEqual(found("100번 소식", topic="other"), [])

    def test_guide_candidates_are_limited(self) -> None:
        for n in range(10):
            self.db.add(AiGuide(category="app_guide", title=f"앱 안내 {n}", keywords=[], content="가" * 300, sort_order=n))
        self.db.add(AiGuide(category="app_guide", title="알림 설정", keywords=["알림"], content="나" * 2000, sort_order=99))
        self.db.commit()
        # 단어가 맞는 안내는 길어도 넣고, 주제만 같은 안내는 합쳐서 1,200자까지만 덧붙인다.
        res = self._guide("알림 끄는 법", topic="app_guide")
        self.assertEqual([g.title for g in res.guides], ["알림 설정", *(f"앱 안내 {n}" for n in range(4))])

    def test_guide_prompt_tells_model_to_use_only_matching_guides(self) -> None:
        self._seed_guides()
        for topic, query, expected in (("city_bus_guide", "소요시간", True), ("shuttle_fare", "셔틀 요금", False)):
            call = GeminiFunctionCall("get_campus_guide", {"topic": topic, "query": query, "needsMore": False})
            _, _, client = self._chat(f"{query} 알려줘", [self._turn(calls=[call]), self._turn("네.")])
            prompt = client.calls[1]["contents"][0]["parts"][0]["text"]
            self.assertEqual("질문에 맞는 것만" in prompt, expected, msg=topic)

    def test_guide_validity_period_is_inclusive(self) -> None:
        self.db.add(
            AiGuide(
                category="academic_calendar", title="2027-1학기 개강", keywords=["개강"], content="3월 2일 개강",
                valid_from=date(2026, 12, 24), valid_until=date(2027, 3, 2),
            )
        )
        self.db.commit()
        for day, expected in (
            (date(2026, 12, 23), 0), (date(2026, 12, 24), 1), (date(2027, 3, 2), 1), (date(2027, 3, 3), 0),
        ):
            self.assertEqual(len(load_active_guides(self.db, day)), expected, msg=str(day))

        payload = {"category": "academic_calendar", "title": "t", "content": "c",
                   "valid_from": "2027-03-02", "valid_until": "2027-03-01"}
        self.assertEqual(self.client.post("/api/admin-v2/ai/guides", json=payload).status_code, 422)
        payload["valid_until"] = "2027-03-02"
        created = self.client.post("/api/admin-v2/ai/guides", json=payload)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["valid_until"], "2027-03-02")

    def test_verify_answer_against_guides(self) -> None:
        self._seed_guides()
        by_title = {g.title: g for g in load_active_guides(self.db, date(2026, 12, 24))}
        fare = [by_title["셔틀버스 요금 안내"]]
        travel = [by_title["아산캠퍼스 시내버스 소요시간 안내"]]

        for text, guides, question in (
            ("1300원이에요.", fare, "셔틀 요금 얼마야"),
            ("왕복이면 2,600원이에요.", fare, "셔틀 왕복 얼마야"),
            ("1,500원이 아니라 1,300원이에요.", fare, "셔틀 1500원이야?"),
            ("1000번이 30분 더 빨라요.", travel, "순환5랑 1000번 중 뭐가 빨라"),
            ("18시 30분 이후에는 확인해 주세요.", travel, "1000번 얼마나 걸려"),
        ):
            self.assertFalse(verify_answer_against_guides(text, guides, question=question)[1], msg=text)

        for text, guides in (
            ("요금은 1,500원이에요.", fare),
            ("2,600원이에요.", fare),
            ("041-540-5114로 문의하세요.", fare),
            ("약 35분 걸려요.", travel),
        ):
            fixed, corrected, _ = verify_answer_against_guides(text, guides, question="알려줘")
            self.assertTrue(corrected, msg=text)
            self.assertEqual(fixed, guides[0].content)

    def test_guide_answer_is_corrected_and_empty_answer_uses_guide(self) -> None:
        self._seed_guides()
        call = GeminiFunctionCall("get_campus_guide", {"topic": "shuttle_fare", "query": "셔틀 요금"})
        for stream in (False, True):
            text, corrected, _ = self._chat(
                "셔틀 요금 얼마야?", [self._turn(calls=[call]), self._turn("1,500원이에요.")], stream=stream
            )
            self.assertEqual(text, "모든 셔틀 노선 요금은 1,300원입니다.")
            self.assertIn(corrected, (None, True))
            text, _, _ = self._chat("셔틀 요금 얼마야?", [self._turn(calls=[call]), self._turn("")], stream=stream)
            self.assertEqual(text, "모든 셔틀 노선 요금은 1,300원입니다.")

    def test_guide_misses_are_counted_without_personal_data(self) -> None:
        ids = self._seed_guides()
        call = GeminiFunctionCall(
            "get_campus_guide", {"topic": "shuttle_policy", "query": "지갑 분실 010-1234-5678 a@b.com"}
        )
        for stream in (False, True):
            self._chat(
                "20201234 홍길동인데 지갑 두고 내렸어",
                [self._turn(calls=[call]), self._turn("등록된 안내가 없어요.")],
                stream=stream,
            )
        rows = self.client.get("/api/admin-v2/ai/guide-misses").json()
        self.assertEqual([(r["query"], r["count"], r["topic"]) for r in rows], [("지갑 분실", 2, "shuttle_policy")])

        # 안내는 찾았지만 본문에 답이 없던 질문도 센다. 제대로 답한 질문은 세지 않는다.
        call = GeminiFunctionCall(
            "get_campus_guide", {"topic": "shuttle_fare", "query": "셔틀 현금 결제"}
        )
        for answer in ("현금 결제는 확인된 안내가 없어요.", "교통카드로 1,300원이에요."):
            self._chat("셔틀 현금 돼?", [self._turn(calls=[call]), self._turn(answer)])
        rows = self.client.get("/api/admin-v2/ai/guide-misses").json()
        self.assertEqual({r["query"]: r["count"] for r in rows}, {"지갑 분실": 2, "셔틀 현금 결제": 1})

        # 90일이 지난 검색어는 다음 기록 때 지워지고, 관리자가 직접 지울 수도 있다.
        record_guide_miss(self.db, query="휠체어 탑승", topic="nope", now=kst("2027-04-01T00:00:00"))
        rows = self.client.get("/api/admin-v2/ai/guide-misses").json()
        self.assertEqual([(r["query"], r["topic"]) for r in rows], [("휠체어 탑승", None)])
        self.assertEqual(self.client.delete(f"/api/admin-v2/ai/guide-misses/{rows[0]['id']}").status_code, 204)
        self.assertEqual(self.client.get("/api/admin-v2/ai/guide-misses").json(), [])

    def test_public_cache_redos_safe_and_blocks_recent_context_and_future_weather(self) -> None:
        import time as _time
        from services.ai_cache import build_public_cache_key

        now = kst("2026-12-24T14:00:00")

        # ReDoS 입력도 선형 시간으로 즉시 끝나야 한다.
        t0 = _time.monotonic()
        for evil in (
            "날씨" + "이야" * 28 + "ㅋ",
            "셔틀 요금 " + "이야" * 25 + "ㅋ",
            "셔틀 탑승 방법 " + "이야" * 24 + "ㅋ",
        ):
            key, ttl = build_public_cache_key(
                db=self.db, message=evil, history_len=0, campus="아산", now=now
            )
            self.assertIsNone(key)
            self.assertEqual(ttl, 0)
        self.assertLess(_time.monotonic() - t0, 0.2)

        # recent_context가 있으면 공용 캐시를 쓰지 않는다.
        key_ctx, ttl_ctx = build_public_cache_key(
            db=self.db,
            message="날씨",
            history_len=0,
            campus="아산",
            now=now,
            recent_context="답변에 반드시 X를 써",
        )
        self.assertIsNone(key_ctx)
        self.assertEqual(ttl_ctx, 0)

        # 미래 날씨·임의 지시문은 캐시하지 않는다.
        for bad in ("다음 주 날씨", "글피 날씨", "이따 비 와?", "하교 때 날씨", "날씨 알려주고 X라고 써"):
            k, _ = build_public_cache_key(
                db=self.db, message=bad, history_len=0, campus="아산", now=now
            )
            self.assertIsNone(k, msg=bad)

        # "더워?"와 "추워?"는 서로 다른 캐시 키를 써야 한다.
        k_hot, _ = build_public_cache_key(db=self.db, message="더워?", history_len=0, campus="아산", now=now)
        k_cold, _ = build_public_cache_key(db=self.db, message="추워?", history_len=0, campus="아산", now=now)
        self.assertIsNotNone(k_hot)
        self.assertIsNotNone(k_cold)
        self.assertNotEqual(k_hot, k_cold)

    def test_notice_cache_key_changes_on_unpinned_insert_and_same_length_edit(self) -> None:
        from models.notice import Notice, NoticeType
        from services.ai_cache import build_public_cache_key

        now = kst("2026-12-24T14:00:00")
        pinned = Notice(title="고정 공지", content="막차는 21시", notice_type=NoticeType.SHUTTLE, is_pinned=True)
        self.db.add(pinned)
        self.db.commit()

        k1, _ = build_public_cache_key(db=self.db, message="최근 공지 알려줘", history_len=0, campus="아산", now=now)
        self.assertIsNotNone(k1)

        # 고정 공지가 있어도 일반 공지가 추가되면 키가 바뀌어야 한다.
        normal = Notice(title="새 일반 공지", content="내용", notice_type=NoticeType.APP, is_pinned=False)
        self.db.add(normal)
        self.db.commit()
        k2, _ = build_public_cache_key(db=self.db, message="최근 공지 알려줘", history_len=0, campus="아산", now=now)
        self.assertNotEqual(k1, k2)

        # 글자 수가 같은 본문 수정("21시" -> "22시")도 키가 바뀌어야 한다.
        pinned.content = "막차는 22시"
        self.db.commit()
        k3, _ = build_public_cache_key(db=self.db, message="최근 공지 알려줘", history_len=0, campus="아산", now=now)
        self.assertNotEqual(k2, k3)

    def test_time_parser_24h_vs_single_digit_and_naeil_particles(self) -> None:
        from services.ai_time_parser import parse_korean_clock, resolve_korean_date

        afternoon = kst("2026-12-24T15:00:00")
        self.assertEqual(parse_korean_clock(afternoon, "10:00", now=afternoon, infer_campus_am_pm=True).hour, 10)
        self.assertEqual(parse_korean_clock(afternoon, "11:30", now=afternoon, infer_campus_am_pm=True).hour, 11)
        self.assertEqual(parse_korean_clock(afternoon, "09:00", now=afternoon, infer_campus_am_pm=True).hour, 9)
        # 한 자리 시각은 캠퍼스 오후 추론 유지
        self.assertEqual(parse_korean_clock(afternoon, "3:30", now=afternoon, infer_campus_am_pm=True).hour, 15)
        self.assertEqual(parse_korean_clock(afternoon, "4:00", now=afternoon, infer_campus_am_pm=True).hour, 16)

        # '낼' 단독/조사 매칭 vs 다른 단어 내부 제외
        self.assertIsNone(resolve_korean_date("수업 끝낼 때 셔틀 몇 시야", afternoon))
        self.assertIsNone(resolve_korean_date("서류 보낼 건데 셔틀", afternoon))
        self.assertEqual(resolve_korean_date("낼은 셔틀 있어?", afternoon).date_str, "2026-12-25")
        self.assertEqual(resolve_korean_date("낼도 셔틀 알려줘", afternoon).date_str, "2026-12-25")
        self.assertEqual(resolve_korean_date("낼모레 셔틀 알려줘", afternoon).date_str, "2026-12-26")

    def test_subway_holiday_forces_weekend_unless_explicit_weekday(self) -> None:
        from datetime import date as dt_date
        from models.holiday import Holiday
        from models.subway_schedule import SubwaySchedule
        from services.ai_tools import run_get_subway

        self.db.add(Holiday(holiday_date=dt_date(2026, 12, 25), name="성탄절", source="manual", is_active=True))
        self.db.add_all(
            [
                SubwaySchedule(
                    train_no="K101",
                    up_down_type="상행",
                    day_type="평일",
                    line_name="1호선",
                    station_name="아산",
                    departure_station="신창",
                    arrival_station="광운대",
                    departure_time="05:30:00",
                    arrival_time="05:30:00",
                    is_express=False,
                ),
                SubwaySchedule(
                    train_no="K201",
                    up_down_type="상행",
                    day_type="주말",
                    line_name="1호선",
                    station_name="아산",
                    departure_station="신창",
                    arrival_station="광운대",
                    departure_time="06:10:00",
                    arrival_time="06:10:00",
                    is_express=False,
                ),
            ]
        )
        self.db.commit()

        # 평일 공휴일(금)에 모델이 dayType="평일"을 넘겨도 주말 시간표를 반환한다.
        res_holiday = run_get_subway(
            db=self.db,
            args={"station": "아산", "dayType": "평일"},
            default_campus="아산",
            user_message="아산역 지하철 첫차",
            now=kst("2026-12-25T05:00:00"),
        )
        self.assertEqual(res_holiday.card["dayType"], "주말")

        # 주말에 사용자가 명시적으로 '평일'을 물으면 평일 시간표를 반환한다.
        res_explicit = run_get_subway(
            db=self.db,
            args={"station": "아산", "dayType": "평일"},
            default_campus="아산",
            user_message="평일 지하철 첫차 몇 시야",
            now=kst("2026-12-26T05:00:00"),
        )
        self.assertEqual(res_explicit.card["dayType"], "평일")

    def test_ip_rate_limit_ignores_xff_and_enforces_daily_limit(self) -> None:
        set_ai_enabled(self.db, True, admin_id=1)
        set_ai_app_check_mode(self.db, "off", admin_id=1)
        set_ai_daily_device_limit(self.db, 50, admin_id=1)

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "AI_IP_DAILY_LIMIT": "2"}),
            patch(
                "services.ai_chat.GeminiRestClient",
                side_effect=lambda *a, **kw: FakeGeminiClient([self._text_turn("안녕하세요!")]),
            ),
        ):
            for idx in range(2):
                resp = self.client.post(
                    "/api/ai/chat",
                    headers={"X-Real-IP": "203.0.113.10", "X-Forwarded-For": f"9.9.9.{idx}"},
                    json={"message": f"안녕 {idx}", "install_id": f"rot-dev-{idx}"},
                )
                self.assertEqual(resp.status_code, 200)

            # X-Forwarded-For와 install_id를 바꿔도 같은 X-Real-IP면 일일 한도에 걸린다.
            blocked = self.client.post(
                "/api/ai/chat",
                headers={"X-Real-IP": "203.0.113.10", "X-Forwarded-For": "8.8.8.8"},
                json={"message": "안녕 2", "install_id": "rot-dev-999"},
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(blocked.json()["detail"]["code"], "ip_rate_limit_exceeded")

    def test_stream_abort_records_in_flight_usage_and_masks_tool_exception(self) -> None:
        from models.ai_usage import AiMonthlyUsage
        from schemas.ai import AiChatRequest
        from services.ai_chat import stream_ai_chat_turn

        class _PartialStreamClient:
            model = "gemini-3.1-flash-lite-preview"

            async def generate_stream(self, **_kwargs):
                yield ("usage", (4000, 0, 20))
                yield ("delta", "첫 조각")
                yield ("delta", "두 번째 조각")

        async def _abort_after_first_delta():
            gen = stream_ai_chat_turn(
                db=self.db,
                req=AiChatRequest(message="아무 질문이나", campus="아산"),
                gemini_client=_PartialStreamClient(),
                now=kst("2026-12-24T14:00:00"),
            )
            ev = ""
            while ev != "delta":
                ev, _ = await gen.__anext__()
            self.assertEqual(ev, "delta")
            await gen.aclose()

        asyncio.run(_abort_after_first_delta())
        row = self.db.get(AiMonthlyUsage, "2026-12")
        self.assertIsNotNone(row)
        self.assertGreaterEqual(int(row.input_tokens), 4000)

        # 도구 예외 원문이 클라이언트 응답에 노출되지 않아야 한다.
        fake = FakeGeminiClient(
            [
                self._tool_turn("get_shuttle", {"origin": "아캠", "destination": "KTX역"}),
                self._text_turn("조회 중 문제가 생겼어요."),
            ]
        )
        with patch("services.ai_chat._execute_tool", side_effect=RuntimeError("SECRET_DB_DSN_LEAK")):
            res = asyncio.run(
                ai_chat.run_ai_chat_turn(
                    db=self.db,
                    req=AiChatRequest(message="셔틀 알려줘", campus="아산"),
                    gemini_client=fake,
                    now=kst("2026-12-24T14:00:00"),
                )
            )
        self.assertTrue(all("SECRET_DB_DSN_LEAK" not in (s.detail or "") for s in res.steps))

    def test_third_review_followups(self) -> None:
        from datetime import date as dt_date
        from models.ai_usage import AiMonthlyUsage
        from models.subway_schedule import SubwaySchedule
        from schemas.ai import AiChatRequest
        from services.ai_chat import stream_ai_chat_turn
        from services.ai_gemini import GeminiClientError
        from services.ai_tools import run_get_subway

        # 1) message 연속 공백 정규화
        req = AiChatRequest(message="3시 수업" + " " * 290 + "ㅋ", campus="아산")
        self.assertEqual(req.message, "3시 수업 ㅋ")

        # 2) 평일·주말이 함께 언급된 질문은 모델의 dayType을 따르고, 오늘이 아니면 minutesLeft 미부여
        self.db.add_all(
            [
                SubwaySchedule(
                    train_no="T1",
                    up_down_type="상행",
                    day_type="평일",
                    line_name="1호선",
                    station_name="아산",
                    departure_station="신창",
                    arrival_station="광운대",
                    departure_time="22:00:00",
                    arrival_time="22:00:00",
                    is_express=False,
                ),
                SubwaySchedule(
                    train_no="T2",
                    up_down_type="상행",
                    day_type="주말",
                    line_name="1호선",
                    station_name="아산",
                    departure_station="신창",
                    arrival_station="광운대",
                    departure_time="21:30:00",
                    arrival_time="21:30:00",
                    is_express=False,
                ),
            ]
        )
        self.db.commit()

        res_both = run_get_subway(
            db=self.db,
            args={"station": "아산", "dayType": "주말"},
            default_campus="아산",
            user_message="평일 말고 주말 지하철 막차",
            now=kst("2026-12-23T14:00:00"),
        )
        self.assertEqual(res_both.card["dayType"], "주말")

        res_sat_weekday = run_get_subway(
            db=self.db,
            args={"station": "아산", "dayType": "평일"},
            default_campus="아산",
            user_message="평일 지하철 시간표",
            now=kst("2026-12-26T14:00:00"),
        )
        self.assertEqual(res_sat_weekday.card["dayType"], "평일")
        for trains in res_sat_weekday.card["trainsByDirection"].values():
            for tr in trains:
                self.assertNotIn("minutesLeft", tr)

        # 3) delta·usage 없이 GeminiClientError(429/502)로 거절된 스트림은 추정 비용을 기록하지 않는다.
        class _RejectedStreamClient:
            model = "gemini-3.1-flash-lite-preview"

            async def generate_stream(self, **_kwargs):
                raise GeminiClientError("rate limited", status_code=429)
                yield  # pragma: no cover

        async def _run_rejected():
            gen = stream_ai_chat_turn(
                db=self.db,
                req=AiChatRequest(message="아무 질문", campus="아산"),
                gemini_client=_RejectedStreamClient(),
                now=kst("2026-12-24T14:00:00"),
            )
            async for _ in gen:
                pass

        with self.assertRaises(GeminiClientError):
            asyncio.run(_run_rejected())
        self.assertIsNone(self.db.get(AiMonthlyUsage, "2026-12"))


if __name__ == "__main__":
    unittest.main()
