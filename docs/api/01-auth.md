# 01. 인증 · 앱 설정

[← 목차](README.md)

이 백엔드에는 서로 독립된 인증 체계가 두 갈래 있다.

| 구분 | 대상 | 신원 저장소 | 자격 증명 | 검증 코드 |
|---|---|---|---|---|
| **앱 사용자 인증** | 플러터 앱(택시팟) | Supabase Auth `auth.users` | Supabase access token (ES256 JWT) | `utils/supabase_security.py` `get_current_app_user` |
| **관리자 인증** | 관리자 웹(admin-v2 SPA, 레거시 HTML) | 자체 테이블 `users` (`is_admin=true`) | 세션 쿠키 또는 자체 발급 JWT(HS256, 2시간) | `utils/security.py` `get_current_admin`, `services/admin_auth.py` |

셔틀·시내버스·지하철·공지 조회 API는 인증이 없다. 앱에서 로그인이 필요한 기능은 택시팟뿐이다.

## 엔드포인트 목록

| 메서드 | 경로 | 인증 | 호출 주체 |
|---|---|---|---|
| GET | [`/api/app-auth/me`](#get-apiapp-authme) | Supabase Bearer | 플러터 앱 |
| DELETE | [`/api/app-auth/me`](#delete-apiapp-authme) | Supabase Bearer | 플러터 앱 |
| POST | [`/api/app-auth/review-otp`](#post-apiapp-authreview-otp) | 없음(고정 코드) | 플러터 앱(심사용 계정) |
| GET | [`/api/app-config`](#get-apiapp-config) | 없음 | 플러터 앱 |
| POST | [`/register`](#post-register) | 없음 | 호출처 없음 |
| POST | [`/login`](#post-login) | 없음 | 레거시 관리자 화면, API 클라이언트 |
| GET | [`/auth/session-status`](#get-authsession-status) | 관리자 세션 쿠키 | 레거시 셔틀 관리자 화면 |
| POST | [`/auth/token/refresh`](#post-authtokenrefresh) | 관리자 세션 쿠키 | admin-v2 SPA, 레거시 셔틀 관리자 화면 |

---

## 앱 사용자 인증 흐름 (학교 이메일 OTP)

앱은 Supabase Auth와 **직접** 통신해 로그인하고, 백엔드는 그 결과로 나온 access token의 서명과 claim만 검증한다. 백엔드는 비밀번호도 OTP도 다루지 않는다.

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant SB as Supabase Auth
    participant API as FastAPI
    participant JWKS as Supabase JWKS

    Note over App: 택시 메뉴 진입 → AuthViewModel.checkCurrentSession()
    App->>App: 저장된 세션 확인 (SecureAuthStorage)
    alt 세션 없음
        App->>SB: signInWithOtp(email, shouldCreateUser=true)
        Note over SB: Before User Created Hook이<br/>학교 도메인이 아니면 가입 거부
        SB-->>App: 메일로 6자리 인증번호 발송
        App->>SB: verifyOTP(email, token, type=email)
        SB-->>App: access token + refresh token
    else 세션 있음 (만료 시 refreshSession)
        App->>App: access token 확보
    end

    App->>API: GET /api/app-auth/me<br/>Authorization: Bearer {access token}
    API->>API: 헤더의 alg이 ES256인지 확인
    opt JWKS 캐시 없음/만료(5분)
        API->>JWKS: GET {project}/auth/v1/.well-known/jwks.json
        JWKS-->>API: 공개키 집합
    end
    API->>API: 서명·iss·aud·exp 검증 (leeway 30초)<br/>role, is_anonymous, email 도메인, amr(otp) 확인
    alt 검증 통과
        API-->>App: 200 { user_id }
        App->>App: 로컬 세션의 user id와 일치하는지 비교
        Note over App: 일치 → step = verified (택시 화면 진입)
    else 401 / 403
        API-->>App: 401 인증에 실패했습니다
        App->>SB: signOut(scope=local)
        Note over App: step = email (다시 인증)
    else 503 (JWKS를 가져올 수 없음)
        API-->>App: 503
        Note over App: step = serverUnavailable (재시도 버튼)
    end
```

### access token 검증 규칙

`verify_supabase_access_token` ([utils/supabase_security.py:152](../../utils/supabase_security.py)) 가 아래를 모두 확인한다. 하나라도 어긋나면 `401 인증에 실패했습니다`.

| 항목 | 조건 |
|---|---|
| 알고리즘 | 헤더 `alg` == `ES256` |
| 서명 | Supabase JWKS의 공개키로 검증 |
| `iss` | `{SUPABASE_PROJECT_URL}/auth/v1` |
| `aud` | `authenticated` |
| `exp`, `iat` | 유효 (허용 오차 30초) |
| 필수 claim | `iss, aud, exp, iat, sub, role, session_id, email, is_anonymous, amr` |
| `role` | `authenticated` |
| `is_anonymous` | 정확히 `false` |
| `email` | 도메인이 `vision.hoseo.edu` 이거나, `APP_AUTH_TEST_EMAILS`·`APP_AUTH_REVIEW_EMAILS` 에 등록된 주소 |
| `amr` | `method == "otp"` 인 항목이 하나 이상 (OTP로 로그인한 세션만 허용) |
| `sub`, `session_id` | UUID 형식 |

검증을 통과하면 `CurrentAppUser(user_id=sub)` 만 라우터에 전달된다. 이메일은 라우터로 넘기지 않는다.

**JWKS 캐시**: 키 집합을 5분간 메모리에 캐시한다. JWKS 요청이 실패하면 5초 동안은 다시 시도하지 않고 같은 오류를 돌려준다(`_BackoffJWKClient`). 이 경우 응답은 `503 인증 서비스를 일시적으로 사용할 수 없습니다`.

### 앱의 토큰 첨부·갱신 방식

`AuthenticatedApiClient` (앱 레포의 `lib/core/network/authenticated_api_client.dart`) 가 인증이 필요한 모든 요청을 감싼다.

```mermaid
flowchart TD
    A[요청 시작] --> B{세션 있음?}
    B -- 아니오 --> X[AuthenticationRequiredException<br/>요청을 보내지 않음]
    B -- 예 --> C{토큰 만료?}
    C -- 예 --> D[Supabase refreshSession<br/>동시 호출은 하나로 합침]
    C -- 아니오 --> E
    D --> E[Authorization: Bearer 첨부 후 전송]
    E --> F{응답 401 이고 GET?}
    F -- 아니오 --> G[응답 그대로 반환]
    F -- 예 --> H[강제 refresh 후 GET 1회 재시도]
    H --> G
```

- 401 자동 재시도는 **GET 요청에만** 적용된다. POST/PUT/PATCH/DELETE는 401을 그대로 돌려받는다.

---

## GET /api/app-auth/me

현재 access token이 유효한지 서버에 확인하고, 서버가 인식한 사용자 UUID를 돌려준다.

- **인증**: Supabase Bearer
- **소스**: [routers/app_auth.py:22](../../routers/app_auth.py)
- **앱 호출 위치**: `AuthRepository.fetchCurrentUserId()` — `lib/features/auth/repository/auth_repository.dart:32`

**요청**: 본문·파라미터 없음. 헤더 `Authorization: Bearer <supabase access token>`.

**응답 200** — 헤더 `Cache-Control: no-store`

| 필드 | 타입 | 설명 |
|---|---|---|
| `user_id` | UUID | Supabase `auth.users.id` (토큰의 `sub`) |

```json
{ "user_id": "3f2b1c9e-8a47-4f0d-9b61-2d5e7a1c4b80" }
```

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 401 | `인증이 필요합니다` | Authorization 헤더가 없거나 Bearer가 아님 |
| 401 | `인증에 실패했습니다` | 위 검증 규칙 중 하나라도 실패 |
| 503 | `인증 서비스를 일시적으로 사용할 수 없습니다` | `SUPABASE_PROJECT_URL` 미설정, 또는 JWKS 조회 실패 |

**동작**: DB를 조회하지 않는다. 토큰 검증 결과만 반환한다. 앱은 응답의 `user_id`가 로컬 Supabase 세션의 user id와 다르면 세션을 버리고 다시 인증시킨다.

---

## DELETE /api/app-auth/me

회원 탈퇴. Supabase 계정을 삭제한다.

- **인증**: Supabase Bearer
- **소스**: [routers/app_auth.py:31](../../routers/app_auth.py) → `services/account.py` `delete_account`
- **앱 호출 위치**: `AuthRepository.deleteAccount()` — `lib/features/auth/repository/auth_repository.dart:82`, `AuthViewModel.deleteAccount()`

**요청**: 본문 없음.

**응답 204** — 본문 없음, 헤더 `Cache-Control: no-store`

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 401 / 503 | (위와 동일) | 토큰 검증 실패 |
| 409 | `{"code": "ACTIVE_PARTY_EXISTS", "message": "진행 중인 택시팟을 먼저 나가거나 취소해주세요."}` | 출발 전 활성 택시팟에 참여 중 |

**동작**

```mermaid
flowchart TD
    A[DELETE /api/app-auth/me] --> B{활성 택시팟 있음?<br/>list_my_parties scope=active}
    B -- 예 --> C[409 ACTIVE_PARTY_EXISTS]
    B -- 아니오 --> D{이용 정지 중?<br/>active_suspension}
    D -- 예 --> E[이메일 HMAC을 키로<br/>taxi_sanction_holds 에 남은 정지 저장<br/>이미 있으면 더 긴 쪽 유지]
    D -- 아니오 --> F
    E --> F[auth.users 에서 계정 삭제]
    F --> G[commit → 204]
    G --> H[앱: signOut scope=local]
```

- 정지 중에 탈퇴해도 같은 이메일로 재가입하면 정지가 이어지도록, 이메일 원문이 아닌 **서버 비밀키(`SECRET_KEY`)로 만든 HMAC-SHA256**(`email_hold_key`)으로 남은 정지를 보관한다. 재가입 후 이어받는 시점은 [06-taxi.md](06-taxi.md#get-apitaximerestriction) 참고.
- `auth.users` 행 삭제 시 택시팟·참여 기록은 FK로 함께 삭제되고, 채팅 메시지의 발신자는 비워진다.
- 신고·제재 기록은 계정과 FK로 묶여 있지 않아 기존 보관 기간을 따른다.
- 이미 발급된 access token은 만료 전까지 서명상 유효하므로, 앱이 204를 받은 즉시 로컬 세션을 지운다.

---

## POST /api/app-auth/review-otp

앱 심사용 계정 전용. 심사자는 메일함을 열 수 없으므로, 미리 정한 고정 코드를 내면 서버가 Supabase 관리자 API로 진짜 일회용 인증번호를 받아 돌려준다. 앱은 그 번호로 평소와 같은 OTP 인증을 한다.

- **인증**: 없음 (고정 코드 자체가 자격 증명)
- **소스**: [routers/app_auth.py:47](../../routers/app_auth.py) → `services/review_login.py` `issue_review_otp`
- **앱 호출 위치**: `AuthRepository.exchangeReviewCode()` — `lib/features/auth/repository/auth_repository.dart:56`, `AuthViewModel.verifyOtp()`

**요청 본문** (`application/json`)

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `email` | string | 예 | 최대 254자. 서버에서 trim + 소문자화 |
| `code` | string | 예 | 최대 64자. 서버에서 trim |

**응답 200** — 헤더 `Cache-Control: no-store`

| 필드 | 타입 | 설명 |
|---|---|---|
| `otp` | string | Supabase가 발급한 일회용 이메일 인증번호 |

**에러** — `detail`은 `{"code": ..., "message": ...}` 객체

| 상태 | code | 발생 조건 |
|---|---|---|
| 404 | `REVIEW_LOGIN_DISABLED` | `APP_AUTH_REVIEW_EMAILS`, `APP_AUTH_REVIEW_CODE`, `SUPABASE_SERVICE_ROLE_KEY` 중 하나라도 미설정 |
| 403 | `INVALID_REVIEW_CODE` | 심사용 이메일이 아니거나 코드 불일치 (어느 쪽이 틀렸는지 구분하지 않음) |
| 429 | `REVIEW_LOGIN_RATE_LIMITED` | 같은 심사용 이메일로 10분 안에 5회 실패 |
| 502 | `REVIEW_LOGIN_UNAVAILABLE` | Supabase 관리자 API 호출 실패 또는 응답에 `email_otp` 없음 |
| 503 | `인증 서비스를 일시적으로 사용할 수 없습니다` | `SUPABASE_PROJECT_URL` 미설정 |

**동작**

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant API as FastAPI
    participant SB as Supabase Auth

    Note over App: 이메일이 APP_AUTH_REVIEW_EMAILS 에 있으면<br/>sendOtp()는 메일을 보내지 않고 OTP 입력 단계로 이동
    App->>API: POST /api/app-auth/review-otp { email, code }
    API->>API: 실패 횟수 확인 (10분 창, 5회)
    API->>API: hmac.compare_digest(code, APP_AUTH_REVIEW_CODE)
    API->>SB: POST /auth/v1/admin/generate_link<br/>{ type: magiclink, email } (service_role 키)
    SB-->>API: { email_otp }
    API-->>App: 200 { otp }
    App->>SB: verifyOTP(email, otp, type=email)
    SB-->>App: access token
    App->>API: GET /api/app-auth/me
```

- 실패 횟수는 **프로세스 메모리**(`_failures`)에 저장된다. 워커가 여러 개면 워커별로 따로 세고, 재시작하면 초기화된다.
- 등록되지 않은 주소는 실패 횟수를 세지 않는다(기록이 무한히 쌓이는 것을 막기 위함).
- 성공하면 해당 이메일의 실패 기록을 지운다.

---

## GET /api/app-config

로그인 없이 읽는 앱 기능 스위치. 홈 화면에 택시 메뉴를 보여줄지 결정한다.

- **인증**: 없음
- **소스**: [routers/app_config.py:12](../../routers/app_config.py) → `services/app_settings.py` `is_taxi_enabled`
- **앱 호출 위치**: `TaxiAvailabilityService._fetchSwitch()` — `lib/features/taxi/services/taxi_availability_service.dart:78`

**응답 200** — 헤더 `Cache-Control: no-store`

| 필드 | 타입 | 설명 |
|---|---|---|
| `taxi_enabled` | boolean | 택시 서비스 운영 여부. 설정 행이 없으면 `true` |

**동작**

- `app_settings` 테이블의 `taxi_enabled` 키(JSON 문자열)를 읽는다. 값은 관리자가 [`PUT /api/admin-v2/app-settings`](07-admin-v2.md) 로 바꾼다.
- 프로세스 메모리에 **10초** 캐시한다. 워커가 여러 개여도 최대 10초 안에 새 값이 반영된다.
- 테이블이 없는 등 DB 오류가 나면 기본값 `true`로 응답한다(500을 내지 않음).

**앱 측 동작**

```mermaid
flowchart TD
    S[앱 시작 / 포그라운드 복귀 / 택시 화면에서 복귀] --> A[GET /api/app-config<br/>타임아웃 5초]
    A -- 성공 --> B[taxiEnabled 갱신 + 기기에 저장]
    A -- 실패 --> C[마지막 저장 값 사용<br/>첫 설치면 false]
    B --> D{taxiEnabled?}
    C --> D
    D -- true --> M[택시 메뉴 표시]
    D -- false --> E{로그인 세션 있음?}
    E -- 아니오 --> H[택시 메뉴 숨김]
    E -- 예 --> F[GET /api/taxi/my-parties scope=active<br/>GET /api/taxi/my-parties scope=recent_chats]
    F --> G{진행 중 팟이 있거나<br/>chat_status=writable 채팅 있음?}
    G -- 예 --> M
    G -- 아니오 --> H
```

서비스를 꺼도, 이미 약속이 잡힌 사용자는 약속을 마칠 수 있도록 메뉴가 유지된다.

---

## 관리자 인증

관리자는 자체 `users` 테이블(`is_admin = true`)로 인증한다. 방식이 세 가지 공존한다.

| 방식 | 발급 | 사용처 |
|---|---|---|
| **세션 쿠키** | `POST /login`, `POST /api/admin-v2/auth/login`, 레거시 `POST /admin/login` 이 `request.session["user_id"]` 를 설정 | admin-v2 의 `/api/admin-v2/*` 전체 (SPA는 이 방식만 사용) |
| **JWT (HS256, 2시간)** | `POST /login` (JSON·OAuth2 폼), `POST /auth/token/refresh` | `Depends(get_current_admin)` 이 붙은 엔드포인트: `/shuttle/admin/*`, `/notices` 쓰기, 캐시 무효화. `/api/admin-v2/*` 도 쿠키가 없으면 이 토큰을 받는다 |
| **세션 → JWT 교환** | `POST /auth/token/refresh` | admin-v2 SPA가 셔틀 관리 API를 부르기 전에 호출 |

세션 쿠키는 Starlette `SessionMiddleware` 가 `SESSION_SECRET_KEY`(없으면 `SECRET_KEY`)로 서명한다. JWT는 `SECRET_KEY`로 서명하며 payload는 `{ "sub": <관리자 이메일>, "exp": ... }`.

```mermaid
sequenceDiagram
    autonumber
    participant SPA as admin-v2 SPA
    participant API as FastAPI
    participant DB as Postgres

    SPA->>API: POST /api/admin-v2/auth/login { email, password }
    API->>DB: users 조회, bcrypt 검증, is_admin 확인
    API-->>SPA: 200 + Set-Cookie: session=...
    Note over SPA: 이후 /api/admin-v2/* 는 쿠키만으로 호출

    Note over SPA: 셔틀 시간표 화면 진입 (shuttleApi.ts)
    SPA->>API: POST /auth/token/refresh (쿠키)
    API-->>SPA: { access_token, token_type: bearer }
    SPA->>API: POST /shuttle/admin/schedules<br/>Authorization: Bearer {access_token}
    API->>API: get_current_admin: JWT 검증 → users 조회 → is_admin 확인
    API-->>SPA: 201
```

### `get_current_admin` 이 내는 에러 (JWT 방식 공통)

| 상태 | detail | 발생 조건 |
|---|---|---|
| 401 | `Not authenticated` | Authorization 헤더 없음 (FastAPI `OAuth2PasswordBearer` 기본 응답) |
| 401 | `인증에 실패했습니다` | 서명·만료 검증 실패, `sub` 없음, 해당 이메일 사용자 없음 |
| 403 | `관리자 권한이 필요합니다` | `is_admin` 이 false |

---

## POST /register

새 사용자를 `users` 테이블에 추가한다.

- **인증**: 없음
- **소스**: [routers/auth.py:16](../../routers/auth.py)
- **호출처**: 플러터 앱·admin-v2·템플릿 어디에서도 호출하지 않음

**요청 본문** (`application/json`)

| 필드 | 타입 | 필수 |
|---|---|---|
| `email` | string | 예 |
| `password` | string | 예 |

**응답 200**

```json
{ "message": "User registered successfully" }
```

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 400 | `Email already registered` | 같은 이메일이 이미 있음 |
| 422 | (FastAPI 검증 오류) | 필드 누락 |

**동작**: 비밀번호를 bcrypt로 해시해 저장한다. `is_admin`, `is_verified` 는 기본값 `false`로 만들어지므로, 이 API로 만든 계정은 관리자 로그인이 되지 않는다(관리자 권한은 DB에서 직접 부여).

---

## POST /login

관리자 로그인. 요청 형식에 따라 응답이 달라진다.

- **인증**: 없음
- **소스**: [routers/auth.py:36](../../routers/auth.py)

**요청 형식별 처리**

| Content-Type | 조건 | 아이디 필드 | 성공 응답 | 실패 응답 |
|---|---|---|---|---|
| `application/x-www-form-urlencoded` | `grant_type=password` (폼 또는 쿼리) | `username` | 200 JSON 토큰 | JSON 에러 |
| `application/x-www-form-urlencoded` | 그 외 (브라우저 폼) | `email` 또는 `username` | 303 → `/admin` | 303 → `/admin/login?error=...` |
| `application/json` | — | `username` 또는 `email` | 200 JSON 토큰 | JSON 에러 |
| 그 외 | — | — | — | 415 |

공통 필드: `password`.

**응답 200** (API 방식)

```json
{ "access_token": "eyJhbGciOiJIUzI1NiIs...", "token_type": "bearer" }
```

성공하면 방식과 무관하게 **세션 쿠키도 함께** 설정된다(`session["user_id"]`).

**에러** (API 방식)

| 상태 | detail | 발생 조건 |
|---|---|---|
| 400 | `이메일(아이디)와 비밀번호를 입력해주세요` | 아이디 또는 비밀번호 누락 |
| 401 | `아이디 또는 비밀번호가 틀렸습니다` | 사용자 없음 또는 비밀번호 불일치 |
| 403 | `관리자 권한이 필요합니다` | `is_admin` 이 false |
| 415 | `지원하지 않는 요청 형식입니다` | 폼·JSON 이외의 Content-Type |

브라우저 폼 방식의 실패는 상태 코드 303과 함께 `/admin/login?error=<메시지>` 로 보낸다.

---

## GET /auth/session-status

현재 관리자 세션 쿠키가 유효한지 확인한다.

- **인증**: 관리자 세션 쿠키
- **소스**: [routers/auth.py:130](../../routers/auth.py)
- **호출처**: `templates/shuttle_admin.html`

**응답 200**

```json
{ "status": "authenticated", "user_id": 1 }
```

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 401 | `인증이 필요합니다` | 세션에 `user_id` 없음, 사용자 없음, 또는 관리자가 아님 |

---

## POST /auth/token/refresh

관리자 세션 쿠키를 2시간짜리 JWT로 교환한다. 이름과 달리 기존 토큰을 받지 않으며, **세션 쿠키만** 본다.

- **인증**: 관리자 세션 쿠키
- **소스**: [routers/auth.py:156](../../routers/auth.py)
- **호출처**: `frontend-admin/src/lib/shuttleApi.ts:25`, `templates/shuttle_admin.html`

**요청**: 본문 없음.

**응답 200**

```json
{ "access_token": "eyJhbGciOiJIUzI1NiIs...", "token_type": "bearer" }
```

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 401 | `인증이 필요합니다` | 세션에 `user_id` 없음, 사용자 없음, 또는 관리자가 아님 |
