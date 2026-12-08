# 03. 시내버스 실시간 위치

[← 목차](README.md)

공공데이터포털의 버스 위치 API를 서버가 대신 폴링해, 접속 중인 앱에 WebSocket으로 5초마다 밀어준다. 소스는 전부 [routers/bus.py](../../routers/bus.py). 이 도메인은 DB를 쓰지 않는다(Redis 또는 프로세스 메모리, 그리고 `bus_times.json` 파일).

## 엔드포인트 목록

| 종류 | 경로 | 인증 | 호출 주체 |
|---|---|---|---|
| WS | [`/ws/bus`](#ws-wsbus) | 없음 | 플러터 앱 (시내버스 지도) |
| WS | [`/ws/bus/asan/up`](#ws-wsbus그룹방향) | 없음 | 플러터 앱 (홈, 아산캠퍼스) |
| WS | [`/ws/bus/asan/down`](#ws-wsbus그룹방향) | 없음 | 앱 미사용 |
| WS | [`/ws/bus/cheonan/up`](#ws-wsbus그룹방향) | 없음 | 플러터 앱 (홈, 천안캠퍼스) |
| WS | [`/ws/bus/cheonan/down`](#ws-wsbus그룹방향) | 없음 | 앱 미사용 |
| GET | [`/buses`](#get-buses) | 없음 | 플러터 앱 (홈 "곧 출발") |
| GET | [`/buses/{route_name}`](#get-busesroute_name) | 없음 | 앱 미사용 |
| GET | [`/bus-timetable/version`](#get-bus-timetableversion) | 없음 | 플러터 앱 (시작 시) |
| POST | [`/cache/invalidate`](#post-cacheinvalidate) | 관리자 JWT | 호출처 없음 |
| POST | [`/admin/clear-cache`](#post-adminclear-cache) | 관리자 JWT | 호출처 없음 |

> `POST /cache/invalidate` 는 `routers/bus.py` 안에 **두 번** 선언돼 있다(760행, 807행). FastAPI는 먼저 등록된 것만 실행하므로 807행의 것은 호출되지 않는다. 자세한 내용은 [해당 절](#post-cacheinvalidate) 참고.

---

## 노선 키

API 전반에서 노선은 `{번호}_{방향}` 문자열 키로 식별한다.

| 키 | 공공 API routeId | 도시코드 | 폴링 방식 | WS 그룹 |
|---|---|---|---|---|
| `순환5_DOWN` | ASB288000141 | 34040 (아산) | 운행 시간대 | asan_down |
| `순환5_UP` | ASB288000286 | 34040 | 운행 시간대 | asan_up |
| `810_DOWN` / `810_UP` | ASB288000276 / ASB288000091 | 34040 | 시간표 기반 | asan_down / asan_up |
| `820_DOWN` / `820_UP` | ASB288000277 / ASB288000092 | 34040 | 시간표 기반 | asan_down / asan_up |
| `821_DOWN` / `821_UP` | ASB288000333 / ASB288000332 | 34040 | 시간표 기반 | asan_down / asan_up |
| `822_DOWN` / `822_UP` | ASB288000362 / ASB288000361 | 34040 | 시간표 기반 | asan_down / asan_up |
| `1000_DOWN` / `1000_UP` | ASB288001028 / ASB288001027 | 34040 | 운행 시간대 | asan_down / asan_up |
| `24_UP` / `24_DOWN` | CAB285000025 / CAB285000024 | 34010 (천안) | 운행 시간대 | cheonan_up / cheonan_down |
| `81_UP` / `81_DOWN` | CAB285000294 / CAB285000293 | 34010 | 운행 시간대 | cheonan_up / cheonan_down |

`DOWN` 은 호서대(또는 각원사 회차지) 출발, `UP` 은 반대편 기점 출발이다.

### 폴링 여부 판정 (`should_check_route`)

외부 API 호출 수를 줄이기 위해, 운행할 리 없는 노선은 아예 조회하지 않는다. 시각은 서버 로컬 시각(컨테이너 `TZ=Asia/Seoul`) 기준이다.

| 방식 | 대상 | 조회하는 조건 |
|---|---|---|
| 운행 시간대 | 순환5, 1000, 24, 81 | 현재 시각이 06:05 ~ 23:50 |
| 시간표 기반 | 810, 820, 821, 822 | `bus_times.json` 의 `시간표` 중 **출발 1분 전 ~ 출발 후 60분** 안에 드는 출발 시각이 하나라도 있음 |

조건에 맞지 않는 노선은 캐시와 "마지막 정상 위치"를 모두 지우고 건너뛴다. `bus_times.json` 은 파일 수정 시각이 바뀌면 다음 폴링 주기에 자동으로 다시 읽는다.

---

## 동작 원리

### 전체 구조

```mermaid
flowchart LR
    subgraph Client[Flutter 앱]
        A1[시내버스 지도<br/>/ws/bus]
        A2[홈 화면<br/>/ws/bus/asan/up 등]
    end
    subgraph Server[FastAPI 프로세스]
        L[update_bus_cache 루프<br/>5초 주기]
        S[should_check_route]
        D[노선별 진행 중 요청 공유<br/>route_fetch_tasks]
        B[broadcast]
    end
    R[(Redis<br/>노선키: TTL 5초<br/>bus:last_good:노선키: TTL 30초)]
    P[공공데이터포털<br/>BusLcInfoInqireService]

    A1 <-->|WebSocket| B
    A2 <-->|WebSocket| B
    L --> S --> D -->|HTTP GET| P
    D -->|저장| R
    B -->|조회| R
    L --> B
```

- 폴링 루프는 서버 시작 시 **한 번만** 만들어진다(`@router.on_event("startup")`).
- **접속자가 0명이면 루프가 멈춘다.** `bus_clients_event` 가 꺼져 있는 동안 외부 API를 전혀 호출하지 않는다. 첫 클라이언트가 붙으면 다시 돈다.
- 루프는 **현재 접속자가 필요로 하는 노선만** 조회한다. `/ws/bus` 접속자가 한 명이라도 있으면 전체 노선, 아니면 접속자가 있는 그룹의 노선만.
- Redis가 꺼져 있으면(`REDIS_ENABLED=false`) 같은 역할을 프로세스 메모리(`latest_bus_data`, `last_good_bus_data`)가 한다. 이 경우 워커 간에 데이터가 공유되지 않는다.

### 접속부터 수신까지

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant API as FastAPI
    participant R as Redis
    participant P as 공공 API

    App->>API: WebSocket 연결 /ws/bus
    API->>API: accept, 접속자 목록에 추가<br/>bus_clients_event.set() → 루프 재개
    loop 요청 노선마다 (병렬)
        API->>API: should_check_route?
        alt 캐시에 있음 (5초 이내)
            API->>R: GET 노선키
        else 없음
            API->>P: getRouteAcctoBusLcList
            P-->>API: 버스 목록
            API->>R: SET 노선키 (5초)<br/>SET bus:last_good:노선키 (30초)
        end
    end
    API-->>App: 최초 1회 전체 상태 전송 (버스 없으면 {})

    loop 5초마다 (접속자가 있는 동안)
        API->>P: 필요한 노선 조회
        API->>R: 저장
        API-->>App: 전체 상태 JSON 푸시
    end

    opt 연결 유지 확인
        App->>API: "ping"
        API-->>App: "pong"
    end

    App->>API: 연결 종료
    API->>API: 목록에서 제거<br/>0명이면 bus_clients_event.clear() → 루프 정지
```

### 마지막 정상 위치 30초 유지

공공 API가 잠깐 빈 응답을 주거나 실패해도 버스가 화면에서 깜빡이지 않도록, 노선별로 값을 두 벌 저장한다.

| 저장 키 | TTL | 의미 |
|---|---|---|
| `{노선키}` (예: `810_UP`) | 5초 | 방금 받은 위치 |
| `bus:last_good:{노선키}` | 30초 | 마지막으로 **버스가 있었던** 응답 |

읽을 때(`get_latest_bus_data`)는 방금 받은 값이 있으면 그것을, 없으면 유지 중인 값을 쓴다.

```mermaid
stateDiagram-v2
    state "조회 안 함" as idle
    state "정상" as fresh
    state "유지 중" as hold
    state "운행 없음" as empty

    [*] --> idle: 운행 시간 아님
    idle --> fresh: 운행 시간 진입 + 응답에 버스 있음
    fresh --> fresh: 응답에 버스 있음 (두 키 모두 갱신)
    fresh --> hold: 빈 응답 또는 API 오류 (5초 키만 사라짐)
    hold --> fresh: 다시 버스 있음
    hold --> empty: 30초 동안 한 번도 못 받음 (last_good 만료)
    empty --> fresh: 응답에 버스 있음
    fresh --> idle: 운행 시간 종료 (두 키 즉시 삭제)
    hold --> idle: 운행 시간 종료
    empty --> idle: 운행 시간 종료

    note right of hold
        클라이언트에는 마지막 위치가
        그대로 계속 전송된다
    end note
```

앱도 별도로 노선별 20초 유예(`_busHoldDuration`)를 둔다 — 서버가 빈 배열을 보내도 20초 안이면 마지막 마커를 유지한다(`busmap_viewmodel.dart:188`).

### 중복 요청 방지

같은 노선에 대한 외부 API 요청이 이미 진행 중이면, 새로 보내지 않고 그 요청의 결과를 함께 기다린다(`fetch_bus_data_deduplicated`, `route_fetch_tasks`). 여러 클라이언트가 동시에 접속하거나 WS 접속과 폴링 루프가 겹쳐도 노선당 요청은 하나다.

---

## 버스 위치 객체

공공 API의 `item` 을 거의 그대로 전달한다. WebSocket과 `GET /buses` 는 `nodeid`, `routetp` 를 **제거**하고 보낸다. `GET /buses/{route_name}` 은 제거하지 않는다.

| 필드 | 설명 | 앱 사용 |
|---|---|---|
| `vehicleno` | 차량 번호 | 예 |
| `gpslati` | 위도 | 예 |
| `gpslong` | 경도 | 예 |
| `nodenm` | 현재(직전) 정류장 이름 | 예 |
| `nodeord` | 현재 정류장 순번 | 예 (남은 정류장 수 계산) |
| `routenm` | 노선 번호 | — |
| `nodeid` | 정류장 ID | WS·`/buses` 에서는 제거됨 |
| `routetp` | 노선 유형 | WS·`/buses` 에서는 제거됨 |

필드 구성은 공공 API 응답에 따르며 서버가 스키마를 강제하지 않는다.

---

## WS /ws/bus

전체 노선의 버스 위치를 받는다.

- **소스**: [routers/bus.py:597](../../routers/bus.py)
- **인증**: 없음
- **앱 호출 위치**: `BusMapViewModel._connectWebSocket()` — `lib/features/city_bus/viewmodel/busmap_viewmodel.dart:195`
- **URL**: `wss://hotong.click/ws/bus` (Nginx `location /ws/`, 읽기 타임아웃 3600초)

**서버 → 클라이언트**

| 시점 | 내용 |
|---|---|
| 연결 직후 1회 | 전체 상태 JSON |
| 이후 5초마다 | 전체 상태 JSON |
| `"ping"` 수신 시 | 문자열 `pong` |

전체 상태 JSON은 **노선 키 → 버스 배열** 객체다. 버스가 없는 노선은 **키 자체가 빠진다.** 운행 중인 버스가 하나도 없으면 `{}`.

```json
{
  "순환5_DOWN": [
    { "gpslati": 36.7361, "gpslong": 127.0745, "nodenm": "호서대학교",
      "nodeord": 1, "routenm": "순환5", "vehicleno": "충남71자1234" }
  ],
  "24_UP": [
    { "gpslati": 36.8201, "gpslong": 127.1563, "nodenm": "천안역",
      "nodeord": 14, "routenm": 24, "vehicleno": "충남70바5678" }
  ]
}
```

**클라이언트 → 서버**

| 메시지 | 서버 동작 |
|---|---|
| 문자열 `ping` | `pong` 응답 |
| 그 외 모든 텍스트 | 무시 |

앱은 연결 0.5초 뒤 `{"route": "<선택 노선>"}` 을 보내지만, 서버는 이를 해석하지 않는다. 노선 필터링은 앱이 받은 전체 데이터에서 직접 한다.

**종료 처리**: 클라이언트가 끊으면 접속자 목록에서 제거한다. 전체 접속자가 0명이 되면 폴링 루프가 멈춘다.

---

## WS /ws/bus/{그룹}/{방향}

특정 지역·방향의 노선만 받는다. 메시지 형식과 주기는 `/ws/bus` 와 같고, 포함되는 노선 키만 다르다.

- **소스**: [routers/bus.py:670](../../routers/bus.py) ~ 687, 공통 처리 `handle_filtered_bus_websocket` (636행)
- **인증**: 없음

| 경로 | 포함 노선 | 앱 사용 |
|---|---|---|
| `/ws/bus/asan/down` | `순환5_DOWN`, `810_DOWN`, `820_DOWN`, `821_DOWN`, `822_DOWN`, `1000_DOWN` | 아니오 |
| `/ws/bus/asan/up` | `순환5_UP`, `810_UP`, `820_UP`, `821_UP`, `822_UP`, `1000_UP` | 예 — 홈, 아산캠퍼스 주변 정류장 도착 정보 |
| `/ws/bus/cheonan/down` | `24_DOWN`, `81_DOWN` | 아니오 |
| `/ws/bus/cheonan/up` | `24_UP`, `81_UP` | 예 — 홈, 천안캠퍼스 주변 정류장 도착 정보 |

**앱 호출 위치**: `upcoming_departures_arrival_viewmodel.dart:209, 217, 973` — 캠퍼스를 바꾸면 기존 연결을 끊고 해당 경로로 다시 연결한다.

이 그룹에만 접속자가 있을 때는 서버가 해당 그룹 노선만 폴링한다.

---

## GET /buses

천안 하행 두 노선(`24_DOWN`, `81_DOWN`)의 현재 위치.

- **소스**: [routers/bus.py:703](../../routers/bus.py)
- **인증**: 없음
- **앱 호출 위치**: `ShuttleRepository.fetchRealtimeBuses()` — `lib/features/shuttle/repository/shuttle_repository.dart:248`, 사용처 `upcoming_departure_viewmodel.dart:630`

**응답 200**

```json
{
  "buses": {
    "24_DOWN": [
      { "gpslati": 36.8334, "gpslong": 127.1790, "nodenm": "각원사",
        "nodeord": 2, "routenm": 24, "vehicleno": "충남70바5678" }
    ],
    "81_DOWN": null
  }
}
```

- 버스가 없는 노선은 `null` (WebSocket과 달리 키는 항상 있다).
- 호출할 때마다 두 노선에 대해 캐시 확인 → 없으면 외부 API 호출을 한다. WebSocket 접속자가 없어도 동작한다.
- 운행 시간대(06:05~23:50) 밖이면 둘 다 `null`.

---

## GET /buses/{route_name}

노선 하나의 현재 위치.

- **소스**: [routers/bus.py:732](../../routers/bus.py)
- **인증**: 없음
- **앱 호출 위치**: 앱 미사용

**경로 파라미터**: `route_name` — [노선 키](#노선-키) (예: `810_UP`). 한글이 포함된 키는 URL 인코딩 필요.

**응답 200**

```json
{
  "810_UP": [
    { "gpslati": 36.78, "gpslong": 127.00, "nodeid": "ASB288000123",
      "nodenm": "온양온천역", "nodeord": 7, "routenm": 810,
      "routetp": "일반버스", "vehicleno": "충남71자4321" }
  ]
}
```

이 엔드포인트만 `nodeid`, `routetp` 를 제거하지 않고 원본 그대로 돌려준다.

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 404 | `Route not found` | 정의되지 않은 노선 키 |
| 404 | `No bus data found for this route` | 운행 중인 버스 없음, 운행 시간 아님, 또는 외부 API 실패 |

---

## GET /bus-timetable/version

서버에 있는 `bus_times.json` 의 `version` 값.

- **소스**: [routers/bus.py:820](../../routers/bus.py)
- **인증**: 없음
- **앱 호출 위치**: `BusTimesRepository.fetchServerVersion()` — `lib/core/repository/bus_times_repository.dart:19`, `BusTimesLoader.updateBusTimesIfNeeded()` (앱 시작 시, 타임아웃 5초)

**응답 200**

```json
{ "version": "2025.11.01" }
```

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 404 | `bus_times.json not found` | 파일 없음 |
| 500 | `404: Version field not found` | 파일에 `version` 이 없거나 빈 값. 코드는 404를 내려 하지만 바로 아래의 `except Exception` 이 잡아 500으로 바꾼다 |
| 500 | (예외 메시지) | JSON 파싱 실패 등 |

**앱의 시간표 갱신 흐름**

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant API as FastAPI
    participant GH as GitHub Pages

    Note over App: main() → BusTimesLoader.updateBusTimesIfNeeded()
    App->>App: 로컬 bus_times.json 의 version 읽기<br/>(없으면 앱에 번들된 assets 버전)
    App->>API: GET /bus-timetable/version
    API-->>App: { version }
    alt 버전이 다름
        App->>GH: GET recircle2000.github.io/hotong_station_image/bus_times.json
        GH-->>App: 시간표 JSON
        App->>App: 문서 디렉터리에 저장
    else 같음 / 조회 실패
        Note over App: 기존 파일 그대로 사용
    end
```

서버는 **버전 번호만** 알려주고, 시간표 본문은 앱이 GitHub Pages에서 직접 받는다. 따라서 서버의 `bus_times.json` 과 GitHub Pages의 파일은 내용이 같아야 한다.

`bus_times.json` 구조: 최상위에 `version` 과 노선 키들이 있고, 각 노선은 기점·종점 정보와 출발 시각 배열 `시간표`(`"HH:MM"`)를 가진다. 서버는 이 중 810·820·821·822의 `시간표` 만 [폴링 여부 판정](#폴링-여부-판정-should_check_route)에 쓴다.

---

## POST /cache/invalidate

버스 위치 캐시를 지우고 즉시 다시 조회한다.

- **소스**: [routers/bus.py:760](../../routers/bus.py) (`invalidate_bus_cache`)
- **인증**: 관리자 JWT
- **호출처**: 없음

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `route_name` | string | 아니오 | 노선 키. 생략하면 전체 노선 |

**응답 200**

| 경우 | 본문 |
|---|---|
| 특정 노선, 캐시가 있었음 | `{"message": "810_UP 노선의 캐시가 무효화되었습니다."}` |
| 특정 노선, 캐시가 없었음 | `{"message": "810_UP 노선의 캐시가 존재하지 않습니다."}` |
| 전체 | `{"message": "3개 노선의 캐시가 무효화되었습니다."}` |

**에러**: 404 `Route not found` — 정의되지 않은 노선 키

**동작**: 5초 캐시와 30초 유지 값을 모두 지운다. 캐시가 실제로 있었던 경우(또는 전체 삭제)에는 외부 API를 바로 다시 호출해 채운다.

**같은 경로의 두 번째 선언**: 807행에 `invalidate_cache(pattern: str = "*")` 가 같은 메서드·경로로 한 번 더 선언돼 있다(패턴으로 Redis 키를 지우는 구현). 라우트는 등록 순서대로 매칭되므로 이쪽은 실행되지 않는다. `pattern` 쿼리를 보내도 760행의 핸들러가 받아 무시한다. 패턴 삭제가 필요하면 [`POST /shuttle/cache/invalidate`](02-shuttle.md#post-shuttlecacheinvalidate) 를 쓴다.

---

## POST /admin/clear-cache

- **소스**: [routers/bus.py:798](../../routers/bus.py)
- **인증**: 관리자 JWT
- **호출처**: 없음 (admin-v2는 `/shuttle/admin/clear-cache` 를 쓴다)

**응답 200**

```json
{ "message": "137개의 캐시가 무효화되었습니다.", "success": true }
```

**동작**: `delete_pattern("*")` — Redis DB 0의 **모든 키**를 지운다. [`POST /shuttle/admin/clear-cache`](02-shuttle.md#post-shuttleadminclear-cache) 와 구현이 같다.
