# 호통 백엔드 API 명세서

호서대학교 통학 정보 앱 "호통"의 백엔드(FastAPI) 엔드포인트 명세와 동작 원리. 코드를 직접 읽어 작성했으며, 플러터 앱(`hsro`)이 각 API를 어디서 어떻게 호출하는지도 함께 적었다.

- 기준 커밋: `c1fe84d` (develop)
- 운영 주소: `https://hotong.click`
- 대상: HTTP 엔드포인트 105개, WebSocket 7개

## 문서 구성

| 문서 | 내용 | 엔드포인트 |
|---|---|---|
| **README** (이 문서) | 전체 아키텍처, 인증 방식, 공통 규칙, 전체 색인 | `/`, `/health` |
| [01. 인증 · 앱 설정](01-auth.md) | 학교 이메일 OTP 로그인, 회원 탈퇴, 심사용 로그인, 관리자 로그인, 기능 스위치 | 8 |
| [02. 셔틀버스](02-shuttle.md) | 노선·정류장·시간표 조회, 날짜별 운행 유형, 여정 검색, 시간표 관리 | 25 |
| [03. 시내버스](03-city-bus.md) | 실시간 버스 위치 (WebSocket), 시간표 버전 | HTTP 5 + WS 5 |
| [04. 지하철](04-subway.md) | 1호선 천안·아산역 실시간 도착 (WebSocket), 시간표 | HTTP 3 + WS 1 |
| [05. 공지](05-notice.md) | 일반 공지, 긴급 공지 | 7 |
| [06. 택시팟](06-taxi.md) | 팟 생성·참여·채팅, 신고·차단·제재, 푸시 알림 | HTTP 22 + WS 1 |
| [07. 관리자 API](07-admin-v2.md) | admin-v2 SPA용: 공지(이미지 업로드 포함)·셔틀 정류장·택시 운영·신고 처리 | 31 |
| [08. 캠퍼스 날씨](08-weather.md) | 아산·천안캠퍼스 현재 날씨와 시간별·요일별 예보 (기상청) | 2 |
| [09. 호통 AI 채팅](09-ai.md) | Gemini 3.1 Flash-Lite 기반 서버 주도 교통·생활 AI 채팅 및 예산 제어 | 2 |

각 문서는 **엔드포인트 목록 → 동작 원리(다이어그램) → 엔드포인트별 상세** 순서다. 다이어그램은 Mermaid로 작성돼 GitHub와 PyCharm(Mermaid 플러그인)에서 바로 렌더링된다.

---

## 전체 아키텍처

```mermaid
flowchart TB
    subgraph Clients[클라이언트]
        APP[Flutter 앱 hsro]
        SPA[관리자 SPA<br/>frontend-admin]
    end

    subgraph Server["서버 (docker-compose)"]
        NGX[Nginx<br/>TLS 종료, 리버스 프록시<br/>/admin-v2/ 정적 서빙]
        API[FastAPI / uvicorn :8000<br/>단일 프로세스]
        REDIS[(Redis 7<br/>캐시 + Pub/Sub)]
    end

    subgraph Supabase
        PG[(Postgres<br/>스키마 bus_service)]
        AUTH[Supabase Auth<br/>auth.users, JWKS]
        CRON[pg_cron<br/>야간 정리 작업]
    end

    subgraph External[외부 서비스]
        DATA[공공데이터포털<br/>버스 위치, 기상청 예보]
        SEOUL[서울 열린데이터광장<br/>지하철 도착·시간표]
        FCM[Firebase Cloud Messaging]
        GH[GitHub Pages<br/>bus_times.json 등 정적 데이터]
    end

    APP -->|HTTPS / WSS| NGX
    SPA -->|HTTPS| NGX
    NGX --> API
    API <--> REDIS
    API <--> PG
    API -->|JWKS 조회, 관리자 API| AUTH
    API -->|폴링| DATA
    API -->|폴링| SEOUL
    API -->|푸시 발송| FCM
    APP -->|OTP 로그인 직접| AUTH
    APP -->|시간표 파일 직접| GH
    FCM -.알림.-> APP
    CRON --> PG
    AUTH --- PG
```

