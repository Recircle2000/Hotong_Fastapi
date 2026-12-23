import asyncio
import json
import os
import time
import unittest
from datetime import date, datetime, time as dt_time, timedelta, timezone
from unittest.mock import patch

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

from database import get_db  # noqa: E402
from models import (  # noqa: E402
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
from services.ai_time_parser import (  # noqa: E402
    parse_shuttle_constraints,
    resolve_korean_date,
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

    async def generate(self, *, contents, tool_declarations):
        self.calls.append(
            {
                "contents": json.loads(json.dumps(contents)),
                "tools": [t["name"] for t in tool_declarations],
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
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch("services.ai_chat.GeminiRestClient", side_effect=lambda: FakeGeminiClient([fake_turn])),
        ):
            r1 = self.client.post("/api/ai/chat", json={"message": "안녕", "install_id": "dev-1"})
            r2 = self.client.post("/api/ai/chat", json={"message": "반가워", "install_id": "dev-1"})
            r3 = self.client.post("/api/ai/chat", json={"message": "세 번째", "install_id": "dev-1"})

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.json()["detail"]["code"], "daily_limit_exceeded")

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

        # 동적 도구 주입 확인: 셔틀 단독 질문 -> get_shuttle 1개만 주입
        single_tools = select_tool_declarations("천안아산역 가는 다음 셔틀 알려줘", has_history=False)
        self.assertEqual([t["name"] for t in single_tools], ["get_shuttle"])
        multi_tools = select_tool_declarations("천안아산역 가는 제일 빠른 방법 알려줘", has_history=False)
        self.assertEqual(len(multi_tools), 5)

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


if __name__ == "__main__":
    unittest.main()
