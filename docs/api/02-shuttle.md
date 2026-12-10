# 02. 셔틀버스

[← 목차](README.md)

모든 경로는 `/shuttle` 접두사를 가진다 (`main.py` 에서 `prefix="/shuttle"` 로 등록). 소스는 전부 [routers/shuttle.py](../../routers/shuttle.py).

- 조회 API 14개: 인증 없음. 플러터 앱과 admin-v2 SPA가 함께 쓴다.
- 관리 API 11개: 관리자 JWT 필요(`get_current_admin`). admin-v2 SPA의 `frontend-admin/src/lib/shuttleApi.ts` 가 [`POST /auth/token/refresh`](01-auth.md#post-authtokenrefresh) 로 받은 토큰을 붙여 호출한다.

## 엔드포인트 목록

### 조회 (인증 없음)

| 메서드 | 경로 | 용도 | 앱 사용 |
|---|---|---|---|
| GET | [`/shuttle/routes`](#get-shuttleroutes) | 노선 목록 | 예 |
| GET | [`/shuttle/routes/{route_id}/stations`](#get-shuttleroutesroute_idstations) | 노선의 정류장 순서 | 예 |
| GET | [`/shuttle/stations`](#get-shuttlestations) | 활성 정류장 목록 | 예 |
| GET | [`/shuttle/stations/route-memberships`](#get-shuttlestationsroute-memberships) | 정류장별 경유 노선 ID | 예 |
| GET | [`/shuttle/stations/{station_id}/schedules`](#get-shuttlestationsstation_idschedules) | 정류장의 전체 도착 시간(유형 무관) | 예 |
| GET | [`/shuttle/stations/{station_id}/schedules-by-date`](#get-shuttlestationsstation_idschedules-by-date) | 정류장의 해당 날짜 도착 시간 | 예 |
| GET | [`/shuttle/schedules`](#get-shuttleschedules) | 노선+유형별 회차 목록 | 아니오 (admin-v2) |
| GET | [`/shuttle/schedules-by-date`](#get-shuttleschedules-by-date) | 노선의 해당 날짜 회차 목록 | 예 |
| GET | [`/shuttle/schedules/{schedule_id}/stops`](#get-shuttleschedulesschedule_idstops) | 회차의 정류장별 도착 시간 | 예 |
| GET | [`/shuttle/schedule-type-by-date`](#get-shuttleschedule-type-by-date) | 해당 날짜의 운행 유형 이름 | 예 |
| GET | [`/shuttle/schedule-types`](#get-shuttleschedule-types) | 운행 유형 목록 | 아니오 (admin-v2) |
| GET | [`/shuttle/schedule-exceptions`](#get-shuttleschedule-exceptions) | 예외 운행 기간 목록 | 아니오 (admin-v2) |
| GET | [`/shuttle/journey-destinations`](#get-shuttlejourney-destinations) | 출발지에서 갈 수 있는 도착지 | 예 |
| GET | [`/shuttle/journeys`](#get-shuttlejourneys) | 출발지→도착지 직행 여정 | 예 |

### 관리 (관리자 JWT)

| 메서드 | 경로 | 용도 |
|---|---|---|
| POST | [`/shuttle/admin/schedule-types`](#post-shuttleadminschedule-types) | 운행 유형 생성 |
| PUT | [`/shuttle/admin/schedule-types/{schedule_type}`](#put-shuttleadminschedule-typesschedule_type) | 운행 유형 수정 |
| DELETE | [`/shuttle/admin/schedule-types/{schedule_type}`](#delete-shuttleadminschedule-typesschedule_type) | 운행 유형 삭제 |
| POST | [`/shuttle/admin/schedules`](#post-shuttleadminschedules) | 회차 생성 |
| PUT | [`/shuttle/admin/schedules/{schedule_id}`](#put-shuttleadminschedulesschedule_id) | 회차 수정 |
| DELETE | [`/shuttle/admin/schedules/{schedule_id}`](#delete-shuttleadminschedulesschedule_id) | 회차 삭제 |
| POST | [`/shuttle/admin/schedule-exceptions`](#post-shuttleadminschedule-exceptions) | 예외 기간 생성 |
| PUT | [`/shuttle/admin/schedule-exceptions/{exception_id}`](#put-shuttleadminschedule-exceptionsexception_id) | 예외 기간 수정 |
| DELETE | [`/shuttle/admin/schedule-exceptions/{exception_id}`](#delete-shuttleadminschedule-exceptionsexception_id) | 예외 기간 삭제 |
| POST | [`/shuttle/admin/clear-cache`](#post-shuttleadminclear-cache) | Redis 전체 키 삭제 |
| POST | [`/shuttle/cache/invalidate`](#post-shuttlecacheinvalidate) | 패턴으로 Redis 키 삭제 |

정류장 자체의 생성·수정·삭제와 시간표 일괄 등록은 [admin-v2](07-admin-v2.md) 에 있다.

---

## 데이터 모델

```mermaid
erDiagram
    shuttle_routes ||--o{ schedules : "route_id"
    schedules ||--o{ schedule_stops : "schedule_id (cascade)"
    shuttle_stations ||--o{ schedule_stops : "station_id"
    schedule_types ||--o{ schedule_exceptions : "schedule_type"
    schedule_types ||..o{ schedules : "schedule_type (문자열 일치, FK 아님)"

    shuttle_routes {
        int id PK
        string route_name
        enum direction "UP | DOWN"
        string description
    }
    shuttle_stations {
        int id PK
        string name
        double latitude
        double longitude
        string description
        string image_url
        bool is_active
    }
    schedules {
        int id PK
        int route_id FK
        string schedule_type
        time start_time
        time end_time
    }
    schedule_stops {
        int id PK
        int schedule_id FK
        int station_id FK
        time arrival_time
        int stop_order
    }
    schedule_types {
        int id PK
        string schedule_type UK "코드 (예: Weekday)"
        string schedule_type_name UK "표시명"
        bool is_activate
    }
    schedule_exceptions {
        int id PK
        date start_date
        date end_date
        string schedule_type FK
        string reason
        bool is_activate
        bool include_weekday
        bool include_weekday_friday
        bool include_saturday
        bool include_sunday
        bool include_holiday
    }
```

- **회차(schedule)** = 한 노선에서 한 번 출발하는 버스 한 대. 회차마다 정류장별 도착 시각(`schedule_stops`)이 따로 있다.
- 노선과 정류장의 관계는 `schedule_stops` 로 결정된다. 조회 API는 `shuttle_station_routes` 테이블을 쓰지 않는다.

---

## 핵심 원리 1 — 날짜로 운행 유형 결정

"오늘 어떤 시간표가 적용되는가"를 정하는 함수 `resolve_schedule_type(db, date)` ([routers/shuttle.py:77](../../routers/shuttle.py)). `*-by-date`, `journey*`, `schedule-type-by-date` 가 모두 이 함수를 거친다.

```mermaid
flowchart TD
    S[날짜 입력] --> C{Redis<br/>resolved_schedule_type:날짜}
    C -- 있음 --> R[캐시 값 반환]
    C -- 없음 --> W[요일로 기본 유형 결정]
    W --> W1["월~목 → Weekday<br/>금 → Weekday_friday<br/>토 → Saturday<br/>일 → Holiday"]
    W1 --> H{공휴일인가?<br/>holidays 테이블, is_active = true}
    H -- 예 --> H1[기본 유형 = Holiday]
    H -- 아니오 --> E
    H1 --> E[해당 날짜를 포함하는 활성 예외 조회<br/>schedule_exceptions ⨝ schedule_types<br/>둘 다 is_activate = true]
    E --> F{기간이 짧은 예외부터<br/>요일 플래그가 오늘에 해당하는가?}
    F -- 예 --> X[예외의 schedule_type 채택]
    F -- 아니오/예외 없음 --> B[기본 유형 채택]
    B --> A{schedule_types 에<br/>해당 유형이 활성인가?}
    A -- 아니오 --> N[404 Schedule type ... is not active]
    A -- 예 --> K
    X --> K[Redis에 24시간 캐시 후 반환]
```

**예외의 요일 플래그 판정 순서** — 위에서부터 처음 맞는 조건 하나만 본다.

| 순서 | 조건 | 확인하는 플래그 |
|---|---|---|
| 1 | 토요일 | `include_saturday` |
| 2 | 일요일 | `include_sunday` |
| 3 | 월~금 공휴일 | `include_holiday` |
| 4 | 금요일 | `include_weekday_friday` |
| 5 | 그 외 (월~목 평일) | `include_weekday` |

**월~금 공휴일은 요일 칸이 아니라 `include_holiday`** 를 본다. 예전에는 금요일 공휴일이 `include_weekday_friday` 를 봐서, 방학 예외(평일·금요일 운행)가 걸린 성탄절에 방학 시간표가 나왔다. 토·일은 공휴일이어도 그 요일 칸을 본다.

같은 날짜에 걸리는 예외가 여러 개면 **기간(`end_date - start_date`)이 짧은 것부터, 같으면 `id` 가 큰(나중에 만든) 것부터** 보고, 처음 플래그가 맞는 것을 쓴다. 방학 같은 긴 예외 위에 하루짜리 예외를 얹으면 그날은 하루짜리가 적용된다.

**공휴일 데이터**: `holidays` 테이블([services/holiday.py](../../services/holiday.py)). 앱이 켜지면 날짜별 일정 캐시를 한 번 비우고, 30초 뒤부터 하루에 한 번 한국천문연구원 특일정보 API(`getRestDeInfo`, `API_KEY` 사용)로 올해와 다음 해를 받아 `source = 'kasi'` 행을 맞춘다. 대체·임시공휴일은 관보 공포 뒤에야 API에 올라오므로 매일 다시 받는다. API가 실패하면 기존 행으로 계속 판단한다. 관리자는 `source = 'manual'` 행을 넣거나 아무 행이나 끌 수 있고(`is_active = false`), 동기화는 이 둘을 건드리지 않는다. 관리 API는 [07-admin-v2.md](07-admin-v2.md#공휴일) 참고. `HOLIDAY_SYNC_ENABLED=false` 면 동기화를 돌리지 않는다. 연도별 공휴일 날짜는 Redis `holidays:v1:{연도}` 에 24시간 캐시한다.

**스키마 누락 대비**: `schedule_exceptions` 테이블이나 `include_weekday_friday` 컬럼이 없으면 경고 로그만 남기고 예외 없이 진행한다. `schedule_types` 테이블이 없으면 `503 schedule_types schema is missing. Run \`alembic upgrade head\`.`

---

## 핵심 원리 2 — Redis 캐시

조회 API는 대부분 "캐시 확인 → 없으면 DB 조회 → 캐시에 저장" 구조다. Redis가 꺼져 있으면(`REDIS_ENABLED=false`) 매번 DB를 조회한다.

```mermaid
sequenceDiagram
    participant C as 앱 / admin-v2
    participant API as FastAPI
    participant R as Redis
    participant DB as Postgres

    C->>API: GET /shuttle/...
    API->>R: GET cache_key
    alt 캐시 적중
        R-->>API: JSON
        API-->>C: 200 (DB 조회 없음)
    else 캐시 없음
        API->>DB: 조회
        DB-->>API: 결과
        API->>R: SET cache_key (TTL 24시간)
        API-->>C: 200
    end

    Note over C,DB: 관리자가 시간표를 바꾸면
    C->>API: POST/PUT/DELETE /shuttle/admin/...
    API->>DB: 변경 + commit
    API->>R: SCAN 패턴 → DEL (관련 키만)
    API-->>C: 200/201
```

### 캐시 키

| 키 패턴 | 채우는 API | TTL |
|---|---|---|
| `routes:{route_id\|all}` | GET /routes | 24h |
| `route_stations:{route_id}:all` | GET /routes/{id}/stations | **만료 없음** |
| `stations:active:{station_id\|all}` | GET /stations | 24h |
| `station_route_memberships:active` | GET /stations/route-memberships | 24h |
| `station_schedules:{station_id}` | GET /stations/{id}/schedules | 24h |
| `station_schedules:{station_id}:{date}` | GET /stations/{id}/schedules-by-date | 24h |
| `schedules:{route_id}:{schedule_type}` | GET /schedules | 24h |
| `schedules-by-date:{route_id}:{date}` | GET /schedules-by-date | 24h |
| `schedule_stops:{schedule_id}` | GET /schedules/{id}/stops | 24h |
| `schedule_types` | GET /schedule-types | 24h |
| `schedule_exceptions` | GET /schedule-exceptions | 24h |
| `resolved_schedule_type:{date}` | `resolve_schedule_type` | 24h |
| `shuttle_journey_destinations:v6:{origin}:{date}` | GET /journey-destinations | 24h |
| `shuttle_journeys:v6:{origin}:{dest}:{date}` | GET /journeys | 24h |

> **실제로는 저장되지 않는 두 키**: `shuttle_journeys:v6:*` 와 `schedule_exceptions` 는 캐시에 넣으려는 값에 `time`·`date` 객체가 그대로 들어 있다. `set_cache` 의 `json.dumps` 가 실패하고 그 예외를 삼키므로(`utils/redis_client.py:32`, 로그에 `Redis 캐싱 오류` 출력) 이 두 API는 매번 DB를 조회한다. 응답 자체는 정상이다. 나머지 키는 값을 문자열로 바꿔 넣으므로 정상적으로 캐시된다.

### 쓰기 API별 무효화 범위

| 쓰기 대상 | 삭제하는 키 패턴 |
|---|---|
| 회차 생성·수정·삭제 | `schedules:*`, `schedules-by-date:*`, `station_schedules:*`, `schedule_stops:*`, `station_route_memberships:*`, `route_stations:*`, `shuttle_journey_destinations:v6:*`, `shuttle_journeys:v6:*` |
| 운행 유형 생성·삭제 | `schedule_types`, `resolved_schedule_type:*`, `shuttle_journey_destinations:v6:*`, `shuttle_journeys:v6:*` |
| 운행 유형 수정 | 위 + `schedules-by-date:*`, `schedule_exceptions` |
| 예외 기간 생성·수정·삭제 | `schedule_exceptions`, `schedules-by-date:*`, `resolved_schedule_type:*`, `shuttle_journey_destinations:v6:*`, `shuttle_journeys:v6:*` |

### 공통 헬퍼 `get_or_set_cache` 의 동작

`/routes`, `/stations`, `/schedules`, `/schedule-types`, `/stations/{id}/schedules` 가 쓰는 헬퍼([routers/shuttle.py:65](../../routers/shuttle.py))는 **DB 결과가 비어 있으면 `404 데이터 없음`** 을 낸다. 빈 배열을 200으로 돌려주지 않는다.

---

## 핵심 원리 3 — 논리 정류장 묶기 (여정 검색)

같은 장소인데 방향·용도에 따라 정류장 행이 나뉘어 있는 경우, 여정 검색에서는 하나로 취급한다.

| 실제 정류장 이름 | 논리 이름 |
|---|---|
| `아산캠퍼스 [출발]`, `아산캠퍼스 [도착]` | `아산캠퍼스` |
| `천안캠퍼스 [출발]`, `천안캠퍼스 [도착]` | `천안캠퍼스` |
| `천안 충무병원`, `천안 충무병원 맞은편` | `천안 충무병원` |
| 이름 끝이 `(천캠방향)`, `[아캠방향]`, `(천안방향)`, `[아산방향]` 등 | 접미사를 뗀 이름 |

- 출발지·도착지로 받은 `station_id` 를 논리 이름으로 바꾼 뒤, 같은 논리 이름을 가진 **모든 활성 정류장 ID**로 검색한다.
- **캠퍼스 제약**: 논리 이름이 `아산캠퍼스` 또는 `천안캠퍼스` 인 정류장을 "캠퍼스"로 본다. 출발지와 도착지 중 **적어도 하나는 캠퍼스**여야 한다. 중간 정류장끼리의 이동은 검색할 수 없다.

---

## 앱 화면별 호출 흐름

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant API as FastAPI

    Note over App: 셔틀 노선 선택 화면 (ShuttleViewModel)
    App->>API: GET /shuttle/routes
    App->>API: GET /shuttle/schedule-type-by-date?date=오늘
    Note over App: 노선·날짜 선택
    App->>API: GET /shuttle/schedules-by-date?route_id=&date=
    Note over App: 404면 "운행 없음"으로 표시
    Note over App: 회차 탭
    App->>API: GET /shuttle/schedules/{schedule_id}/stops
    App->>API: GET /shuttle/routes/{route_id}/stations

    Note over App: 출발지·도착지로 찾기
    App->>API: GET /shuttle/stations
    App->>API: GET /shuttle/journey-destinations?origin_station_id=&date=
    App->>API: GET /shuttle/journeys?origin_station_id=&destination_station_id=&date=

    Note over App: 정류장 지도 (ShuttleStationMapView)
    par 동시에
        App->>API: GET /shuttle/stations
        App->>API: GET /shuttle/routes
        App->>API: GET /shuttle/stations/route-memberships
    end

    Note over App: 홈 "곧 출발" / 주변 정류장
    App->>API: GET /shuttle/stations/{station_id}/schedules-by-date?date=
    App->>API: GET /shuttle/routes?route_id= (노선명 조회)
```

---

## GET /shuttle/routes

- **소스**: [routers/shuttle.py:734](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchRoutes()` / `fetchRouteName()` — `lib/features/shuttle/repository/shuttle_repository.dart:13`

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `route_id` | int | 아니오 | 지정하면 해당 노선 1건만 |

**응답 200**: `RouteResponse[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | 노선 ID |
| `route_name` | string | 노선명 |
| `direction` | string | `UP` 또는 `DOWN` |

```json
[
  { "id": 1, "route_name": "아산캠퍼스 → 천안캠퍼스", "direction": "UP" }
]
```

**에러**: 404 `데이터 없음` — 노선이 하나도 없거나 `route_id` 에 해당하는 노선이 없음

---

## GET /shuttle/routes/{route_id}/stations

노선이 지나는 정류장을 순서대로 반환한다.

- **소스**: [routers/shuttle.py:664](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchRouteStations()` — `shuttle_repository.dart:99`

**응답 200**: `RouteStationResponse[]`

| 필드 | 타입 |
|---|---|
| `stop_order` | int |
| `station_id` | int |
| `station_name` | string |

**동작**: 회차마다 서는 정류장이 다를 수 있으므로, 그 노선의 회차 중 **활성 정류장을 가장 많이 지나는 회차** 하나를 기준으로 삼는다(동률이면 `start_time` 이 빠른 것, 그다음 ID가 작은 것). 그 회차의 활성 정류장을 `stop_order` 순으로 돌려준다.

- 노선에 회차가 없으면 빈 배열 `[]` (200).
- 캐시에 **만료 시간이 없다**. 회차를 생성·수정·삭제할 때만 지워진다.

**에러**: 404 `Route with id {route_id} not found`

---

## GET /shuttle/stations

활성(`is_active = true`) 정류장 목록.

- **소스**: [routers/shuttle.py:605](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchStations()` — `shuttle_repository.dart:81`

**쿼리 파라미터**: `station_id` (int, 선택)

**응답 200**: `StationResponse[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `name` | string | |
| `latitude` | float | |
| `longitude` | float | |
| `description` | string \| null | |
| `image_url` | string \| null | |

**에러**: 404 `데이터 없음` — 활성 정류장이 없거나 `station_id` 가 없거나 비활성

---

## GET /shuttle/stations/route-memberships

각 활성 정류장이 어느 노선들에 속하는지.

- **소스**: [routers/shuttle.py:627](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchStationRouteMemberships()` — `shuttle_repository.dart:118` (정류장 지도에서 노선별 필터에 사용)

**응답 200**

```json
[
  { "station_id": 3, "route_ids": [1, 2] },
  { "station_id": 4, "route_ids": [1] }
]
```

**동작**: `schedule_stops ⨝ schedules ⨝ shuttle_stations` 에서 `(station_id, route_id)` 쌍을 중복 없이 뽑아 정류장별로 묶는다. 어떤 회차에도 포함되지 않은 정류장은 결과에 나오지 않는다. 결과가 없으면 `[]`.

---

## GET /shuttle/stations/{station_id}/schedules

정류장을 지나는 **모든 운행 유형의** 도착 시각. 날짜를 고려하지 않는다.

- **소스**: [routers/shuttle.py:562](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchStationSchedules()` — `shuttle_repository.dart:228` (주변 정류장 화면)

**응답 200**: `StationScheduleResponse[]` — 정렬: `route_id` → 회차 `start_time` → `stop_order`

| 필드 | 타입 | 설명 |
|---|---|---|
| `schedule_id` | int | 회차 ID |
| `route_id` | int | |
| `station_name` | string | |
| `arrival_time` | time (`HH:MM:SS`) | 이 정류장 도착 시각 |
| `stop_order` | int | |
| `schedule_type` | string | 이 회차의 운행 유형 코드 |

**에러**: 404 `데이터 없음` — 이 정류장을 지나는 회차가 없음 (정류장 자체가 없는 경우 포함)

---

## GET /shuttle/stations/{station_id}/schedules-by-date

정류장의 **해당 날짜에 적용되는** 도착 시각.

- **소스**: [routers/shuttle.py:1435](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchStationSchedulesByDate()` — `shuttle_repository.dart:208` (홈 "곧 출발", 주변 정류장)

**쿼리 파라미터**: `date` (date `YYYY-MM-DD`, 필수)

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `schedule_type` | string | 적용된 유형 코드 |
| `schedule_type_name` | string | 유형 표시명 |
| `date` | date | 요청한 날짜 |
| `station_id` | int | |
| `station_name` | string | |
| `schedules` | `StationScheduleResponse[]` | 위 API와 같은 형식. 없으면 `[]` |

```json
{
  "schedule_type": "Weekday",
  "schedule_type_name": "평일",
  "date": "2026-10-09",
  "station_id": 3,
  "station_name": "천안아산역",
  "schedules": [
    { "schedule_id": 120, "route_id": 1, "station_name": "천안아산역",
      "arrival_time": "08:20:00", "stop_order": 2, "schedule_type": "Weekday" }
  ]
}
```

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 404 | `Station with id {id} not found` | 정류장 없음 (비활성 정류장은 조회됨) |
| 404 | `Schedule type '...' is not active for date ...` | 그 날의 유형이 비활성 |
| 422 | (검증 오류) | `date` 누락·형식 오류 |

---

## GET /shuttle/schedules

노선 + 운행 유형 코드로 회차 목록 조회.

- **소스**: [routers/shuttle.py:446](../../routers/shuttle.py)
- **호출처**: admin-v2 (`shuttleApi.ts`). 앱 미사용.

**쿼리 파라미터**

| 이름 | 타입 | 필수 |
|---|---|---|
| `route_id` | int | 예 |
| `schedule_type` | string | 예 |

**응답 200**: `ScheduleResponse[]`

| 필드 | 타입 |
|---|---|
| `id` | int |
| `route_id` | int |
| `schedule_type` | string |
| `start_time` | time |
| `end_time` | time |

**에러**: 404 `데이터 없음` — 조건에 맞는 회차 없음

---

## GET /shuttle/schedules-by-date

노선의 해당 날짜 회차 목록. 운행 유형은 서버가 날짜로 결정한다.

- **소스**: [routers/shuttle.py:465](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchSchedulesByDate()` — `shuttle_repository.dart:32`

**쿼리 파라미터**: `route_id` (int, 필수), `date` (date, 필수)

**응답 200** (`response_model` 미지정)

```json
{
  "schedule_type": "Weekday",
  "schedule_type_name": "평일",
  "date": "2026-10-09",
  "schedules": [
    { "id": 120, "route_id": 1, "schedule_type": "Weekday",
      "start_time": "08:00:00", "end_time": "08:50:00" }
  ]
}
```

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 404 | `No schedules found for route {id} on {date} (type: {type})` | 그 날 그 노선에 회차 없음 |
| 404 | `Schedule type '...' is not active for date ...` | 유형 비활성 |

앱은 404를 오류가 아니라 "운행 없음"(`null`)으로 처리한다.

---

## GET /shuttle/schedules/{schedule_id}/stops

회차 하나의 정류장별 도착 시각.

- **소스**: [routers/shuttle.py:510](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchScheduleStops()` — `shuttle_repository.dart:57`

**응답 200**: `ScheduleStopResponse[]` — `stop_order` 오름차순

| 필드 | 타입 |
|---|---|
| `station_id` | int |
| `arrival_time` | time |
| `stop_order` | int |
| `station_name` | string |

**에러**: 404 `No stops found for schedule {id}` — 앱은 `null` 로 처리

---

## GET /shuttle/schedule-type-by-date

- **소스**: [routers/shuttle.py:499](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchScheduleTypeByDate()` — `shuttle_repository.dart:193`

**쿼리 파라미터**: `date` (date, 필수)

**응답 200**

```json
{ "schedule_type_name": "평일" }
```

**에러**: 404 `Schedule type '...' is not active for date ...` / 503 스키마 누락. 앱은 200이 아니면 `null` 로 처리한다.

---

## GET /shuttle/schedule-types

- **소스**: [routers/shuttle.py:756](../../routers/shuttle.py)
- **호출처**: admin-v2. 앱 미사용.

**응답 200**: `ScheduleTypeResponse[]` (비활성 포함 전체)

| 필드 | 타입 | 설명 |
|---|---|---|
| `schedule_type` | string | 코드 (예: `Weekday`) |
| `schedule_type_name` | string | 표시명 |
| `is_activate` | boolean | |

**에러**: 404 `데이터 없음`

---

## GET /shuttle/schedule-exceptions

- **소스**: [routers/shuttle.py:1147](../../routers/shuttle.py)
- **호출처**: admin-v2. 앱 미사용.

**응답 200**: `ScheduleExceptionResponse[]` — `start_date` 내림차순

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `start_date`, `end_date` | date | 적용 기간(양 끝 포함) |
| `schedule_type` | string | 이 기간에 적용할 유형 코드 |
| `schedule_type_name` | string \| null | |
| `reason` | string \| null | 사유 |
| `is_activate` | boolean | |
| `include_weekday` | boolean | 월~목 평일에 적용 |
| `include_weekday_friday` | boolean | 금요일에 적용 |
| `include_saturday` | boolean | 토요일에 적용 |
| `include_sunday` | boolean | 일요일에 적용 |
| `include_holiday` | boolean | 월~금 공휴일에 적용 |

결과가 없으면 `[]`.

---

## GET /shuttle/journey-destinations

선택한 출발지에서 그 날 갈 수 있는 도착지 목록.

- **소스**: [routers/shuttle.py:232](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchJourneyDestinations()` — `shuttle_repository.dart:141`

**쿼리 파라미터**

| 이름 | 타입 | 필수 |
|---|---|---|
| `origin_station_id` | int | 예 |
| `date` | date | 예 |

**응답 200**

```json
[
  { "station_id": 1, "station_name": "아산캠퍼스" },
  { "station_id": 7, "station_name": "천안캠퍼스" }
]
```

**동작**

1. 출발지를 논리 정류장 그룹으로 확장한다.
2. 그 날의 운행 유형 회차 중, 출발지 그룹의 정류장을 지나고 **그 뒤에(`stop_order` 가 더 큰)** 서는 활성 정류장을 모은다.
3. 도착지도 논리 이름으로 묶는다. 같은 그룹에서는 **ID가 가장 작은 정류장**을 대표로 쓰고 이름은 논리 이름으로 바꾼다.
4. 출발지가 캠퍼스가 아니면, 도착지는 캠퍼스만 남긴다.
5. 이름 → ID 순으로 정렬.

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 404 | `Active station with id {id} not found` | 출발지가 없거나 비활성 |
| 404 | `Schedule type '...' is not active for date ...` | 유형 비활성 |

---

## GET /shuttle/journeys

출발지와 도착지를 **같은 회차에서 순서대로** 지나는 직행 여정 목록. 환승은 계산하지 않는다.

- **소스**: [routers/shuttle.py:320](../../routers/shuttle.py)
- **앱 호출 위치**: `ShuttleRepository.fetchJourneys()` — `shuttle_repository.dart:169`

**쿼리 파라미터**

| 이름 | 타입 | 필수 |
|---|---|---|
| `origin_station_id` | int | 예 |
| `destination_station_id` | int | 예 |
| `date` | date | 예 |

**응답 200**: `JourneySearchResponse`

| 필드 | 타입 | 설명 |
|---|---|---|
| `schedule_type` | string | 적용 유형 코드 |
| `schedule_type_name` | string | |
| `date` | date | |
| `origin_station_id` | int | 요청한 ID 그대로 |
| `origin_station_name` | string | **논리 이름** |
| `destination_station_id` | int | 요청한 ID 그대로 |
| `destination_station_name` | string | **논리 이름** |
| `journeys` | array | 아래 항목. `origin_arrival_time` → `schedule_id` 오름차순 |

`journeys[]` 항목

| 필드 | 타입 | 설명 |
|---|---|---|
| `schedule_id` | int | 회차 ID |
| `route_id` | int | |
| `route_name` | string | |
| `origin_arrival_time` | time | 출발지 도착(=탑승) 시각 |
| `destination_arrival_time` | time | 도착지 도착 시각 |
| `origin_stop_order` | int | |
| `destination_stop_order` | int | |
| `duration_minutes` | int | 소요 시간(분). 자정을 넘기면 24시간을 더해 계산 |
| `intermediate_stop_count` | int | 사이에 실제로 서는 정류장 수. 그 회차가 서지 않는 정류장(시간표 빈 칸)은 세지 않는다 |

```json
{
  "schedule_type": "Weekday",
  "schedule_type_name": "평일",
  "date": "2026-10-09",
  "origin_station_id": 3,
  "origin_station_name": "천안아산역",
  "destination_station_id": 1,
  "destination_station_name": "아산캠퍼스",
  "journeys": [
    {
      "schedule_id": 120, "route_id": 2, "route_name": "천안 → 아산",
      "origin_arrival_time": "08:20:00", "destination_arrival_time": "08:45:00",
      "origin_stop_order": 2, "destination_stop_order": 5,
      "duration_minutes": 25, "intermediate_stop_count": 2
    }
  ]
}
```

**동작**

- 출발지·도착지를 각각 논리 그룹으로 확장해 검색한다.
- 한 회차에서 도착지 그룹의 정류장이 여러 번 걸리면, **`stop_order` 가 가장 작은(먼저 도착하는) 것** 하나만 남긴다. 회차당 여정은 최대 1건.
- 조건에 맞는 회차가 없으면 `journeys: []` (200).

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 400 | `Origin and destination stations must be different` | 두 ID가 같거나, 같은 논리 정류장에 속함 |
| 400 | `Intermediate stops can only be used for campus-bound journeys` | 출발지·도착지 둘 다 캠퍼스가 아님 |
| 404 | `Active station with id {id} not found` | 출발지 또는 도착지가 없거나 비활성 |
| 404 | `Schedule type '...' is not active for date ...` | 유형 비활성 |

---

# 관리 API

공통: `Authorization: Bearer <관리자 JWT>`. 인증 실패 응답은 [01-auth.md](01-auth.md#get_current_admin-이-내는-에러-jwt-방식-공통) 참고.

## POST /shuttle/admin/schedule-types

- **소스**: [routers/shuttle.py:764](../../routers/shuttle.py)

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 |
|---|---|---|---|
| `schedule_type` | string | 예 | — |
| `schedule_type_name` | string | 예 | — |
| `is_activate` | boolean | 아니오 | `true` |

**응답 200**: 생성된 `ScheduleTypeResponse`

**에러**

| 상태 | detail |
|---|---|
| 400 | `일정 유형 코드 '{code}'가 이미 존재합니다.` |
| 400 | `일정 유형 이름 '{name}'이 이미 존재합니다.` |
| 500 | `일정 유형 생성 중 오류가 발생했습니다: ...` |

---

## PUT /shuttle/admin/schedule-types/{schedule_type}

경로의 `schedule_type` 은 유형 **코드**다. 코드 자체는 바꿀 수 없다.

- **소스**: [routers/shuttle.py:817](../../routers/shuttle.py)

**요청 본문**: `schedule_type_name` (string, 선택), `is_activate` (boolean, 선택)

**응답 200**: 수정된 `ScheduleTypeResponse`

**에러**

| 상태 | detail |
|---|---|
| 404 | `일정 유형 '{code}'을 찾을 수 없습니다.` |
| 400 | `일정 유형 이름 '{name}'이 이미 존재합니다.` |
| 500 | `일정 유형 업데이트 중 오류가 발생했습니다: ...` |

유형을 비활성화하면, 그 유형이 적용되는 날짜의 `*-by-date`·`journey*` 조회가 404가 된다.

---

## DELETE /shuttle/admin/schedule-types/{schedule_type}

- **소스**: [routers/shuttle.py:876](../../routers/shuttle.py)

**응답 200**

```json
{ "message": "일정 유형 'Special'이 삭제되었습니다." }
```

**에러**

| 상태 | detail |
|---|---|
| 404 | `일정 유형 '{code}'을 찾을 수 없습니다.` |
| 400 | `이 일정 유형을 사용하는 {n}개의 일정이 있어 삭제할 수 없습니다. 대신 비활성화하세요.` |
| 400 | `이 일정 유형을 사용하는 {n}개의 예외 일정이 있어 삭제할 수 없습니다. 먼저 예외 일정을 삭제하세요.` |
| 500 | `일정 유형 삭제 중 오류가 발생했습니다: ...` |

---

## POST /shuttle/admin/schedules

회차 1건과 그 정류장 도착 시각을 함께 생성한다.

- **소스**: [routers/shuttle.py:939](../../routers/shuttle.py)

**요청 본문**

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `route_id` | int | 예 | |
| `schedule_type` | string | 예 | 유형 코드. 존재 여부는 검사하지 않음 |
| `start_time` | time | 예 | |
| `end_time` | time | 예 | |
| `stops` | array | 예 | 아래 항목 |

`stops[]`: `station_id` (int), `arrival_time` (time), `stop_order` (int) — 모두 필수

```json
{
  "route_id": 1,
  "schedule_type": "Weekday",
  "start_time": "08:00:00",
  "end_time": "08:50:00",
  "stops": [
    { "station_id": 1, "arrival_time": "08:00:00", "stop_order": 1 },
    { "station_id": 3, "arrival_time": "08:20:00", "stop_order": 2 }
  ]
}
```

**응답 201**

```json
{ "id": 245, "message": "Schedule created successfully" }
```

**에러**

| 상태 | detail |
|---|---|
| 404 | `Route with id {id} not found` |
| 404 | `Station with id {id} not found` (전체 롤백) |
| 500 | `Failed to create schedule: ...` |

정류장 존재 여부만 확인하며 활성 여부는 보지 않는다.

---

## PUT /shuttle/admin/schedules/{schedule_id}

- **소스**: [routers/shuttle.py:1005](../../routers/shuttle.py)

**요청 본문**: `route_id`, `schedule_type`, `start_time`, `end_time`, `stops` — 모두 선택. 보낸 것만 바뀐다.

`stops` 를 보내면 **기존 정류장 행을 전부 지우고** 보낸 목록으로 교체한다. 빈 배열 `[]` 을 보내면 정류장이 모두 지워진다.

**응답 200**

```json
{ "message": "Schedule updated successfully" }
```

**에러**

| 상태 | detail |
|---|---|
| 404 | `Schedule with id {id} not found` |
| 404 | `Route with id {id} not found` |
| 404 | `Station with id {id} not found` (전체 롤백) |
| 500 | `Failed to update schedule: ...` |

---

## DELETE /shuttle/admin/schedules/{schedule_id}

- **소스**: [routers/shuttle.py:1082](../../routers/shuttle.py)

회차와 그 `schedule_stops` 를 함께 삭제한다(cascade).

**응답 200**: `{ "message": "Schedule deleted successfully" }`

**에러**: 404 `Schedule with id {id} not found` / 500 `Failed to delete schedule: ...`

---

## POST /shuttle/admin/schedule-exceptions

- **소스**: [routers/shuttle.py:1204](../../routers/shuttle.py)

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 |
|---|---|---|---|
| `start_date` | date | 예 | — |
| `end_date` | date | 예 | — |
| `schedule_type` | string | 예 | — |
| `reason` | string | 아니오 | `null` |
| `is_activate` | boolean | 아니오 | `true` |
| `include_weekday` | boolean | 아니오 | `true` |
| `include_weekday_friday` | boolean | 아니오 | `true` |
| `include_saturday` | boolean | 아니오 | `false` |
| `include_sunday` | boolean | 아니오 | `false` |
| `include_holiday` | boolean | 아니오 | `false` |

**응답 200**: 생성된 `ScheduleExceptionResponse`

**에러**

| 상태 | detail |
|---|---|
| 404 | `일정 유형 '{code}'을 찾을 수 없습니다.` |
| 400 | `시작 날짜는 종료 날짜보다 이전이어야 합니다.` |
| 500 | `예외 일정 생성 중 오류가 발생했습니다: ...` |

기간이 겹치는 다른 예외가 있는지는 검사하지 않는다.

---

## PUT /shuttle/admin/schedule-exceptions/{exception_id}

- **소스**: [routers/shuttle.py:1272](../../routers/shuttle.py)

**요청 본문**: 생성과 같은 필드, 모두 선택.

**응답 200**: 수정된 `ScheduleExceptionResponse`

**에러**

| 상태 | detail |
|---|---|
| 404 | `예외 일정 ID {id}를 찾을 수 없습니다.` |
| 400 | `시작 날짜는 종료 날짜보다 이전이어야 합니다.` |
| 404 | `일정 유형 '{code}'을 찾을 수 없습니다.` |
| 500 | `예외 일정 업데이트 중 오류가 발생했습니다: ...` |

---

## DELETE /shuttle/admin/schedule-exceptions/{exception_id}

- **소스**: [routers/shuttle.py:1395](../../routers/shuttle.py)

**응답 200**: `{ "message": "예외 일정 ID 12가 삭제되었습니다." }`

**에러**: 404 `예외 일정 ID {id}를 찾을 수 없습니다.` / 500

---

## POST /shuttle/admin/clear-cache

- **소스**: [routers/shuttle.py:1117](../../routers/shuttle.py)
- **호출처**: admin-v2 (`shuttleApi.ts:221`)

**응답 200**

```json
{ "message": "137개의 캐시가 무효화되었습니다.", "success": true }
```

**동작**: `delete_pattern("*")` — 셔틀 캐시뿐 아니라 **Redis DB 0의 모든 키**를 지운다. 같은 Redis를 쓰는 시내버스 위치 캐시(`03-city-bus.md`)도 함께 지워진다.

---

## POST /shuttle/cache/invalidate

- **소스**: [routers/shuttle.py:1125](../../routers/shuttle.py)

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 기본값 | 예 |
|---|---|---|---|---|
| `pattern` | string | 아니오 | `*` | `schedules:*`, `stations:*` |

**응답 200**: `{ "message": "12개의 캐시가 무효화되었습니다." }`

**동작**: Redis `SCAN MATCH {pattern}` 으로 찾은 키를 500개씩 묶어 삭제한다. 기본값 `*` 은 전체 삭제다.