### 구성 요소

| 구성 요소 | 역할 | 근거 |
|---|---|---|
| **Nginx** | 80→443 리다이렉트, TLS 종료, FastAPI 프록시, admin-v2 SPA 정적 서빙, `/notices/latest` 장애 폴백 | [nginx/nginx.conf](../../nginx/nginx.conf) |
| **FastAPI** | 모든 API. `uvicorn main:app` 단일 프로세스(워커 옵션 없음) | [Dockerfile](../../Dockerfile), [main.py](../../main.py) |
| **Redis** | ① 셔틀·버스·지하철 응답 캐시 ② 택시 실시간 이벤트 Pub/Sub ③ 푸시 중복 방지 키 | `utils/redis_client.py`, `utils/taxi_realtime.py` |
| **Postgres (Supabase)** | 모든 영속 데이터. 앱 테이블은 `bus_service` 스키마(`search_path` 로 지정), 사용자 계정은 Supabase의 `auth.users` | `db_config.py` |
| **Supabase Auth** | 앱 사용자의 이메일 OTP 로그인과 토큰 발급. 백엔드는 토큰 서명만 검증 | `utils/supabase_security.py` |
| **pg_cron** | 택시 채팅·기록의 보존 기한 정리(매일 새벽) | `alembic/versions/*` |

### 백그라운드 작업

FastAPI 프로세스 안에서 요청과 무관하게 도는 작업. 서버 시작 시 한 번 만들어진다.

