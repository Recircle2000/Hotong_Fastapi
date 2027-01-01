# main.py 수정
from fastapi import FastAPI, Request
from routers import ai, app_auth, app_config, auth, bus, notice, shuttle, subway, emergency_notice, admin_v2, taxi, admin_v2_city_bus, admin_v2_shuttle_delay, admin_v2_holiday, admin_v2_shuttle_timetable, weather
from services.holiday import holiday_sync_enabled, holiday_sync_loop
from services.weather_store import weather_sync_enabled, weather_sync_loop
from fastapi.middleware.cors import CORSMiddleware
import asyncio
from contextlib import asynccontextmanager
from utils.redis_client import REDIS_ENABLED, redis_client
from utils.version import get_server_version_info
from starlette.middleware.sessions import SessionMiddleware
from fastapi.staticfiles import StaticFiles
import os
from sqlalchemy import text
from database import engine


async def check_connections():
    # Redis 연결 확인
    if REDIS_ENABLED:
        try:
            redis_client.ping()
            print("Redis 서버 연결 성공")
        except Exception as e:
            print(f"Redis 서버 연결 실패: {e}")

    # 데이터베이스 연결 확인
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        print("데이터베이스 연결 성공")
    except Exception as e:
        print(f"데이터베이스 연결 실패: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    server_version = get_server_version_info()
    print(
        f"Hotong API 시작: v{server_version.full_version} "
        f"(sha={server_version.git_sha}, built_at={server_version.built_at})"
    )
    # Starlette 1.0에서 on_event가 제거되어 시작/종료 작업을 여기서 모아 실행한다.
    # 순서는 예전 on_event 등록 순서(bus → subway → main)와 같다.
    await bus.startup_event()
    await subway.startup_event()
    await check_connections()
    # 공휴일 동기화는 기동을 막지 않도록 백그라운드에서 돈다. 실패해도 DB의 기존 공휴일로 판단한다.
    holiday_sync_task = asyncio.create_task(holiday_sync_loop()) if holiday_sync_enabled() else None
    # 날씨도 백그라운드에서 받는다. 실패하면 마지막 정상값으로 응답한다.
    weather_sync_task = asyncio.create_task(weather_sync_loop()) if weather_sync_enabled() else None
    yield
    if holiday_sync_task:
        holiday_sync_task.cancel()
    if weather_sync_task:
        weather_sync_task.cancel()
    await bus.shutdown_event()
    await subway.shutdown_event()


# strict_content_type=False: FastAPI 0.132부터 Content-Type이 JSON이 아닌 JSON 본문을
# 거부하는데, 기존 앱 클라이언트가 헤더 없이 보내도 계속 받도록 예전 동작을 유지한다.
app = FastAPI(
    title="Hotong API",
    version=get_server_version_info().full_version,
    lifespan=lifespan,
    strict_content_type=False,
)


@app.middleware("http")
async def add_server_version_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Server-Version"] = get_server_version_info().full_version
    return response

session_secret_key = os.getenv("SESSION_SECRET_KEY") or os.getenv("SECRET_KEY")
if not session_secret_key:
    raise RuntimeError("SESSION_SECRET_KEY or SECRET_KEY environment variable must be set")

app.add_middleware(SessionMiddleware, secret_key=session_secret_key)

# 정적 파일 폴더가 없는 경우 생성
if not os.path.exists("static"):
    os.makedirs("static")

# 정적 파일 제공
app.mount("/static", StaticFiles(directory="static"), name="static")

# API 라우터 등록
app.include_router(auth.router, tags=["Authentication"])
app.include_router(app_auth.router)
app.include_router(app_config.router)
app.include_router(taxi.router)
app.include_router(taxi.websocket_router)
app.include_router(bus.router, tags=["Bus"])
app.include_router(notice.router, tags=["Notices"])
app.include_router(emergency_notice.router)
app.include_router(shuttle.router, prefix="/shuttle", tags=["Shuttle"])
app.include_router(admin_v2.router)
app.include_router(admin_v2_city_bus.router)
app.include_router(admin_v2_shuttle_delay.router)
app.include_router(admin_v2_holiday.router)
app.include_router(admin_v2_shuttle_timetable.router)
app.include_router(subway.router, tags=["Subway"])
app.include_router(weather.router)
app.include_router(ai.router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
def home():
    return {"message": "Welcome to University Transport Service"}


@app.get("/version")
def get_version():
    return get_server_version_info().to_dict()


@app.get("/health")
def health_check():
    # Redis 연결 상태 확인
    # Redis가 꺼져 있으면 ping이 예외를 내서 /health 자체가 500이 되던 것을 unhealthy로 보고한다.
    if not REDIS_ENABLED:
        redis_status = "disabled"
    else:
        try:
            redis_status = "healthy" if redis_client.ping() else "unhealthy"
        except Exception:
            redis_status = "unhealthy"
    
    # 데이터베이스 연결 상태 확인
    db_status = "healthy"
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        db_status = "unhealthy"

    server_version = get_server_version_info()
    return {
        "api": "healthy",
        "redis": redis_status,
        "database": db_status,
        **server_version.to_dict(),
    }
