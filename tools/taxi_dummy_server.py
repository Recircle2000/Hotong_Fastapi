"""택시팟만 더미 데이터로 돌리는 로컬 개발용 서버. 운영에서는 쓰지 않는다.

로컬과 운영이 같은 DB를 쓰므로, 택시 API(`/api/taxi`)와 택시 채팅은 공용 DB 대신
임시 SQLite를 보게 하고 그 안에 더미 팟을 넣는다. 참여·만들기·채팅은 실제 코드로 동작하고,
서버를 다시 켜면 모두 처음 상태로 돌아간다. 운영 스위치(taxi_enabled)는 이 프로세스에서만 켠다.
택시 외의 기능은 평소처럼 공용 DB를 쓴다.

실행: docker compose -f docker-compose.yml -f docker-compose.taxi-dummy.yml up -d --build --no-deps api
"""

import os
import tempfile
import threading
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID, uuid4, uuid5

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import HTTPConnection

# 더미 팟 알림이 실제 기기로 나가지 않게 푸시를 끈다.
os.environ["FIREBASE_CREDENTIALS_B64"] = ""

from services import app_settings  # noqa: E402

# 다른 모듈이 이 함수를 이름으로 가져가기 전에 바꿔야 하므로 main보다 먼저 실행한다.
app_settings.is_taxi_enabled = lambda db: True

from database import SessionLocal, get_db  # noqa: E402
from main import app  # noqa: E402
from models import Base, TaxiLocation, TaxiMessage, TaxiParty, TaxiPartyMember  # noqa: E402
from routers import taxi  # noqa: E402
from services.taxi import KST, generate_meeting_code  # noqa: E402

_LOCATIONS = (
    ("아산캠퍼스", "campus"),
    ("천안캠퍼스", "campus"),
    ("천안아산역", "station"),
    ("천안역", "station"),
    ("천안터미널", "terminal"),
    ("아산터미널", "terminal"),
    ("온양온천역", "station"),
    ("배방역", "station"),
    ("두정역", "station"),
    ("기타 출발", "other"),
    ("기타 도착", "other"),
)
# (출발지, 도착지, 만나는 곳, 출발 시각들). 목록 API가 50개까지만 주므로 하루 합계를 50개 아래로 둔다.
# 아산터미널은 "팟이 없을 때"를 볼 수 있게 비워 둔다.
_ROUTES = (
    ("아산캠퍼스", "천안아산역", "정문 택시승강장", ("08:10", "10:10", "12:10", "14:10", "16:10", "18:10", "18:25", "20:10", "22:10")),
    ("아산캠퍼스", "천안역", "학생회관 앞", ("12:30", "15:00", "18:00", "21:00")),
    ("아산캠퍼스", "천안터미널", "정문 택시승강장", ("11:00", "14:30", "17:50", "19:40")),
    ("아산캠퍼스", "두정역", "도서관 앞", ("10:40", "16:30", "18:20")),
    ("아산캠퍼스", "온양온천역", "정문 택시승강장", ("11:30", "15:40", "18:40")),
    ("아산캠퍼스", "배방역", "기숙사 앞", ("13:00", "17:30", "20:30")),
    ("아산캠퍼스", "천안캠퍼스", "학생회관 앞", ("12:50", "16:50")),
    ("천안아산역", "아산캠퍼스", "1번 출구 앞", ("07:50", "08:20", "09:20", "11:20", "13:20", "17:20", "19:20", "21:20", "23:20")),
    ("천안캠퍼스", "천안터미널", "정문 버스정류장", ("09:30", "12:30", "15:30", "17:30", "21:30")),
    ("천안터미널", "아산캠퍼스", "신세계백화점 앞", ("08:40", "11:40", "18:40", "22:40")),
    ("두정역", "천안캠퍼스", "1번 출구", ("08:30", "13:30", "19:30")),
)
_DUMMY_USERS = UUID("00000000-0000-4000-8000-000000000000")

_db_path = os.path.join(tempfile.mkdtemp(prefix="taxi-dummy-"), "taxi.db")
_engine = create_engine(f"sqlite:///{_db_path}", connect_args={"check_same_thread": False})
Base.metadata.create_all(_engine)
DummySession = sessionmaker(autocommit=False, autoflush=False, bind=_engine)

_seed_lock = threading.Lock()
_seeded_days: set[date] = set()


def _seed_day(db: Session, day: date) -> None:
    ids = {location.name: location.id for location in db.query(TaxiLocation)}
    for departure, destination, meeting_place, times in _ROUTES:
        for index, clock in enumerate(times):
            party_id = uuid4()
            members = index % 3 + 1
            users = [uuid5(_DUMMY_USERS, f"{party_id}:{n}") for n in range(members)]
            db.add(
                TaxiParty(
                    id=party_id,
                    client_request_id=uuid4(),
                    meeting_code=generate_meeting_code(),
                    owner_id=users[0],
                    departure_location_id=ids[departure],
                    destination_location_id=ids[destination],
                    departure_summary=meeting_place,
                    member_note="더미 팟이에요.",
                    # SQLite는 시간대를 버리고 서비스는 UTC로 읽으므로 UTC로 바꿔 넣는다.
                    departure_at=datetime.combine(day, time.fromisoformat(clock), KST).astimezone(timezone.utc),
                    max_members=4,
                )
            )
            db.flush()
            for number, user_id in enumerate(users):
                db.add(
                    TaxiPartyMember(party_id=party_id, user_id=user_id, anonymous_number=number or None)
                )
            db.add(TaxiMessage(party_id=party_id, message_type="system", content="택시팟이 만들어졌습니다."))
    db.commit()


def _ensure_seeded() -> None:
    """오늘과 내일의 더미 팟을 채운다. 켜 둔 채 날짜가 바뀌어도 새 날짜가 채워진다."""
    today = datetime.now(KST).date()
    with _seed_lock:
        with DummySession() as db:
            if not _seeded_days:
                db.add_all(
                    TaxiLocation(name=name, category=category, sort_order=order)
                    for order, (name, category) in enumerate(_LOCATIONS, start=1)
                )
                db.commit()
            for day in (today, today + timedelta(days=1)):
                if day not in _seeded_days:
                    _seed_day(db, day)
                    _seeded_days.add(day)


def _get_db_by_path(connection: HTTPConnection):
    is_taxi = connection.url.path.startswith("/api/taxi")
    if is_taxi:
        _ensure_seeded()
    with (DummySession if is_taxi else SessionLocal)() as db:
        yield db


app.dependency_overrides[get_db] = _get_db_by_path
taxi.SessionLocal = DummySession  # 채팅 웹소켓은 세션을 직접 연다.