| 작업 | 주기 | 동작 조건 | 문서 |
|---|---|---|---|
| 시내버스 위치 폴링·브로드캐스트 | 5초 | WebSocket 접속자가 있을 때만 | [03](03-city-bus.md#동작-원리) |
| 지하철 도착 정보 폴링·브로드캐스트 | 10초 | WebSocket 접속자가 있을 때만 | [04](04-subway.md#동작-원리) |
| 지하철 시간표 갱신 | 매일 02:00 | 항상 | [04](04-subway.md#시간표-갱신-주기) |
| 캠퍼스 날씨 갱신 | 기상청 발표 시각마다 | `WEATHER_SYNC_ENABLED` 가 `false` 가 아닐 때 | [08](08-weather.md#동작-원리) |
| 택시 푸시 발송 | 메시지마다 | `FIREBASE_CREDENTIALS_B64` 설정 시 | [06](06-taxi.md#푸시-알림) |

### 데이터가 클라이언트에 도달하는 세 가지 방식

| 방식 | 사용처 | 특징 |
|---|---|---|
| **HTTP 요청·응답** | 대부분 | 셔틀은 Redis 캐시(24시간)를 거친다 |
| **WebSocket 브로드캐스트** | 시내버스, 지하철 | 인증 없음. 서버가 주기적으로 같은 데이터를 모든 접속자에게 푸시. 접속자 목록은 프로세스 메모리 |
| **WebSocket + Redis Pub/Sub** | 택시팟 | 인증 필요. 사용자별 채널로 개인화된 이벤트 전달. 여러 프로세스에서도 동작 |

---

## 요청 처리 경로

### Nginx 라우팅

| location | 처리 | 타임아웃 |
|---|---|---|
| `/ws/` | FastAPI로 WebSocket 프록시 (`/ws/bus*`, `/ws/taxi`) | 읽기 3600초 |
| `/subway/ws` | FastAPI로 WebSocket 프록시 | 읽기 3600초 |
| `/admin-v2/`, `/admin-v2/assets/` | 정적 파일 (SPA). 없는 경로는 `index.html` | — |
| `= /notices/latest` | FastAPI 프록시. 502/503/504면 정적 `notices_latest.json` 으로 대체 | 연결 3초, 읽기 5초 |
| `/api/` | FastAPI 프록시. 오류·타임아웃 시 다음 업스트림 재시도 설정 | 60초 |
| `/health` | FastAPI 프록시 (액세스 로그 없음) | — |
| `*.js, *.css, *.png …` | FastAPI 프록시 + 1년 캐시 헤더 | — |
| `/` (그 외 전부) | FastAPI 프록시 (`/shuttle/*`, `/buses`, `/subway/*`, `/notices/*` 등) | 60초 |

요청 본문 최대 크기: 10MB.

### FastAPI 미들웨어

요청은 아래 순서로 통과한다(나중에 등록된 것이 바깥쪽).

1. **CORSMiddleware** — 모든 출처·메서드·헤더 허용, 자격 증명 허용
2. **SessionMiddleware** — 서명된 `session` 쿠키. 키는 `SESSION_SECRET_KEY`(없으면 `SECRET_KEY`). 관리자 로그인에만 쓰인다
3. **APIMonitorMiddleware** — 요청 수·상태 코드 집계(프로세스 메모리). `/admin` 으로 시작하는 경로는 제외

---

## 인증 방식

| 방식 | 대상 엔드포인트 | 자격 증명 | 검증 | 상세 |
|---|---|---|---|---|
| **없음** | 셔틀·시내버스·지하철·공지·날씨 조회, `/api/app-config`, `/health` | — | — | — |
| **Supabase Bearer** | `/api/app-auth/me`, `/api/taxi/*`, `/ws/taxi` | Supabase access token (ES256 JWT) | JWKS 서명 검증 + 학교 이메일 도메인 + OTP 로그인 여부 | [01](01-auth.md#access-token-검증-규칙) |
| **관리자 JWT** | `/shuttle/admin/*`, `/notices` 쓰기, 캐시 무효화 | 자체 발급 JWT (HS256, 2시간) | `SECRET_KEY` 서명 + `users.is_admin` | [01](01-auth.md#관리자-인증) |
| **관리자 세션** | `/api/admin-v2/*`, `/auth/session-status`, `/auth/token/refresh` | `session` 쿠키 | `users.is_admin` | [01](01-auth.md#관리자-인증) |

앱 사용자(`auth.users`, UUID)와 관리자(`users`, 정수 ID)는 **완전히 별개의 계정 체계**다.

---

## 공통 규칙

### 에러 응답

FastAPI 기본 형식 `{"detail": …}` 을 쓴다. `detail` 의 모양은 도메인마다 다르다.

| 모양 | 사용처 | 예 |
|---|---|---|
| 문자열 | 인증, 셔틀, 시내버스, 지하철, 공지, admin-v2의 비택시 영역 | `{"detail": "공지사항을 찾을 수 없습니다"}` |
| 객체 `{code, message}` | 택시(앱·관리자), 회원 탈퇴, 심사용 로그인 | `{"detail": {"code": "PARTY_FULL", "message": "택시팟 정원이 마감되었습니다."}}` |
| 배열 | 422 입력 검증 실패 (FastAPI 자동 생성) | `{"detail": [{"loc": ["query", "date"], "msg": "Field required", …}]}` |

### 시각 표기

| 도메인 | 형식 | 기준 |
|---|---|---|
| 택시 | ISO 8601, 오프셋 포함 | UTC |
| 긴급 공지 | ISO 8601, **오프셋 없음** | KST |
| 셔틀 | `HH:MM:SS` (time), `YYYY-MM-DD` (date) | KST (날짜 개념만 있음) |
| 지하철 시간표 | `HH:MM:SS` 문자열 | KST |
| 날씨 | ISO 8601, 오프셋(`+09:00`) 포함 | KST |
| 서버 내부 판단 (버스 운행 시간대, 지하철 평일/주말, 02:00 작업) | 서버 로컬 시각 | 컨테이너 `TZ=Asia/Seoul` |

### 앱의 서버 주소

앱은 `assets/.env` 의 `BASE_URL`(기본 `https://hotong.click`)을 쓴다. WebSocket은 `https` → `wss` 로 바꿔 같은 호스트에 붙는다.

---

## 서버 상태 확인

### GET /

- **소스**: [main.py:82](../../main.py)
- **인증**: 없음

**응답 200**

```json
{ "message": "Welcome to University Transport Service" }
```

### GET /health

API·Redis·DB 연결 상태.

- **소스**: [main.py:86](../../main.py)
- **인증**: 없음

**응답 200**

| 필드 | 값 | 판정 |
|---|---|---|
| `api` | `healthy` | 항상 |
| `redis` | `healthy` / `unhealthy` / `disabled` | `PING` 결과. `REDIS_ENABLED=false` 면 `disabled` |
| `database` | `healthy` / `unhealthy` | `SELECT 1` 성공 여부 |

```json
{ "api": "healthy", "redis": "healthy", "database": "healthy" }
```

DB가 죽어도 200에 `"database": "unhealthy"` 로 응답한다. 반면 Redis에 연결할 수 없으면 `PING` 예외가 잡히지 않아 500이 된다.

---

## 환경 변수

코드에서 읽는 것만 정리했다.

| 변수 | 필수 | 용도 |
|---|---|---|
| `SUPABASE_URL` | 예 | **Postgres 접속 문자열** (이름과 달리 Auth URL이 아님). 비밀번호 자리에 `[YOUR-PASSWORD]` 를 둔다 |
| `SUPABASE_PASSWORD` | 예 | 위 자리표시자에 들어갈 DB 비밀번호 |
| `DATABASE_SCHEMA` | 아니오 | 기본 `bus_service` |
| `DATABASE_POOL_SIZE` / `DATABASE_MAX_OVERFLOW` / `DATABASE_POOL_TIMEOUT` | 아니오 | 기본 5 / 0 / 10 |
| `SECRET_KEY` | 예 | 관리자 JWT 서명, 탈퇴자 정지 보류 HMAC |
| `SESSION_SECRET_KEY` | 아니오 | 세션 쿠키 서명. 없으면 `SECRET_KEY` |
| `REDIS_ENABLED` | 아니오 | 기본 `true`. `false` 면 **캐시만** 끈다(택시 실시간은 계속 Redis 사용) |
| `REDIS_PASSWORD` | 예 | |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB` | 아니오 | 택시 실시간 연결에만 적용. 캐시용 연결은 호스트 `redis`, 포트 6379 고정 |
| `SUPABASE_PROJECT_URL` | 택시 사용 시 | `https://<ref>.supabase.co`. 토큰 발급자·JWKS 주소의 기준. 없으면 앱 인증 API가 503 |
| `APP_AUTH_TEST_EMAILS` | 아니오 | 학교 도메인이 아니어도 허용할 이메일(쉼표 구분) |
| `APP_AUTH_REVIEW_EMAILS` / `APP_AUTH_REVIEW_CODE` / `SUPABASE_SERVICE_ROLE_KEY` | 아니오 | 셋 다 있어야 심사용 로그인이 켜진다 |
| `API_KEY` | 예 | 공공데이터포털 키(URL 인코딩된 값). 버스 위치·공휴일·날씨가 함께 쓴다 |
| `WEATHER_SYNC_ENABLED` | 아니오 | 기본 `true`. `false` 면 그 프로세스가 기상청 자료를 받지 않는다 |
| `SEOUL_SUBWAY_KEY` | 예 | 서울 열린데이터광장 지하철 API 키 |
| `FIREBASE_CREDENTIALS_B64` | 아니오 | FCM 서비스 계정 JSON의 base64. 없으면 푸시가 꺼진다 |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | AI 사용 시 | 호통 AI 서버 API 키 및 모델 ID (기본 `gemini-3.1-flash-lite-preview`) |
| `FIREBASE_PROJECT_NUMBER` | App Check 시 | Firebase App Check JWT 검증용 프로젝트 번호 |

---

## 전체 엔드포인트 색인

"앱" 열은 플러터 앱이 호출하는지 여부다.

### 인증 · 설정 — [01-auth.md](01-auth.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| GET | `/api/app-auth/me` | Supabase | ● |
| DELETE | `/api/app-auth/me` | Supabase | ● |
| POST | `/api/app-auth/review-otp` | 없음 | ● |
| GET | `/api/app-config` | 없음 | ● |
| POST | `/register` | 없음 | |
| POST | `/login` | 없음 | |
| GET | `/auth/session-status` | 관리자 세션 | |
| POST | `/auth/token/refresh` | 관리자 세션 | |

### 셔틀 — [02-shuttle.md](02-shuttle.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| GET | `/shuttle/routes` | 없음 | ● |
| GET | `/shuttle/routes/{route_id}/stations` | 없음 | ● |
| GET | `/shuttle/stations` | 없음 | ● |
| GET | `/shuttle/stations/route-memberships` | 없음 | ● |
| GET | `/shuttle/stations/{station_id}/schedules` | 없음 | ● |
| GET | `/shuttle/stations/{station_id}/schedules-by-date` | 없음 | ● |
| GET | `/shuttle/schedules` | 없음 | |
| GET | `/shuttle/schedules-by-date` | 없음 | ● |
| GET | `/shuttle/schedules/{schedule_id}/stops` | 없음 | ● |
| GET | `/shuttle/schedule-type-by-date` | 없음 | ● |
| GET | `/shuttle/schedule-types` | 없음 | |
| GET | `/shuttle/schedule-exceptions` | 없음 | |
| GET | `/shuttle/journey-destinations` | 없음 | ● |
| GET | `/shuttle/journeys` | 없음 | ● |
| POST | `/shuttle/admin/schedule-types` | 관리자 JWT | |
| PUT | `/shuttle/admin/schedule-types/{schedule_type}` | 관리자 JWT | |
| DELETE | `/shuttle/admin/schedule-types/{schedule_type}` | 관리자 JWT | |
| POST | `/shuttle/admin/schedules` | 관리자 JWT | |
| PUT | `/shuttle/admin/schedules/{schedule_id}` | 관리자 JWT | |
| DELETE | `/shuttle/admin/schedules/{schedule_id}` | 관리자 JWT | |
| POST | `/shuttle/admin/schedule-exceptions` | 관리자 JWT | |
| PUT | `/shuttle/admin/schedule-exceptions/{exception_id}` | 관리자 JWT | |
| DELETE | `/shuttle/admin/schedule-exceptions/{exception_id}` | 관리자 JWT | |
| POST | `/shuttle/admin/clear-cache` | 관리자 JWT | |
| POST | `/shuttle/cache/invalidate` | 관리자 JWT | |

### 시내버스 — [03-city-bus.md](03-city-bus.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| WS | `/ws/bus` | 없음 | ● |
| WS | `/ws/bus/asan/up` | 없음 | ● |
| WS | `/ws/bus/asan/down` | 없음 | |
| WS | `/ws/bus/cheonan/up` | 없음 | ● |
| WS | `/ws/bus/cheonan/down` | 없음 | |
| GET | `/buses` | 없음 | ● |
| GET | `/buses/{route_name}` | 없음 | |
| GET | `/bus-timetable/version` | 없음 | ● |
| POST | `/cache/invalidate` | 관리자 JWT | |
| POST | `/admin/clear-cache` | 관리자 JWT | |

### 지하철 — [04-subway.md](04-subway.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| WS | `/subway/ws` | 없음 | ● |
| GET | `/subway/schedule` | 없음 | ● |
| GET | `/subway/{station_name}` | 없음 | |
| GET | `/subway/` | 없음 | |

### 공지 — [05-notice.md](05-notice.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| GET | `/notices/` | 없음 | ● |
| GET | `/notices/latest` | 없음 | ● |
| GET | `/notices/{notice_id}` | 없음 | |
| POST | `/notices/` | 관리자 JWT | |
| PUT | `/notices/{notice_id}` | 관리자 JWT | |
| DELETE | `/notices/{notice_id}` | 관리자 JWT | |
| GET | `/emergency-notices/latest` | 없음 | ● |

### 택시팟 — [06-taxi.md](06-taxi.md)

모두 Supabase Bearer 인증, 모두 앱이 호출한다.

| 메서드 | 경로 |
|---|---|
| GET | `/api/taxi/home` |
| GET | `/api/taxi/locations` |
| GET | `/api/taxi/parties` |
| GET | `/api/taxi/my-parties` |
| POST | `/api/taxi/parties` |
| GET | `/api/taxi/parties/{party_id}` |
| PATCH | `/api/taxi/parties/{party_id}` |
| POST | `/api/taxi/parties/{party_id}/join` |
| DELETE | `/api/taxi/parties/{party_id}/members/me` |
| POST | `/api/taxi/parties/{party_id}/cancel` |
| PUT | `/api/taxi/parties/{party_id}/recruitment` |
| GET | `/api/taxi/parties/{party_id}/messages` |
| PUT | `/api/taxi/parties/{party_id}/messages/read` |
| POST | `/api/taxi/parties/{party_id}/reports` |
| POST | `/api/taxi/parties/{party_id}/blocks` |
| GET | `/api/taxi/me/blocks` |
| DELETE | `/api/taxi/me/blocks/{block_id}` |
| GET | `/api/taxi/me/restriction` |
| POST | `/api/taxi/me/sanctions/{sanction_id}/ack` |
| PUT | `/api/taxi/me/terms` |
| PUT | `/api/taxi/me/push-token` |
| DELETE | `/api/taxi/me/push-token` |
| WS | `/ws/taxi` |

### 캠퍼스 날씨 — [08-weather.md](08-weather.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| GET | `/weather/current` | 없음 | 예정 |
| GET | `/weather/forecast` | 없음 | 예정 |

### 호통 AI — [09-ai.md](09-ai.md)

| 메서드 | 경로 | 인증 | 앱 |
|---|---|---|---|
| POST | `/api/ai/chat` | 없음 (선택: App Check) | 예정 |
| GET | `/api/admin-v2/ai/usage` | 관리자 세션 | |

### 관리자 — [07-admin-v2.md](07-admin-v2.md)

모두 `/api/admin-v2` 접두사, 관리자 세션(또는 JWT) 인증. 앱은 호출하지 않는다.

| 메서드 | 경로 |
|---|---|
| POST | `/auth/login` (인증 없음) |
| POST | `/auth/logout` (인증 없음) |
| GET | `/auth/session` |
| GET · POST | `/notices` |
| PUT · DELETE | `/notices/{notice_id}` |
| POST | `/notice-images` |
| GET · POST | `/emergency-notices` |
| PUT · DELETE | `/emergency-notices/{notice_id}` |
| GET · POST | `/shuttle-stations` |
| PUT · DELETE | `/shuttle-stations/{station_id}` |
| GET | `/shuttle-timetable` |
| GET · PUT | `/app-settings` |
| GET · POST | `/taxi-locations` |
| PUT · DELETE | `/taxi-locations/{location_id}` |
| GET | `/taxi-parties` |
| POST | `/taxi-parties/{party_id}/cancel` |
| GET | `/taxi-reports` |
| GET · PATCH | `/taxi-reports/{report_id}` |
| POST | `/taxi-reports/{report_id}/sanction` |
| GET | `/taxi-sanctions` |
| POST | `/taxi-sanctions/{sanction_id}/revoke` |

---

## 확인 필요 사항

문서를 쓰면서 코드에서 발견한, 의도와 다르게 동작할 수 있는 지점들. **코드는 수정하지 않았고** 사실만 기록한다.

| # | 위치 | 내용 | 영향 |
|---|---|---|---|
| 1 | `routers/bus.py:760`, `:807` | `POST /cache/invalidate` 가 같은 파일에 두 번 선언됨. 먼저 등록된 760행(`route_name` 방식)만 실행되고 807행(`pattern` 방식)은 호출되지 않음 | 807행은 죽은 코드. [상세](03-city-bus.md#post-cacheinvalidate) |
| 2 | `routers/bus.py:820` | `GET /bus-timetable/version` 에서 `version` 필드가 없을 때 404를 내려 하지만, 같은 `try` 의 `except Exception` 이 잡아 500 `"404: Version field not found"` 로 바뀜 | 상태 코드가 의도와 다름 |
| 3 | `routers/shuttle.py:443`, `:1200` | `/shuttle/journeys` 와 `/shuttle/schedule-exceptions` 는 캐시에 넣는 값에 `time`·`date` 객체가 있어 `json.dumps` 가 실패하고, `set_cache` 가 예외를 삼킴 | 두 API는 캐시되지 않고 매번 DB 조회. 응답은 정상. [상세](02-shuttle.md#캐시-키) |
| 4 | `routers/shuttle.py:1117`, `routers/bus.py:798` | "셔틀 캐시 무효화"라는 설명과 달리 `delete_pattern("*")` 로 Redis DB 0의 **모든 키**를 삭제 | 버스 위치 캐시, `subway:cheonan_starting_trains`, 택시 푸시 중복 방지 키까지 함께 지워짐 |
| 5 | `routers/subway.py:153`, `:347` | Redis 사용 시 천안 출발 열차 목록(`subway:cheonan_starting_trains`)은 매일 02:00 시간표 갱신 때만 채워짐. 서버 시작 시 DB에 시간표가 이미 있으면 갱신을 건너뛰므로 키가 없을 수 있음 | 키가 없는 동안(예: 4번의 전체 삭제 이후 ~ 다음 02:00) 천안 기점 열차가 "출발 대기"로 바뀌지 않음 |
| 6 | `routers/subway.py:498` | `GET /subway/{station_name}` 의 직접 조회 경로는 WebSocket 루프와 달리 서동탄행·병점행 제외, "출발 대기" 치환, 도착 완료 제외를 하지 않음 | 캐시 유무에 따라 같은 API의 결과가 달라짐. [상세](04-subway.md#get-subwaystation_name) |
| 7 | `nginx/nginx.conf:101` | `/notices/latest` 의 `proxy_pass` 에 경로가 고정돼 있어 쿼리스트링(`notice_type`)이 FastAPI로 전달되지 않음 | Nginx를 거치면 유형 필터가 무시됨. 앱은 쿼리 없이 호출하므로 현재는 영향 없음 |
| 8 | `busmap_viewmodel.dart:203` (앱) | 앱이 `/ws/bus` 연결 후 `{"route": …}` 를 보내지만 서버는 `ping` 외의 메시지를 무시 | 동작에는 문제 없음. 불필요한 전송 |
| 9 | `routers/auth.py:16` | `POST /register` 가 인증 없이 열려 있고 호출처가 없음. 만든 계정은 `is_admin=false` 라 관리자 기능에 접근할 수 없음 | 누구나 `users` 테이블에 행을 추가할 수 있음 |
| 10 | `README.md` (레포 루트) | 택시팟 설명이 "출발 시각: 현재로부터 10분 이후, 최대 7일 이내"로 돼 있으나, 코드(`services/taxi.py:29`, `:453`)는 **5분 이후, 오늘·내일만, 5분 단위** | 루트 README가 현재 코드와 다름 |
| 11 | `main.py:86` | `/health` 에서 Redis `ping()` 예외를 잡지 않음 | Redis 연결 불가 시 `"redis": "unhealthy"` 가 아니라 500 |

## 검증 방법과 한계

- **누락 검사**: 라우터 파일의 데코레이터(`@router.get(...)` 등)를 정규식으로 뽑아 문서의 엔드포인트 제목과 대조했다. 범위 내 109개 경로(HTTP 102 + WS 7) 중 문서에 없는 것은 없다. 시내버스의 그룹별 WebSocket 4개는 한 절에 묶어 기술했다.
- **실행 검증은 하지 못했다**: `from main import app` 으로 실제 등록 경로를 덤프하려 했으나, 로컬 Windows 환경에 `tzdata` 패키지가 없어 `ZoneInfo("Asia/Seoul")` 에서 import가 실패했다. 따라서 이 명세는 **코드 정독 기반**이며, 실제 서버 응답으로 확인한 것은 아니다.
- **예시 JSON의 값은 설명용**이다. 필드 구성과 타입은 스키마 코드에서 가져왔지만, 노선명·정류장명·ID 같은 구체적인 값은 실제 DB 데이터가 아니다.
- **외부 API 필드**(버스 위치의 `gpslati` 등, 지하철의 `arvlMsg2` 등)는 서버가 스키마를 강제하지 않는 부분이 있어, 외부 API 응답이 바뀌면 달라질 수 있다.
