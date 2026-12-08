# 04. 지하철 (1호선 천안역 · 아산역)

[← 목차](README.md)

서울 열린데이터광장의 지하철 API를 서버가 대신 조회한다. 실시간 도착 정보는 WebSocket으로 10초마다 밀어주고, 시간표는 하루 한 번 DB에 받아 둔 것을 HTTP로 제공한다. 소스는 전부 [routers/subway.py](../../routers/subway.py).

대상 역은 **천안**, **아산** 두 곳으로 고정이다.

## 엔드포인트 목록

| 종류 | 경로 | 인증 | 호출 주체 |
|---|---|---|---|
| WS | [`/subway/ws`](#ws-subwayws) | 없음 | 플러터 앱 (지하철 화면) |
| GET | [`/subway/schedule`](#get-subwayschedule) | 없음 | 플러터 앱 (지하철 시간표 화면) |
| GET | [`/subway/{station_name}`](#get-subwaystation_name) | 없음 | 앱 미사용 |
| GET | [`/subway/`](#get-subway) | 없음 | 앱 미사용 |

---

## 동작 원리

서버 시작 시 백그라운드 작업 두 개가 만들어진다(`@router.on_event("startup")`).

```mermaid
flowchart TB
    subgraph T1["작업 1 — update_subway_cache (실시간, 10초 주기)"]
        direction LR
        W1{접속자 있음?} -- 아니오 --> W1
        W1 -- 예 --> F1[천안·아산 실시간 도착 조회]
        F1 --> X1[필터링·가공]
        X1 --> C1[(Redis subway:역명<br/>TTL 10초)]
        C1 --> B1[모든 접속자에게 브로드캐스트]
    end
    subgraph T2["작업 2 — update_schedule_cache_daily (시간표, 매일 02:00)"]
        direction LR
        F2[천안·아산 × 상행·하행 × 평일·주말<br/>8회 조회, 호출 사이 1초 대기] --> D2[(Postgres subway_schedules<br/>전체 삭제 후 일괄 삽입)]
        D2 --> C2[(Redis subway:cheonan_starting_trains<br/>TTL 24시간)]
    end
    P1[서울 열린데이터광장<br/>realtimeStationArrival] --> F1
    P2[서울 열린데이터광장<br/>getTrainSch] --> F2
    C2 -.천안 출발 열차 번호 목록.-> X1
```

### 실시간 도착 정보 가공 규칙

외부 API가 준 열차 목록을 역마다 아래 순서로 걸러내고 고친다([routers/subway.py:167](../../routers/subway.py)).

```mermaid
flowchart TD
    A[열차 1건] --> B{종착역 = 현재 역<br/>또는 종착역 = 서동탄?}
    B -- 예 --> X[제외]
    B -- 아니오 --> C[열차번호 가공<br/>0694 → k694]
    C --> D{하행 + 병점행?}
    D -- 예 --> X
    D -- 아니오 --> E{천안 출발 열차 목록에<br/>이 열차번호가 있음?}
    E -- 예 --> E1["arvlMsg2 = 출발 대기"]
    E -- 아니오 --> F{상행 + arvlMsg3 = 신창?}
    F -- 예 --> F1["arvlMsg2 = 기점(신창) 대기"]
    F -- 아니오 --> G{"arvlMsg2 = '역명 도착'?"}
    G -- 예 --> X
    G -- 아니오 --> K[그대로 포함]
    E1 --> K
    F1 --> K
```

| 규칙 | 이유 |
|---|---|
| 종착역이 현재 역이면 제외 | 이 역에서 운행을 마치는 열차라 탈 수 없음 |
| 서동탄행 제외 | — |
| 하행 병점행 제외 | 서울→병점 열차가 잘못 잡히는 문제 방지 |
| 천안 출발 열차는 "출발 대기"로 표기 | 천안역이 기점인 상행 열차는 "도착" 대신 대기 중임을 표시 |
| 상행이고 현재 위치가 신창이면 "기점(신창) 대기" | 신창 기점 열차 |
| 이미 도착한 일반 열차 제외 | "천안 도착" 상태의 열차는 곧 떠남 |

**천안 출발 열차 목록**(`get_cheonan_starting_ids`): `subway_schedules` 에서 출발역이 `천안`, 방향이 `상행`, 오늘 요일 구분(평일/주말)과 같고, 도착 시각이 비어 있는 열차의 번호를 `k{번호}` 형식으로 모은 것.

- Redis 사용 시: 매일 02:00 시간표 갱신 직후 계산해 `subway:cheonan_starting_trains` 에 24시간 저장한 값을 읽는다.
- Redis 미사용 시: 10초 주기마다 DB에서 직접 계산한다.

### 접속자가 없으면 멈춘다

실시간 작업은 `subway_clients_event` 가 켜져 있을 때만 돈다. WebSocket 접속자가 0명이면 외부 API를 호출하지 않는다. 시내버스와 달리 HTTP 조회(`GET /subway/`, `GET /subway/{station_name}`)는 루프를 깨우지 않는다.

### 시간표 갱신 주기

- 서버 시작 시: `subway_schedules` 에 행이 하나라도 있으면 **건너뛴다.** 비어 있을 때만 즉시 받는다.
- 이후: 매일 02:00(서버 로컬 시각)에 전체를 다시 받는다. 받은 데이터가 있을 때만 기존 행을 모두 지우고 새로 넣는다. 한 건도 못 받으면 기존 데이터를 그대로 둔다.
- 급행 여부(`is_express`)는 열차번호의 숫자가 **4자리면 급행, 그 외 완행**으로 판정한다.

---

## 앱 동작 흐름

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant API as FastAPI
    participant R as Redis
    participant P as 서울 열린데이터광장

    Note over App: 지하철 화면 진입 (SubwayViewModel.connectWebSocket)
    App->>API: WebSocket 연결 /subway/ws
    API->>API: accept, 접속자 추가, 루프 재개
    API->>R: GET subway:천안, subway:아산
    API-->>App: 최초 1회 전송 (캐시 없으면 빈 배열)

    loop 10초마다
        API->>P: realtimeStationArrival/0/20/천안
        API->>P: realtimeStationArrival/0/20/아산
        API->>API: 필터링·가공
        API->>R: SET subway:역명 (TTL 10초)
        API-->>App: { "천안": [...], "아산": [...] }
    end

    Note over App: 시간표 화면 (SubwayScheduleViewModel)
    App->>API: GET /subway/schedule?station_name=천안&day_type=평일
    API-->>App: 방향별 시간표

    Note over App: 화면 이탈
    App->>API: 연결 종료
    API->>API: 접속자 0명이면 루프 정지
```

앱은 `EnvConfig.baseUrl` 의 `http` 를 `ws` 로 바꿔 `wss://hotong.click/subway/ws` 에 접속한다. Nginx에는 이 경로 전용 location(`/subway/ws`, 읽기 타임아웃 3600초)이 있다.

---

## 도착 정보 객체 (SubwayArrivalInfo)

외부 API의 필드명을 그대로 쓴다. 값은 모두 문자열.

| 필드 | 설명 | 예 |
|---|---|---|
| `subwayId` | 호선 ID | `"1001"` |
| `updnLine` | 상·하행 구분 | `"상행"`, `"하행"` |
| `btrainNo` | 열차번호. 앞의 0을 떼고 `k` 를 붙임 | `"k694"` |
| `bstatnNm` | 종착역(행선지) | `"청량리"` |
| `statnNm` | 조회한 역 이름 | `"천안"` |
| `arvlMsg2` | 도착 메시지. 서버가 `출발 대기`, `기점(신창) 대기` 로 바꾸기도 함 | `"3분 후"`, `"출발 대기"` |
| `arvlMsg3` | 열차의 현재 위치(역 이름) | `"두정"` |
| `barvlDt` | 도착 예정까지 남은 시간(초). 없으면 `"0"` | `"180"` |
| `recptnDt` | 외부 API가 이 정보를 만든 시각 | `"2026-10-09 08:12:30"` |

---

## WS /subway/ws

천안·아산 두 역의 실시간 도착 정보.

- **소스**: [routers/subway.py:396](../../routers/subway.py)
- **인증**: 없음
- **앱 호출 위치**: `SubwayViewModel.connectWebSocket()` — `lib/features/subway/viewmodel/subway_viewmodel.dart:52`

**서버 → 클라이언트**

| 시점 | 내용 |
|---|---|
| 연결 직후 1회 | 현재 캐시된 상태 |
| 이후 10초마다 | 최신 상태 |
| `"ping"` 수신 시 | 문자열 `pong` |

메시지는 역 이름을 키로 하는 객체다. 시내버스와 달리 **두 키가 항상 있고**, 열차가 없으면 빈 배열이다.

```json
{
  "천안": [
    {
      "subwayId": "1001", "updnLine": "상행", "btrainNo": "k694",
      "bstatnNm": "청량리", "statnNm": "천안",
      "arvlMsg2": "출발 대기", "arvlMsg3": "천안",
      "barvlDt": "0", "recptnDt": "2026-10-09 08:12:30"
    }
  ],
  "아산": []
}
```

**클라이언트 → 서버**: 문자열 `ping` 에만 `pong` 으로 응답한다. 그 외는 무시한다. 앱은 메시지를 보내지 않는다.

**비고**

- 연결 직후의 첫 메시지는 Redis 캐시(TTL 10초)에서 읽는다. 직전까지 접속자가 없었다면 캐시가 만료돼 있어 두 역 모두 빈 배열로 오고, 다음 주기(최대 10초 뒤)에 실제 데이터가 온다.
- 외부 API 호출이 실패한 역은 캐시를 갱신하지 않는다. 기존 캐시가 만료되면 빈 배열이 전송된다.
- 브로드캐스트 중 전송에 실패한 연결은 접속자 목록에서 제거한다.

---

## GET /subway/schedule

역·요일 구분별 열차 시간표.

- **소스**: [routers/subway.py:428](../../routers/subway.py)
- **인증**: 없음
- **앱 호출 위치**: `SubwayRepository.fetchSchedule()` — `lib/features/subway/repository/subway_repository.dart:7`

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 값 |
|---|---|---|---|
| `station_name` | string | 예 | `천안`, `아산` |
| `day_type` | string | 예 | `평일`, `주말` |

값은 `subway_schedules` 에 저장된 문자열과 정확히 일치해야 한다. 열거형 검증은 없으므로 다른 값을 보내면 빈 결과가 온다.

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `day_type` | string | 요청 값 그대로 |
| `station_name` | string | 요청 값 그대로 |
| `timetable` | object | 방향(`상행`/`하행`) → 열차 배열. 출발 시각 오름차순 |

`timetable[방향][]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `trainno` | string | 열차번호 (외부 API 원본) |
| `arrival_station` | string | 종착역. 없으면 빈 문자열 |
| `departure_time` | string | 이 역 출발 시각 `HH:MM:SS` |
| `is_express` | boolean | 급행 여부 |

```json
{
  "day_type": "평일",
  "station_name": "천안",
  "timetable": {
    "상행": [
      { "trainno": "K694", "arrival_station": "청량리", "departure_time": "05:32:00", "is_express": false },
      { "trainno": "K1702", "arrival_station": "용산", "departure_time": "06:10:00", "is_express": true }
    ],
    "하행": [
      { "trainno": "K501", "arrival_station": "신창", "departure_time": "05:45:00", "is_express": false }
    ]
  }
}
```

**동작**

- 출발 시각이 비어 있는 행은 제외한다(이 역이 종착인 열차).
- 조건에 맞는 행이 없으면 `timetable: {}` 로 200을 준다. 404를 내지 않는다.
- 정렬은 `departure_time` 문자열 비교다.
- Redis를 쓰지 않고 매번 DB를 조회한다.

**에러**: 422 — `station_name` 또는 `day_type` 누락

---

## GET /subway/{station_name}

역 하나의 실시간 도착 정보(HTTP 폴링용).

- **소스**: [routers/subway.py:477](../../routers/subway.py)
- **인증**: 없음
- **앱 호출 위치**: 앱 미사용 (앱은 WebSocket을 쓴다)

**경로 파라미터**: `station_name` — 역 이름 (예: `천안`). URL 인코딩 필요.

**응답 200**

| 필드 | 타입 |
|---|---|
| `station` | string |
| `arrivals` | `SubwayArrivalInfo[]` |

```json
{
  "station": "천안",
  "arrivals": [
    { "subwayId": "1001", "updnLine": "상행", "btrainNo": "k694", "bstatnNm": "청량리",
      "statnNm": "천안", "arvlMsg2": "3분 후", "arvlMsg3": "두정", "barvlDt": "180",
      "recptnDt": "2026-10-09 08:12:30" }
  ]
}
```

**동작**

1. 캐시(`subway:{station_name}`)에 값이 있으면 그것을 반환한다.
2. 없으면 외부 API를 **직접 호출**한다. 이 결과는 캐시에 저장하지 않는다.

두 경로의 가공 수준이 다르다.

| | 캐시 적중 (WebSocket 루프가 채운 값) | 직접 조회 |
|---|---|---|
| 종착역 = 현재 역 제외 | 예 | 예 |
| 열차번호 `k` 가공 | 예 | 예 |
| 서동탄행·하행 병점행 제외 | 예 | 아니오 |
| "출발 대기"·"기점(신창) 대기" 치환 | 예 | 아니오 |
| 이미 도착한 열차 제외 | 예 | 아니오 |

천안·아산 외의 역 이름도 받는다. 캐시가 없으므로 항상 직접 조회 경로를 탄다. 외부 API가 실패하면 `arrivals: []` 로 200을 준다.

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 404 | `Invalid station name: {name}` | `station_name` 이 `ws` 또는 `favicon.ico` |

---

## GET /subway/

천안·아산 두 역의 캐시된 도착 정보.

- **소스**: [routers/subway.py:528](../../routers/subway.py)
- **인증**: 없음
- **앱 호출 위치**: 앱 미사용

**응답 200**: WebSocket 메시지와 같은 형식

```json
{ "천안": [ { "...": "..." } ], "아산": [] }
```

**동작**: 캐시만 읽는다. 외부 API를 호출하지 않는다. WebSocket 접속자가 없어 루프가 멈춰 있으면 캐시가 만료돼 두 역 모두 빈 배열이 온다.

경로 끝의 `/` 가 있어야 한다. `/subway` 로 호출하면 307로 `/subway/` 에 리다이렉트된다.
