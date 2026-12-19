# 08. 캠퍼스 날씨

[← 목차](README.md)

아산·천안캠퍼스의 현재 날씨와 예보를 기상청 자료로 제공한다. 앱 홈의 한 줄(`/weather/current`)과 상세 화면(`/weather/forecast`)이 쓴다.

사용자 요청은 서버에 저장된 값만 읽는다. 기상청은 백그라운드 작업만 부른다.

## 엔드포인트 목록

| 메서드 | 경로 | 인증 | 용도 |
|---|---|---|---|
| GET | [`/weather/current`](#get-weathercurrent) | 없음 | 홈 한 줄 |
| GET | [`/weather/forecast`](#get-weatherforecast) | 없음 | 시간별 48시간·요일별 7일 |

## 코드 위치

| 파일 | 역할 |
|---|---|
| [services/weather_kma.py](../../services/weather_kma.py) | 발표 시각 계산, 기상청 호출, 값 해석, 캠퍼스 좌표·격자·구역 코드 |
| [services/weather_store.py](../../services/weather_store.py) | 메모리·Redis 저장, 잠금, 동기화 루프, 재시도 |
| [services/weather_view.py](../../services/weather_view.py) | 시간별·요일별 조립, 오래됨 판정, 낮밤 계산 |
| [services/weather_message.py](../../services/weather_message.py) | 홈 문구(순수 함수) |

---

## 동작 원리

```mermaid
flowchart LR
    L[동기화 루프<br/>다음 발표·재시도 시각까지 대기] --> K{Redis 잠금}
    K -- 다른 프로세스가 작업 중 --> L
    K -- 잡음 / Redis 없음 --> F[새 발표분만 호출]
    F -- 성공 --> S[(메모리 + Redis<br/>weather:v1:state)]
    F -- 실패 --> R[기존 값 유지<br/>재시도 예약]
    R --> S
    S --> A[GET /weather/*]
```

### 사용하는 API

공공데이터포털에서 **서비스별로 활용신청**이 필요하고, 키는 시내버스·공휴일과 같은 `API_KEY`를 쓴다. 개발계정의 신청 가능 트래픽은 서비스마다 10,000건이다. 정상일 때 하루 호출은 단기예보 조회서비스 약 112회, 중기예보 조회서비스 3회다.

| 자료 | 서비스 / 기능 | 발표 | 서버가 받는 시각 | 실패 시 재시도(분) |
|---|---|---|---|---|
| 초단기실황 | [단기예보 조회서비스](https://www.data.go.kr/data/15084084/openapi.do) `getUltraSrtNcst` | 매시 정각 (API 제공 +10분) | 매시 12분 | 3, 7, 15 |
| 초단기예보 | 〃 `getUltraSrtFcst` | 매시 30분 (+15분), 6시간 앞까지 | 매시 47분 | 3, 7, 15 |
| 단기예보 | 〃 `getVilageFcst` | 02·05·08·11·14·17·20·23시 (+10분) | 발표 12분 뒤 | 3, 7, 15, 40 |
| 중기육상예보 | [중기예보 조회서비스](https://www.data.go.kr/data/15059468/openapi.do) `getMidLandFcst` | **18시 하루 한 번** (2026-11-26부터 06시 발표 없음) | 18:12 | 5, 15, 30, 60, 120, 이후 240분마다 5번 |
| 중기기온 | 〃 `getMidTa` | 〃 | 18:12 | 〃 |

- 재시도를 다 쓰면 그 발표분은 포기하고 다음 발표를 기다린다. 횟수는 Redis에 함께 저장돼 재시작해도 이어진다.
- 최신 발표분이 아직 없고 가진 값이 더 오래됐으면 바로 앞 발표분을 대신 받아 둔다.
- 중기예보의 제공 시각은 활용가이드에 없어 단기예보와 같은 여유를 두었다.

### 캠퍼스와 격자

| 캠퍼스 | 위도, 경도 | 격자(nx, ny) | 중기육상 | 중기기온 |
|---|---|---|---|---|
| `asan` | 36.73497, 127.07580 | 62, 109 | `11C20000` (대전·세종·충남) | `11C20302` (아산) |
| `cheonan` | 36.82756, 127.18314 | 64, 111 | 〃 | `11C20301` (천안) |

좌표는 OpenStreetMap, 격자는 활용가이드의 변환식으로 구했다. 변환은 `tests/test_weather.py`가 검증한다.

### 예보를 잇는 방법

- **시간별**: 초단기예보를 우선하고, 없는 시각과 값은 단기예보로 채운다. 초단기예보는 2026-06-23부터 강수확률도 주므로 있으면 그 값을 쓴다. 예보가 없는 시각은 목록에서 빠진다.
- **요일별**: 하루가 온전한 날은 단기예보, 그 뒤는 중기예보를 쓴다. 항상 오늘부터 7줄이고 날짜가 겹치지 않는다. 둘 다 없는 날은 `source_type = null`, 값은 `null`·`unknown`이다.
- **오전·오후**: 0~11시와 12~23시다. 한 시간이라도 강수가 있으면 강수로, 없으면 가장 잦은 하늘상태로 정한다. 강수확률은 최댓값이다.
- **오늘 최저·최고기온**: 오늘 최저는 02시 발표분에만, 최고는 11시 발표분까지만 있다. 앞서 받은 값을 유지하고, 재시작으로 사라졌으면 당일 02시(없으면 전날 23시) 발표분을 다시 받는다.
- 단기예보의 마지막 날은 강수량·적설·풍속이 실제 값이 아니라 등급 코드(1~3)라서 `null`로 둔다.

### 오래된 값의 기준

발표 시각부터 잰다. 근거는 `FRESHNESS` 상수의 주석에 있다.

| 자료 | `is_stale` | 쓰지 않음 | 쓰지 않을 때 |
|---|---|---|---|
| 초단기실황 | 2시간 초과 | 3시간 초과 | `/weather/current`의 `available = false`, forecast의 `current = null` |
| 초단기예보 | 2시간 초과면 단기예보를 우선 | 6시간 초과 | 단기예보만 사용 |
| 단기예보 | 7시간 초과 | 24시간 초과 | `/weather/forecast`의 `available = false` |
| 중기예보 | 26시간 초과 | 72시간 초과 | 뒤쪽 날짜가 `null` |

`/weather/current`의 `is_stale`은 실황과 단기예보를, `/weather/forecast`는 실황·단기·중기예보를 본다.

### 저장

DB에는 저장하지 않는다. 프로세스 메모리와 Redis `weather:v1:state`(4일)에 두며, `REDIS_ENABLED=false`면 메모리만 쓰고 프로세스마다 따로 받는다. 잠금은 `weather:v1:sync-lock`(5분)이다.

### 켜고 끄기

| 방법 | 효과 |
|---|---|
| 관리자 화면 **날씨 > 운영 설정** (`weather_enabled`, 기본 `false`) | 두 API가 `enabled = false`, `available = false`로 응답한다. 자료 수집은 계속한다. 다른 워커에는 최대 10초 뒤 반영된다 |
| 환경 변수 `WEATHER_SYNC_ENABLED=false` | 그 프로세스가 기상청을 부르지 않는다. Redis에 값이 있으면 응답은 계속한다 |

---

## 공통 상태 필드

두 응답에 모두 있다. 시각은 모두 `+09:00`을 포함한 ISO 8601이고, 헤더는 `Cache-Control: no-store`다.

| 필드 | 타입 | 설명 |
|---|---|---|
| `campus` | `"asan"` \| `"cheonan"` | 요청한 캠퍼스 |
| `enabled` | boolean | 운영 스위치 |
| `available` | boolean | 보여줄 값이 있는지. `false`면 날씨 영역을 숨긴다 |
| `is_stale` | boolean | 갱신이 밀려 오래된 값인지 |
| `observed_at` | datetime \| null | 기온을 관측한 시각 |
| `updated_at` | datetime \| null | 서버가 기상청에서 마지막으로 새 값을 받은 시각 |
| `source` | string | `"기상청"`. 화면에 출처로 표시한다 |

**condition**: `clear`, `partly_cloudy`, `cloudy`, `rain`, `sleet`(비/눈), `snow`, `shower`(소나기), `unknown`

**오류**: `campus`가 없거나 잘못되면 422. 자료가 없거나 스위치가 꺼져도 200이다.

---

## GET /weather/current

- **쿼리**: `campus` (필수) `asan` \| `cheonan`

```json
{
  "campus": "asan",
  "enabled": true,
  "available": true,
  "is_stale": false,
  "observed_at": "2026-12-19T10:00:00+09:00",
  "updated_at": "2026-12-19T10:12:00+09:00",
  "source": "기상청",
  "temperature": 6,
  "condition": "cloudy",
  "is_day": true,
  "precipitation": {
    "is_now": false,
    "type": "rain",
    "starts_at": "2026-12-19T15:00:00+09:00",
    "probability": 80
  },
  "message": "15시부터 비 · 우산을 챙기세요",
  "message_basis": { "kind": "precipitation_later", "temperature": null, "rest_of_today_dry": false }
}
```

| 필드 | 설명 |
|---|---|
| `temperature` | 관측 기온(℃, 반올림한 정수) |
| `is_day` | 해가 떠 있는지. 아이콘 선택용 |
| `precipitation.type` | 지금 내리거나 오늘 안에 시작할 강수. 없으면 `null` |
| `precipitation.starts_at` | 오늘 안에 시작하는 시각. 이미 내리고 있거나 없으면 `null` |
| `precipitation.probability` | 강수가 있으면 그 시각의, 없으면 오늘 남은 시간 중 가장 높은 강수확률(%) |
| `message` | 22자 이내 문구. 상태와 예보를 모두 모르면 `null` |
| `message_basis.kind` | `precipitation_now` \| `precipitation_later` \| `heat` \| `cold` \| `condition` |
| `message_basis.temperature` | `heat`·`cold` 판단에 쓴 기온. 현재 기온이거나 오늘 최고·최저기온 |
| `message_basis.rest_of_today_dry` | 오늘 남은 시간에 비 소식이 없는지. 예보가 모자라거나 오래됐거나(단기예보 7시간 초과) 확률이 40% 이상이라 단정할 수 없으면 `null` |

### 홈 문구 규칙

위에서부터 먼저 맞는 것을 쓴다.

| 순서 | 조건 | 문구 |
|---|---|---|
| 1 | 지금 강수 관측 | `비 · 우산을 챙기세요`, `눈 · 길이 미끄러울 수 있어요` |
| 2 | 오늘 안에 강수 시작 | `15시부터 비 · 우산을 챙기세요`, `15시부터 눈 · 미끄럼 주의하세요` |
| 3 | 33℃ 이상 (15시 전에는 오늘 최고기온도 본다) | `무더위 · 물을 자주 드세요` |
| 3 | -12℃ 이하 (9시 전에는 오늘 최저기온도 본다) | `강추위 · 따뜻하게 입으세요` |
| 4 | 그 밖 | `맑음 · 오늘 비 소식 없음` |

- "비 소식 없음"은 오늘 남은 모든 시각의 강수형태와 강수확률을 알고, 단기예보가 오래되지 않았고, 강수가 없으며, 확률이 모두 40% 미만일 때만 붙인다. 아니면 `맑음`처럼 상태만 쓴다.
- 33℃와 -12℃는 [기상청 특보 기준](https://www.weather.go.kr/w/forecast/guide/standard.do)의 주의보 수치를 빌린 것이다. 실제 폭염특보는 체감온도와 지속 기간을 보므로 특보와 일치하지 않는다.

---

## GET /weather/forecast

- **쿼리**: `campus` (필수) `asan` \| `cheonan`

아래는 `hourly`와 `daily`를 줄인 예다.

```json
{
  "campus": "asan",
  "enabled": true,
  "available": true,
  "is_stale": false,
  "observed_at": "2026-12-19T10:00:00+09:00",
  "updated_at": "2026-12-19T10:12:00+09:00",
  "source": "기상청",
  "short_term_issued_at": "2026-12-19T08:00:00+09:00",
  "mid_term_issued_at": "2026-12-18T18:00:00+09:00",
  "current": { "temperature": 6, "condition": "cloudy", "is_day": true, "humidity": 45, "wind_speed": 2.1 },
  "hourly": [
    {
      "time": "2026-12-19T15:00:00+09:00",
      "temperature": 6,
      "condition": "rain",
      "is_day": true,
      "precipitation_type": "rain",
      "precipitation_probability": 80,
      "precipitation_amount": 0.1,
      "precipitation_amount_text": "1mm 미만",
      "snow_amount": 0.0,
      "snow_amount_text": null,
      "humidity": 50,
      "wind_speed": 3.4
    }
  ],
  "daily": [
    {
      "date": "2026-12-19",
      "min_temperature": -4,
      "max_temperature": 7,
      "am_condition": "clear",
      "pm_condition": "rain",
      "am_precipitation_probability": 10,
      "pm_precipitation_probability": 80,
      "source_type": "short"
    }
  ]
}
```

| 필드 | 설명 |
|---|---|
| `short_term_issued_at` / `mid_term_issued_at` | 단기예보·중기예보 발표 시각. 중기는 육상과 기온 중 오래된 쪽 |
| `current` | 관측이 오래됐으면 `null` |
| `hourly[].precipitation_type` | `rain` \| `sleet` \| `snow` \| `shower` \| `none`(없음) \| `null`(모름) |
| `hourly[].precipitation_amount` | 1시간 강수량(mm). 0은 강수 없음, `null`은 모름. 범위로 예보되면 아래 끝값(`1mm 미만` → 0.1, `30.0~50.0mm` → 30) |
| `hourly[].snow_amount` | 1시간 적설(cm). 규칙은 강수량과 같다 |
| `hourly[].*_amount_text` | 화면에 그대로 쓸 문자열. 없거나 모르면 `null` |
| `hourly[].humidity` / `wind_speed` | % / m/s |
| `daily[].source_type` | `short`(단기예보) \| `mid`(중기예보) \| `null`(자료 없음) |
