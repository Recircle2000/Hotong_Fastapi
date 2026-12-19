# 07. 관리자 API (admin-v2)

[← 목차](README.md)

관리자 웹(React SPA, `frontend-admin/`)이 쓰는 JSON API. 모든 경로는 `/api/admin-v2` 접두사를 가진다. 소스는 [routers/admin_v2.py](../../routers/admin_v2.py), 호출 측은 [frontend-admin/src/lib/api.ts](../../frontend-admin/src/lib/api.ts).

플러터 앱은 이 API를 호출하지 않는다. 다만 여기서 바꾼 값이 앱 동작에 영향을 준다 — 각 절의 "앱에 미치는 영향" 참고.

SPA 자체는 Nginx가 `/admin-v2/` 에서 정적 파일로 서빙한다(`frontend-admin/dist`).

## 공통 규칙

### 인증

`get_admin_api_user` ([routers/admin_v2.py:105](../../routers/admin_v2.py)) 가 로그인·로그아웃을 제외한 모든 엔드포인트를 지킨다. 두 방식 중 하나면 통과한다.

| 순서 | 방식 | 조건 |
|---|---|---|
| 1 | 세션 쿠키 | `session["user_id"]` 의 사용자가 `users.is_admin = true` |
| 2 | Bearer JWT | `Authorization: Bearer <토큰>` 의 `sub`(이메일) 사용자가 `is_admin = true`. [`POST /login`](01-auth.md#post-login) 이 발급하는 HS256 토큰 |

SPA는 세션 쿠키만 쓴다(`fetch` 에 `credentials: "include"`).

| 상태 | detail | 조건 |
|---|---|---|
| 401 | `인증이 필요합니다.` | 둘 다 실패 |

### 에러 형식

| 도메인 | `detail` 형식 |
|---|---|
| 인증, 공지, 긴급공지, 셔틀 정류장 | 문자열 |
| 택시 (거점·팟·신고·제재) | 객체 `{"code": ..., "message": ...}` |
| 입력 검증 (422) | FastAPI 기본 배열 |

SPA의 `apiRequest` 는 `detail` 이 문자열이면 그대로, 객체면 `message` 를 꺼내 오류로 표시한다.

### 사용자 익명화

관리자에게도 앱 사용자의 이메일·UUID를 보여주지 않는다. 대신 **`target_key` / `reporter_key`** — 사용자 UUID의 SHA-256 앞 6자리(16진수) — 를 쓴다. 앱의 내정보 화면에 표시되는 고유번호(`restriction.user_key`)와 같은 값이라, 사용자가 이의제기할 때 이 번호로 대상을 찾는다.

## 엔드포인트 목록

| 분류 | 메서드 | 경로 |
|---|---|---|
| 인증 | POST | [`/auth/login`](#post-apiadmin-v2authlogin) |
| | POST | [`/auth/logout`](#post-apiadmin-v2authlogout) |
| | GET | [`/auth/session`](#get-apiadmin-v2authsession) |
| 공지 | GET | [`/notices`](#get-apiadmin-v2notices) |
| | POST | [`/notices`](#post-apiadmin-v2notices) |
| | PUT | [`/notices/{notice_id}`](#put-apiadmin-v2noticesnotice_id) |
| | DELETE | [`/notices/{notice_id}`](#delete-apiadmin-v2noticesnotice_id) |
| 공지 이미지 | POST | [`/notice-images`](#post-apiadmin-v2notice-images) |
| 긴급공지 | GET | [`/emergency-notices`](#get-apiadmin-v2emergency-notices) |
| | POST | [`/emergency-notices`](#post-apiadmin-v2emergency-notices) |
| | PUT | [`/emergency-notices/{notice_id}`](#put-apiadmin-v2emergency-noticesnotice_id) |
| | DELETE | [`/emergency-notices/{notice_id}`](#delete-apiadmin-v2emergency-noticesnotice_id) |
| 셔틀 | GET | [`/shuttle-stations`](#get-apiadmin-v2shuttle-stations) |
| | POST | [`/shuttle-stations`](#post-apiadmin-v2shuttle-stations) |
| | PUT | [`/shuttle-stations/{station_id}`](#put-apiadmin-v2shuttle-stationsstation_id) |
| | DELETE | [`/shuttle-stations/{station_id}`](#delete-apiadmin-v2shuttle-stationsstation_id) |
| | GET | [`/shuttle-timetable`](#get-apiadmin-v2shuttle-timetable) |
| | PUT | [`/shuttle-timetable/{schedule_type}/routes/{route_id}`](#put-apiadmin-v2shuttle-timetableschedule_typeroutesroute_id) |
| | DELETE | [`/shuttle-timetable/{schedule_type}`](#delete-apiadmin-v2shuttle-timetableschedule_type) |
| | GET | [`/shuttle-schedule-types`](#get-apiadmin-v2shuttle-schedule-types) |
| | POST | [`/shuttle-schedule-types/{schedule_type}/copy`](#post-apiadmin-v2shuttle-schedule-typesschedule_typecopy) |
| | GET | [`/shuttle-schedule-calendar`](#get-apiadmin-v2shuttle-schedule-calendar) |
| | GET | [`/shuttle-schedule-types/{schedule_type}/delete-preview`](#get-apiadmin-v2shuttle-schedule-typesschedule_typedelete-preview) |
| | DELETE | [`/shuttle-schedule-types/{schedule_type}`](#delete-apiadmin-v2shuttle-schedule-typesschedule_type) |
| 앱 설정 | GET | [`/app-settings`](#get-apiadmin-v2app-settings) |
| | PUT | [`/app-settings`](#put-apiadmin-v2app-settings) |
| 택시 거점 | GET | [`/taxi-locations`](#get-apiadmin-v2taxi-locations) |
| | POST | [`/taxi-locations`](#post-apiadmin-v2taxi-locations) |
| | PUT | [`/taxi-locations/{location_id}`](#put-apiadmin-v2taxi-locationslocation_id) |
| | DELETE | [`/taxi-locations/{location_id}`](#delete-apiadmin-v2taxi-locationslocation_id) |
| 택시팟 | GET | [`/taxi-parties`](#get-apiadmin-v2taxi-parties) |
| | POST | [`/taxi-parties/{party_id}/cancel`](#post-apiadmin-v2taxi-partiesparty_idcancel) |
| 택시 신고 | GET | [`/taxi-reports`](#get-apiadmin-v2taxi-reports) |
| | GET | [`/taxi-reports/{report_id}`](#get-apiadmin-v2taxi-reportsreport_id) |
| | PATCH | [`/taxi-reports/{report_id}`](#patch-apiadmin-v2taxi-reportsreport_id) |
| | POST | [`/taxi-reports/{report_id}/sanction`](#post-apiadmin-v2taxi-reportsreport_idsanction) |
| 택시 제재 | GET | [`/taxi-sanctions`](#get-apiadmin-v2taxi-sanctions) |
| | POST | [`/taxi-sanctions/{sanction_id}/revoke`](#post-apiadmin-v2taxi-sanctionssanction_idrevoke) |

표의 경로는 `/api/admin-v2` 를 생략한 것이다.

---

# 인증

```mermaid
sequenceDiagram
    autonumber
    participant SPA as admin-v2 SPA
    participant API as FastAPI
    participant DB as Postgres

    Note over SPA: 페이지 로드 (AuthProvider)
    SPA->>API: GET /api/admin-v2/auth/session (쿠키)
    alt 쿠키 유효
        API-->>SPA: 200 { authenticated, user }
    else 없음/무효
        API-->>SPA: 401
        Note over SPA: /login 화면으로 이동
        SPA->>API: POST /api/admin-v2/auth/login { email, password }
        API->>DB: users 조회 → bcrypt 검증 → is_admin 확인
        API-->>SPA: 200 + Set-Cookie: session=…
    end

    Note over SPA: 이후 모든 호출에 쿠키 자동 첨부
    SPA->>API: GET /api/admin-v2/notices
    API-->>SPA: 200

    Note over SPA: 셔틀 시간표 편집 화면만 예외
    SPA->>API: POST /auth/token/refresh (쿠키)
    API-->>SPA: { access_token }
    SPA->>API: POST /shuttle/admin/schedules (Bearer)

    SPA->>API: POST /api/admin-v2/auth/logout
    API-->>SPA: 200 (세션 비움)
```

셔틀 시간표의 **조회·표 편집·일괄 삭제**는 이 문서의 `/shuttle-timetable` 계열을, **CSV·붙여넣기 등록과 일정 유형·예외 관리**는 [`/shuttle/admin/*`](02-shuttle.md#관리-api)(JWT 방식)을 쓴다. 그래서 SPA가 세션을 JWT로 한 번 바꾸는 단계가 있다.

## POST /api/admin-v2/auth/login

- **소스**: [routers/admin_v2.py:116](../../routers/admin_v2.py) → `services/admin_auth.py`
- **인증**: 없음

**요청 본문**

| 필드 | 타입 | 필수 |
|---|---|---|
| `email` | string | 예 |
| `password` | string | 예 |

**응답 200** + `Set-Cookie: session=…`

```json
{ "authenticated": true, "user": { "id": 1, "email": "admin@example.com", "is_admin": true } }
```

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 401 | `로그인 실패: 아이디 또는 비밀번호가 올바르지 않습니다.` | 사용자 없음 또는 비밀번호 불일치 |
| 403 | `관리자 권한이 없습니다.` | `is_admin` 이 false |

## POST /api/admin-v2/auth/logout

- **소스**: [routers/admin_v2.py:131](../../routers/admin_v2.py)
- **인증**: 없음 (세션이 없어도 성공)

**응답 200**: `{ "success": true }` — 세션 전체를 비운다.

## GET /api/admin-v2/auth/session

현재 로그인 상태 확인.

- **소스**: [routers/admin_v2.py:137](../../routers/admin_v2.py)

**응답 200**: 로그인 응답과 같은 형식 / **401** `인증이 필요합니다.`

---

# 공지

앱이 읽는 [`/notices`](05-notice.md) 와 같은 `notices` 테이블을 다룬다.

## GET /api/admin-v2/notices

- **소스**: [routers/admin_v2.py:142](../../routers/admin_v2.py)

**응답 200**: `AdminNoticeResponse[]` — 고정 우선, 최신순

| 필드 | 타입 |
|---|---|
| `id` | int |
| `title` | string |
| `content` | string |
| `notice_type` | string (`App` / `update` / `shuttle` / `citybus`) |
| `is_pinned` | boolean |
| `created_at` | datetime \| null |

## POST /api/admin-v2/notices

- **소스**: [routers/admin_v2.py:151](../../routers/admin_v2.py) → `services/admin_notice.py`

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 | 검증 |
|---|---|---|---|---|
| `title` | string | 예 | — | 1~255자 |
| `content` | string | 예 | — | 1자 이상 |
| `notice_type` | string | 아니오 | `App` | 알 수 없는 값은 오류 없이 `App` 으로 저장 |
| `is_pinned` | boolean | 아니오 | `false` | |

**응답 201**: 생성된 `AdminNoticeResponse`

## PUT /api/admin-v2/notices/{notice_id}

- **소스**: [routers/admin_v2.py:168](../../routers/admin_v2.py)

**요청 본문**: 생성과 동일. **전체 교체**다 — 생략한 `notice_type`·`is_pinned` 는 기본값(`App`, `false`)으로 덮어쓴다.

**응답 200** / **404** `공지사항을 찾을 수 없습니다.`

## DELETE /api/admin-v2/notices/{notice_id}

- **소스**: [routers/admin_v2.py:189](../../routers/admin_v2.py)

**응답 204** / **404** `공지사항을 찾을 수 없습니다.`

**앱에 미치는 영향**: 다음 `GET /notices/latest`·`GET /notices/` 호출부터 바로 반영된다(캐시 없음).

## POST /api/admin-v2/notice-images

공지·긴급공지 편집기에서 넣는 이미지를 Supabase Storage 공개 버킷 `notice-images` 에 올리고 공개 URL을 돌려준다.
편집기(Toast UI의 `addImageBlobHook`)가 이 URL을 본문에 `![설명](url)` 로 넣으므로, 이미지는 공지 `content` 마크다운 안에 URL로 저장된다. 별도 DB 컬럼은 없다.

**편집기 쪽 처리**(`frontend-admin/src/lib/imageResize.ts`): 올리기 전에 브라우저가 JPEG·PNG·WebP를 긴 변 2048px로 줄이고(EXIF 회전 반영, 캔버스로 다시 만들어 메타데이터 없음), 줄인 결과가 5MB 이하인지 본다. 원본은 30MB까지 고를 수 있다. GIF와 브라우저가 읽지 못하는 파일은 그대로 보내 서버가 판단한다. 서버 처리·한도는 이와 별개로 항상 적용된다(API를 직접 부르는 경우 대비).

- **소스**: [routers/admin_v2.py:235](../../routers/admin_v2.py) → `services/notice_image.py`, `services/supabase_storage.py`
- **요청**: `multipart/form-data`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `kind` | string | 예 | `notice` (일반 공지) / `emergency` (긴급공지). 저장 폴더만 다르다 |
| `file` | file | 예 | JPEG·PNG·WebP·GIF, 5MB 이하 |

형식은 `Content-Type` 이나 파일명이 아니라 파일 앞부분 시그니처로 판별한다. SVG·HEIC는 받지 않는다.

**올리기 전 재저장(Pillow)**: 받은 이미지를 같은 형식으로 다시 저장해서 올린다.
- EXIF(촬영 위치 GPS·기기 정보 등)·XMP·주석·PNG 텍스트를 버린다. 색 프로필(ICC)은 남긴다.
- EXIF 회전 정보는 픽셀에 반영한다(세로로 찍은 사진이 눕지 않음).
- 정지 이미지는 긴 변을 2048px로 줄인다(작으면 그대로). JPEG은 1/2~1/8 크기로 디코딩해서 줄인다.
- JPEG·정지 WebP는 품질 90으로 다시 인코딩한다. 휴대폰 JPEG에 붙은 깊이·HDR 맵(MPO의 추가 장)은 버리고 본 사진만 남긴다.
- 움직이는 GIF·WebP·PNG는 줄이지 않고, 프레임과 프레임별 표시 시간을 유지한다.
- 실제로 디코딩되지 않으면 거절한다.
- 해상도 한도: JPEG 5,000만 화소, PNG·WebP·GIF 600만 화소, 움직이는 이미지 300프레임·전체 3,000만 화소.
  운영 서버 메모리(약 412MB)에 맞춰 처리 중 최대 메모리가 100MB 안팎이 되도록 정한 값이다. 처리는 프로세스당 한 번에 하나씩 한다.
저장 경로는 `notices/{uuid}.{형식}` / `emergency-notices/{uuid}.{형식}` 이고 원본 파일명은 쓰지 않는다.
업로드는 서버가 `SUPABASE_SERVICE_ROLE_KEY` 로만 한다. 버킷에도 같은 크기·형식 제한이 걸려 있다(alembic `c0d1e2f3a4b5`).

**처리 순서**: 관리자 인증(세션 쿠키 또는 관리자 JWT)을 먼저 확인하고, 통과한 요청만 본문을 읽는다.
`File()`/`Form()` 파라미터를 쓰면 FastAPI가 인증 전에 본문을 임시 파일로 받아 두므로 일부러 직접 파싱한다.
`Content-Length` 가 5MB + 64KB를 넘으면 본문을 읽지 않고 413을 낸다. 파일은 1개, 일반 필드는 `kind` 1개만 받는다.

**응답 201**

```json
{
  "url": "https://<project>.supabase.co/storage/v1/object/public/notice-images/notices/3f2a...e1.png",
  "path": "notices/3f2a...e1.png"
}
```

**에러**

| 상태 | detail | 조건 |
|---|---|---|
| 400 | `빈 파일은 올릴 수 없습니다.` | 파일 크기 0 |
| 400 | (multipart 오류) | 파일 2개 이상, 필드 초과 등 |
| 400 | `이미지 파일을 읽을 수 없습니다. 손상되지 않은 파일인지 확인해 주세요.` | 시그니처만 맞고 디코딩되지 않음, 시그니처와 실제 형식이 다름 |
| 401 | `인증이 필요합니다.` | 관리자 세션 없음 |
| 413 | `이미지는 5MB 이하만 올릴 수 있습니다.` | 5MB 초과(`Content-Length` 사전 검사, 재저장 결과 포함) |
| 413 | `이미지 해상도가 너무 큽니다. 크기를 줄여서 올려 주세요.` | 위 해상도 한도 초과 |
| 413 | `움직이는 이미지의 프레임이 너무 많거나 큽니다.` | 300프레임 초과 또는 전체 3,000만 화소 초과 |
| 415 | `JPG, PNG, WebP, GIF 이미지만 올릴 수 있습니다.` | 허용하지 않는 형식 |
| 422 | `kind는 notice 또는 emergency여야 합니다.` / `이미지 파일이 없습니다.` | `kind` 누락·알 수 없는 값, `file` 누락 |
| 502 | `이미지를 저장소에 올리지 못했습니다.` | Storage 요청 실패, 서비스 롤 키 없음 |

**쓰이지 않는 이미지 정리**: 공지·긴급공지를 생성·수정·삭제하면 응답 뒤 백그라운드에서 정리 작업이 돈다.
두 테이블 본문 전체에서 이 버킷의 URL을 모은 뒤, 어디에도 없고 올린 지 24시간이 지난 파일만 지운다.
수정 때 뺀 이미지, 삭제된 공지의 이미지, 올려 놓고 저장하지 않은 초안 이미지가 여기서 지워지고, 여러 공지가 같은 이미지를 쓰면 남는다.
참조는 연결된 DB에서 세고 삭제는 `SUPABASE_PROJECT_URL` 의 버킷에서 하므로, 둘이 같은 Supabase 프로젝트일 때만 돈다(DB 주소의 사용자명 `postgres.<ref>` 또는 호스트 `db.<ref>.supabase.co` 로 확인). 테스트 SQLite나 로컬 Postgres에 운영 키가 같이 있어도 운영 이미지를 지우지 않는다. 실패해도 로그만 남기고 공지 저장에는 영향이 없다.

---

# 긴급공지

앱이 읽는 [`/emergency-notices/latest`](05-notice.md#get-emergency-noticeslatest) 의 원본.

**AdminEmergencyNoticeResponse**

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `category` | string | `shuttle` / `asan_citybus` / `cheonan_citybus` / `subway` |
| `category_label` | string | `셔틀 긴급공지` / `아산 시내버스 긴급공지` / `천안 시내버스 긴급공지` / `지하철 긴급공지` |
| `title` | string | |
| `content` | string | |
| `created_at` | datetime | 노출 시작 (KST, 오프셋 없음) |
| `end_at` | datetime | 노출 종료 (KST, 오프셋 없음) |
| `status` | string | 아래 표 |

| status | 조건 (현재 KST 시각 기준) |
|---|---|
| `pending` | `created_at` 이 미래 — 예약됨 |
| `active` | `created_at` ≤ 지금 ≤ `end_at` — 앱에 노출 중 |
| `expired` | `end_at` 이 과거 |

## GET /api/admin-v2/emergency-notices

- **소스**: [routers/admin_v2.py:201](../../routers/admin_v2.py)

**응답 200**: 전체 목록(만료 포함), `created_at` 내림차순

## POST /api/admin-v2/emergency-notices

- **소스**: [routers/admin_v2.py:213](../../routers/admin_v2.py) → `services/admin_emergency_notice.py`

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `category` | string | 예 | 위 4개 값 중 하나 |
| `title` | string | 예 | 1~255자 |
| `content` | string | 예 | 1자 이상 |
| `created_at` | datetime | 예 | 노출 시작. 미래로 주면 예약 |
| `end_at` | datetime | 예 | 노출 종료 |

시각에 오프셋이 있으면 KST로 변환해 저장하고, 없으면 KST로 간주해 그대로 저장한다.

**응답 201**

**에러**

| 상태 | detail |
|---|---|
| 400 | `유효하지 않은 구분 값입니다.` |
| 400 | `생성 시각은 종료 시각보다 늦을 수 없습니다.` |

## PUT /api/admin-v2/emergency-notices/{notice_id}

- **소스**: [routers/admin_v2.py:235](../../routers/admin_v2.py)

**요청 본문**: 생성과 동일 (전체 교체)

**응답 200** / **404** `긴급공지 정보를 찾을 수 없습니다.` / **400** (위와 동일)

## DELETE /api/admin-v2/emergency-notices/{notice_id}

- **소스**: [routers/admin_v2.py:255](../../routers/admin_v2.py)

**응답 204** / **404** `긴급공지 정보를 찾을 수 없습니다.`

**앱에 미치는 영향**: 같은 카테고리에 `active` 인 공지가 여러 개면 앱에는 `created_at` 이 가장 최근인 하나만 뜬다. 앱은 화면에 들어올 때마다 다시 조회한다.

---

# 셔틀

## GET /api/admin-v2/shuttle-stations

- **소스**: [routers/admin_v2.py:270](../../routers/admin_v2.py)

**응답 200**: `AdminShuttleStationResponse[]` — **비활성 포함** 전체. 활성 먼저, 그 안에서 ID 오름차순

| 필드 | 타입 |
|---|---|
| `id` | int |
| `name` | string |
| `latitude` | float |
| `longitude` | float |
| `description` | string \| null |
| `image_url` | string \| null |
| `is_active` | boolean |

앱용 [`GET /shuttle/stations`](02-shuttle.md#get-shuttlestations) 는 활성 정류장만 주고 `is_active` 필드가 없다.

## POST /api/admin-v2/shuttle-stations

- **소스**: [routers/admin_v2.py:294](../../routers/admin_v2.py) → `services/admin_shuttle_station.py`

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 | 검증 |
|---|---|---|---|---|
| `name` | string | 예 | — | 1~255자 |
| `latitude` | float | 예 | — | -90 ~ 90 |
| `longitude` | float | 예 | — | -180 ~ 180 |
| `description` | string \| null | 아니오 | `null` | 최대 500자. 빈 문자열은 `null` |
| `image_url` | string \| null | 아니오 | `null` | 최대 500자 |
| `is_active` | boolean | 아니오 | `true` | |

**응답 201**

## PUT /api/admin-v2/shuttle-stations/{station_id}

- **소스**: [routers/admin_v2.py:318](../../routers/admin_v2.py)

**요청 본문**: 생성과 동일 (전체 교체)

**응답 200** / **404** `셔틀 정류장을 찾을 수 없습니다.`

## DELETE /api/admin-v2/shuttle-stations/{station_id}

- **소스**: [routers/admin_v2.py:345](../../routers/admin_v2.py)

**응답 204** / **404** `셔틀 정류장을 찾을 수 없습니다.`

정류장을 지우면 그 정류장의 `schedule_stops` 행도 함께 지워진다(FK `ON DELETE CASCADE`). 시간표에서 빼지 않고 숨기기만 하려면 `is_active: false` 로 수정한다.

**캐시 무효화** (생성·수정·삭제 공통, `invalidate_shuttle_station_cache`)

`stations:*`, `station_schedules:*`, `schedule_stops:*`, `station_route_memberships:*`, `route_stations:*`, `shuttle_journey_destinations:*`, `shuttle_journeys:*`

**앱에 미치는 영향**: 비활성화한 정류장은 앱의 정류장 목록·지도·여정 검색에서 사라진다. 이름을 바꾸면 [논리 정류장 묶기](02-shuttle.md#핵심-원리-3--논리-정류장-묶기-여정-검색)(`[출발]`/`[도착]`, `(천캠방향)` 접미사 등)에 영향을 줄 수 있다.

## GET /api/admin-v2/shuttle-timetable

전체 시간표를 **운행 유형 → 노선 → 정류장 × 회차** 표 형태로 한 번에 받는다.

- **소스**: [routers/admin_v2.py:282](../../routers/admin_v2.py) → `services/shuttle_timetable.py` `build_admin_shuttle_timetable`

**응답 200**: `AdminShuttleTimetableSection[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `anchor_id` | string | 화면 내 이동용 ID (`schedule-type-1` …) |
| `schedule_type` | string | 유형 코드 |
| `schedule_type_name` | string | 표시명. `schedule_types` 에 없는 코드면 코드 그대로 |
| `is_active` | boolean | |
| `is_base_type` | boolean | 요일·공휴일 기본 유형(`Weekday`, `Weekday_friday`, `Saturday`, `Holiday`). 유형 삭제가 막힌다 |
| `routes` | array | 아래 |
| `route_count` | int | |
| `schedule_count` | int | 이 유형의 전체 회차 수 |

`routes[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `route_id` | int | |
| `route_name` | string | |
| `direction` | string | `UP` / `DOWN` |
| `stations` | array | 표의 열. `{station_id, station_name, stop_order}` |
| `rows` | array | 표의 행(회차). `{number, schedule_id, times}` |
| `schedule_count` | int | |

```json
[
  {
    "anchor_id": "schedule-type-1",
    "schedule_type": "Weekday",
    "schedule_type_name": "평일",
    "is_active": true,
    "route_count": 1,
    "schedule_count": 2,
    "routes": [
      {
        "route_id": 1, "route_name": "아산 → 천안", "direction": "UP", "schedule_count": 2,
        "stations": [
          { "station_id": 1, "station_name": "아산캠퍼스 [출발]", "stop_order": 1 },
          { "station_id": 3, "station_name": "천안아산역", "stop_order": 2 },
          { "station_id": 7, "station_name": "천안캠퍼스 [도착]", "stop_order": 3 }
        ],
        "rows": [
          { "number": 1, "schedule_id": 120, "times": ["08:00", "08:20", "08:50"] },
          { "number": 2, "schedule_id": 121, "times": ["09:00", "—", "09:40"] }
        ]
      }
    ]
  }
]
```

**구성 규칙**

- 열(`stations`): 그 유형·노선의 **모든 회차가 지나는 정류장의 합집합**. 정류장마다 가장 작은 `stop_order` 를 기준으로 정렬한다.
- 행(`rows`): 회차를 `start_time` → `end_time` → ID 순으로 정렬하고 1부터 번호를 매긴다.
- `times[i]` 는 `stations[i]` 의 도착 시각(`HH:MM`). 그 회차가 서지 않는 정류장은 `—`.
- 유형 순서: `schedule_types.id` 순. 회차가 하나도 없는 유형은 나오지 않는다.

### 시간표 붙여넣기 등록 흐름

엑셀·PDF에서 복사한 시간표를 붙여넣어 여러 회차를 한 번에 등록하는 기능은 **서버에 전용 API가 없다.** SPA가 텍스트를 해석해 회차별로 기존 API를 반복 호출한다.

```mermaid
sequenceDiagram
    autonumber
    participant AD as 관리자
    participant SPA as admin-v2 SPA
    participant API as FastAPI
    participant R as Redis

    AD->>SPA: 노선·운행 유형 선택
    SPA->>API: GET /shuttle/routes/{route_id}/stations
    AD->>SPA: 복사한 시간표 붙여넣기
    SPA->>SPA: parsePastedTimetable<br/>탭 구분(엑셀) 또는 HH:MM 추출(PDF)<br/>빈 칸 위치가 모호한 행 표시
    AD->>SPA: 열 ↔ 정류장 매칭 확인, "등록"
    SPA->>API: POST /auth/token/refresh
    loop 회차마다 순서대로
        SPA->>API: POST /shuttle/admin/schedules { route_id, schedule_type, start_time, end_time, stops }
        API->>R: 셔틀 캐시 무효화
        API-->>SPA: 201 { id }
    end
    SPA->>API: GET /api/admin-v2/shuttle-timetable (화면 갱신)
```

회차마다 별도 요청·별도 트랜잭션이므로, 중간에 실패하면 그 앞까지 등록된 회차는 남는다.

CSV 일괄 등록도 같은 방식이다. 시간표 관리 화면의 [CSV 내보내기]로 받은 파일은 노선마다 `routeID` 행으로 시작하는 블록이 이어진 형식이라, 그대로 다시 올리면 노선별로 나눠 등록된다(`stationName`·`노선` 행은 사람이 읽는 용도라 무시한다).

## PUT /api/admin-v2/shuttle-timetable/{schedule_type}/routes/{route_id}

시간표 관리 화면의 [표 편집]에서 고친 노선 표 하나를 통째로 저장한다. 서버가 DB와 비교해 **바뀐 회차만** 고친다.

- **소스**: `routers/admin_v2_shuttle_timetable.py` → `services/shuttle_timetable_admin.py` `save_route_timetable`
- 기존 회차는 ID를 유지한 채 정류장 시각을 바꾼다. 그래서 지연 제보의 결행·정상 기록(`shuttle_run_overrides`)이 남는다.
- `schedule_id` 가 null인 행은 새 회차로 만들고, 요청에 없는 기존 회차는 지운다(`rows: []` 면 노선 시간표 전체 삭제).
- `start_time`/`end_time` 은 그 행의 첫·마지막 시각으로 정한다. 칸의 `stop_order` 는 `station_ids` 순서(1부터)를 따른다.
- 정류장 순서와 시각이 같은 회차는 건드리지 않는다(예전 데이터의 `stop_order` 가 1, 2, 4처럼 띄어 있어도 그대로 둔다).
- 한 트랜잭션으로 처리하고, 바뀐 것이 있을 때만 셔틀 캐시를 비운다. 해당 노선·유형의 회차 행을 `SELECT ... FOR UPDATE` 로 잠가 동시 저장이 섞이지 않게 한다.
- `base_schedule_ids` 는 회차가 늘거나 줄었는지만 본다. 같은 회차의 시각을 두 사람이 동시에 고치면 나중 저장이 이긴다.

**요청**

```json
{
  "station_ids": [1, 3, 7],
  "base_schedule_ids": [120, 121],
  "rows": [
    { "schedule_id": 120, "times": ["08:00", "08:25", "08:50"] },
    { "schedule_id": null, "times": ["12:00", null, "12:40"] }
  ]
}
```

| 필드 | 설명 |
|---|---|
| `station_ids` | 표의 열(정류장) 순서. 1~80개, 중복 불가 |
| `rows[].times` | `station_ids` 와 같은 길이. `HH:MM`, 서지 않으면 null |
| `base_schedule_ids` | 편집을 시작할 때 화면에 있던 회차 ID 전부. DB와 다르면 409 |

**응답 200**: `{ "schedule_type": "Weekday", "route_id": 1, "created_count": 1, "updated_count": 1, "deleted_count": 1, "unchanged_count": 0 }`

| 상태 | `detail.code` | 경우 |
|---|---|---|
| 400 | `INVALID_ROW` | 행의 칸 수가 정류장 수와 다름 |
| 400 | `EMPTY_ROW` | 시각이 하나도 없는 행 |
| 400 | `TIME_ORDER` | 뒤 정류장 시각이 앞 정류장보다 이름(같은 시각은 허용) |
| 400 | `DUPLICATE_STATION` / `DUPLICATE_SCHEDULE` | 같은 정류장·회차가 두 번 |
| 400 | `SCHEDULE_MISMATCH` | 다른 노선·유형의 회차 ID |
| 400 | `UNSUPPORTED_TIMETABLE` | 남길 회차 중 같은 정류장을 두 번 지나거나(순환) 정류장 순서가 열 순서와 다른 회차가 있음. 조회 표가 정류장당 한 열이라 그대로 저장하면 시각이 사라지거나 순서가 바뀌므로 막는다 |
| 404 | `ROUTE_NOT_FOUND` / `STATION_NOT_FOUND` / `SCHEDULE_TYPE_NOT_FOUND` | |
| 409 | `STALE_TIMETABLE` | 편집하는 동안 다른 곳에서 회차가 늘거나 지워짐. 새로고침 후 다시 편집 |

## DELETE /api/admin-v2/shuttle-timetable/{schedule_type}

유형의 회차를 모두 지운다. `?route_id=` 를 주면 그 노선만 지운다. **유형과 일정 예외는 남는다.** 기본 유형에도 쓸 수 있다.

- **소스**: `routers/admin_v2_shuttle_timetable.py` → `services/shuttle_timetable_admin.py` `clear_schedule_type_timetable`
- 한 트랜잭션으로 회차·정류장 시각·운행 상태 확정 기록(`shuttle_run_overrides`)을 지우고, 지연 제보의 `hint_schedule_id` 는 비운다. 셔틀 캐시는 끝에 한 번 비운다.

**응답 200**: `{ "schedule_type": "Vacation", "route_id": 1, "deleted_schedule_count": 12 }`

| 상태 | `detail.code` | 경우 |
|---|---|---|
| 404 | `TIMETABLE_EMPTY` | 지울 회차가 없음 |

## GET /api/admin-v2/shuttle-schedule-types

일정 유형 화면 목록. 유형마다 시간표 규모를 붙여 준다. 유형 생성·수정은 [`/shuttle/admin/schedule-types`](02-shuttle.md#관리-api)를 쓴다.

**응답 200**: `[{ schedule_type, schedule_type_name, is_active, is_base_type, schedule_count, route_count, exception_count }]` (`schedule_types.id` 순)

## POST /api/admin-v2/shuttle-schedule-types/{schedule_type}/copy

유형의 시간표(회차·정류장 시각) 전체를 다른 유형으로 복사한다. 새 학기·방학 시간표를 기존 것에서 시작해 [표 편집]으로 일부만 고치는 용도다. **일정 예외는 복사하지 않는다.**

```json
{ "target_schedule_type": "Spring2027", "target_schedule_type_name": "2027 1학기", "target_is_active": false }
```

- 대상 유형이 없으면 만든다(이름 필수). 코드는 `schedules.schedule_type` 컬럼 길이에 맞춰 영문·숫자·`_`·`-` 20자 이내.
- 대상 유형이 이미 있으면 회차가 하나도 없어야 한다(섞이지 않게).

**응답 201**: `{ "source_schedule_type": "Weekday", "target_schedule_type": "Spring2027", "created_type": true, "copied_schedule_count": 42 }`

| 상태 | `detail.code` | 경우 |
|---|---|---|
| 400 | `SAME_TYPE` | 원본과 대상이 같음 |
| 400 | `TARGET_NAME_REQUIRED` | 새 유형인데 이름이 없음 |
| 404 | `TIMETABLE_EMPTY` | 원본에 회차가 없음 |
| 409 | `TARGET_NOT_EMPTY` | 대상 유형에 이미 회차가 있음 |
| 409 | `DUPLICATE_SCHEDULE_TYPE` | 같은 코드·이름의 유형이 동시에 만들어져 DB 유니크 제약에 걸림 |
| 409 | `DUPLICATE_TYPE_NAME` | 같은 이름의 유형이 이미 있음 |
| 422 | | 코드 형식 오류 |

## GET /api/admin-v2/shuttle-schedule-calendar?start={YYYY-MM-DD}&days={1~62}

날짜마다 앱에 나가는 일정 유형. 앱과 같은 `resolve_schedule_type` 을 돌리므로 예외·공휴일을 고친 뒤 결과를 바로 확인할 수 있다. `start` 기본값은 오늘(KST), `days` 기본값 28.

**응답 200**: `[{ date, is_holiday, schedule_type, schedule_type_name, is_base_type, has_timetable, problem }]`

- `has_timetable`: 적용 유형에 회차가 있는지.
- `problem`: 그날 앱 시간표가 비는 이유. 적용 유형에 회차가 없거나, 적용할 유형이 꺼져 있으면(이때 `schedule_type` 은 null) 채워진다. 정상이면 null.

## GET /api/admin-v2/shuttle-schedule-types/{schedule_type}/delete-preview

유형을 통째로 지우기 전에 함께 사라질 것을 센다. 확인창에 보여 주는 용도다.

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `schedule_type`, `schedule_type_name` | string | |
| `is_active` | boolean | |
| `is_base_type` | boolean | `true` 면 아래 DELETE가 400으로 거부된다 |
| `applied_today` | boolean | 오늘(KST) 앱에 이 유형이 적용 중인지 (`resolve_schedule_type` 결과) |
| `route_count`, `schedule_count` | int | |
| `run_override_count` | int | 지연 제보에서 확정한 결행·정상 기록 수 |
| `exception_count` | int | 이 유형의 일정 예외 수. 아래 셋의 합 |
| `past_exception_count` / `active_exception_count` / `upcoming_exception_count` | int | 오늘 기준 지난 / 적용 중 / 예정. 꺼진(`is_activate=false`) 예외는 앱에 영향이 없으므로 지난 쪽으로 센다 |

| 상태 | `detail.code` | 경우 |
|---|---|---|
| 404 | `SCHEDULE_TYPE_NOT_FOUND` | 유형 없음 |

## DELETE /api/admin-v2/shuttle-schedule-types/{schedule_type}

유형과 그 유형의 **회차·일정 예외를 한 트랜잭션으로** 지운다. 회차가 남아 있으면 막는 `DELETE /shuttle/admin/schedule-types/{schedule_type}` 와 달리 함께 지운다.

**응답 200**: `{ "schedule_type": "Vacation", "deleted_schedule_count": 30, "deleted_exception_count": 2 }`

| 상태 | `detail.code` | 경우 |
|---|---|---|
| 400 | `BASE_SCHEDULE_TYPE` | 요일·공휴일 기본 유형. `resolve_schedule_type` 이 이 코드를 고정으로 쓰므로 지우면 그 요일에 앱 시간표가 빈다. 시간표 비우기나 비활성화를 쓴다 |
| 404 | `SCHEDULE_TYPE_NOT_FOUND` | 유형 없음 |

---

# 공휴일

셔틀 일정 판단(`resolve_schedule_type`)이 쓰는 공휴일. 서버가 하루에 한 번 한국천문연구원 특일정보를 받아 `source = 'kasi'` 행을 맞추고, 관리자는 학교 재량 휴일을 더하거나(`manual`) 특정 공휴일을 끌 수 있다. 판단 규칙은 [02-shuttle.md](02-shuttle.md#핵심-원리-1--날짜로-운행-유형-결정) 참고. 공휴일을 바꾸면 공휴일 캐시와 날짜별 일정 캐시(`resolved_schedule_type:*`, `schedules-by-date:*`, `station_schedules:*`, 여정 캐시)를 지운다.

공통 항목 `AdminHolidayItem`

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `date` | date | |
| `name` | string | |
| `source` | `"kasi"` \| `"manual"` | API에서 받음 / 관리자가 추가 |
| `is_active` | boolean | `false` 면 평일로 처리 |
| `schedule_type` | string \| null | 그날 실제로 적용되는 일정 유형(예외 일정 반영). 유형이 꺼져 있으면 `null` |
| `schedule_type_name` | string \| null | |

## GET /api/admin-v2/holidays?year={연도}

그해 공휴일을 날짜순으로 준다. 꺼진 행도 포함한다.

## POST /api/admin-v2/holidays

`{ "date": "2027-03-02", "name": "개교기념일" }` → `201 AdminHolidayItem` (`source = "manual"`). 이미 있는 날짜면 `409 HOLIDAY_EXISTS`.

## PATCH /api/admin-v2/holidays/{holiday_id}

`{ "is_active"?: boolean, "name"?: string }` → `AdminHolidayItem`. `kasi` 행의 이름은 동기화가 덮어쓰므로 `409 HOLIDAY_NAME_SYNCED`.

## DELETE /api/admin-v2/holidays/{holiday_id}

`manual` 행만 지운다 → `204`. `kasi` 행은 동기화 때 다시 생기므로 `409 HOLIDAY_SYNCED`(대신 끈다).

## POST /api/admin-v2/holidays/sync?year={연도}

그해를 지금 바로 받아 온다 → `{ "year", "added", "updated", "removed" }`. API 호출이 실패하면 아무것도 바꾸지 않고 `502 HOLIDAY_SYNC_FAILED`. 응답이 비어 있으면(발표 전) 기존 행을 지우지 않는다.

---

# 앱 설정

## GET /api/admin-v2/app-settings

- **소스**: [routers/admin_v2.py:368](../../routers/admin_v2.py)

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `taxi_enabled` | boolean | 택시팟 서비스 운영 여부 |
| `taxi_updated_at` | datetime \| null | 마지막 변경 시각. 한 번도 바꾼 적 없으면 `null` |
| `weather_enabled` | boolean | [캠퍼스 날씨](08-weather.md) 제공 여부. 기본 `false` |

## PUT /api/admin-v2/app-settings

- **소스**: [routers/admin_v2.py:377](../../routers/admin_v2.py) → `services/app_settings.py` `set_taxi_enabled`

**요청 본문**: `{ "taxi_enabled": false }` 또는 `{ "weather_enabled": true }`. 보낸 값만 바뀐다.

`weather_enabled`는 관리자 화면 **날씨 > 운영 설정**에서 바꾼다. 끄면 `/weather/*`가 `enabled = false`로 응답한다.

**응답 200**: 변경 후의 설정

**동작**: `app_settings` 테이블의 `taxi_enabled` 행을 쓰고(없으면 생성), 변경한 관리자 ID를 기록한다. 이 프로세스의 캐시는 즉시 비운다.

**앱에 미치는 영향**

```mermaid
flowchart TD
    A[관리자: taxi_enabled = false] --> B[app_settings 저장]
    B --> C["GET /api/app-config 가 false 응답<br/>(다른 워커는 최대 10초 지연)"]
    B --> D["POST /api/taxi/parties, /join →<br/>503 TAXI_DISABLED"]
    C --> E{앱: 진행 중 팟이나<br/>쓰기 가능한 채팅이 있나?}
    E -- 없음 --> F[홈에서 택시 메뉴 숨김]
    E -- 있음 --> G[메뉴 유지 — 약속을 마칠 수 있게]
    D --> H[이미 만든 팟의 조회·채팅·나가기·취소는 계속 가능]
```

---

# 택시 거점

앱의 출발지·도착지 선택 목록.

**AdminTaxiLocationResponse**: `id`, `name`, `category`, `sort_order`, `is_active`

## GET /api/admin-v2/taxi-locations

- **소스**: [routers/admin_v2.py:394](../../routers/admin_v2.py) → `services/admin_taxi.py`

**응답 200**: 비활성 포함 전체. `sort_order` → `name` 오름차순

## POST /api/admin-v2/taxi-locations

- **소스**: [routers/admin_v2.py:403](../../routers/admin_v2.py)

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 | 검증 |
|---|---|---|---|---|
| `name` | string | 예 | — | 1~80자, 앞뒤 공백 제거 |
| `category` | string | 아니오 | `other` | `campus` / `station` / `terminal` / `other` |
| `sort_order` | int | 아니오 | 0 | 0~10000 |
| `is_active` | boolean | 아니오 | `true` | |

**응답 201**

**에러**: 409 `LOCATION_NAME_EXISTS` — 같은 이름의 택시 거점이 이미 있습니다. (대소문자 무시)

## PUT /api/admin-v2/taxi-locations/{location_id}

- **소스**: [routers/admin_v2.py:420](../../routers/admin_v2.py)

**요청 본문**: 생성과 동일 (전체 교체)

**응답 200**

**에러**: 404 `LOCATION_NOT_FOUND` / 409 `LOCATION_NAME_EXISTS`

## DELETE /api/admin-v2/taxi-locations/{location_id}

- **소스**: [routers/admin_v2.py:434](../../routers/admin_v2.py)

**응답 204**

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `LOCATION_NOT_FOUND` | 택시 거점을 찾을 수 없습니다. |
| 409 | `LOCATION_IN_USE` | 사용 기록이 있는 거점은 삭제할 수 없습니다. 비활성화해주세요. |

**앱에 미치는 영향**: 비활성화하면 앱의 거점 목록에서 빠지고, 그 거점으로 새 팟을 만들 수 없다(`LOCATION_INACTIVE`). 이미 만들어진 팟은 그대로 표시된다.

---

# 택시팟 모니터링

## GET /api/admin-v2/taxi-parties

- **소스**: [routers/admin_v2.py:448](../../routers/admin_v2.py) → `list_admin_taxi_parties`

**쿼리 파라미터**

| 이름 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `status_filter` | string | — | `recruiting` / `full` / `closed` / `ended` / `cancelled` |
| `departure_location_id` | int | — | |
| `destination_location_id` | int | — | |
| `cursor` | string | — | 이전 응답의 `next_cursor` |
| `limit` | int | 50 | 1~100 |

파라미터 이름이 `status` 가 아니라 **`status_filter`** 다(신고 목록은 `status`).

**응답 200**

| 필드 | 타입 |
|---|---|
| `items` | array (아래) |
| `next_cursor` | string \| null |

`items[]` — 출발 시각 **내림차순**

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | UUID | |
| `departure_location_name` | string | |
| `destination_location_name` | string | |
| `departure_summary` | string | |
| `destination_summary` | string \| null | |
| `departure_at` | datetime | |
| `current_members` | int | |
| `max_members` | int | |
| `status` | string | 앱의 `recruitment_status` 와 같은 계산 (출발 후는 `ended`) |
| `cancellation_reason` | string \| null | |
| `created_at` | datetime | |

참여자 정보·채팅은 포함하지 않는다.

**에러**: 422 `limit은 1 이상 100 이하여야 합니다.` / 400 `INVALID_CURSOR`

## POST /api/admin-v2/taxi-parties/{party_id}/cancel

관리자 강제 취소.

- **소스**: [routers/admin_v2.py:478](../../routers/admin_v2.py) → `services/taxi.py` `cancel_party(admin_id=…)`

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `reason` | string | **예** | 1~200자, 공백만은 불가 |

**응답 200**: `{ "success": true }`

**에러**: 404 `PARTY_NOT_FOUND`

**방장 취소와의 차이**

| | 방장 (`/api/taxi/parties/{id}/cancel`) | 관리자 |
|---|---|---|
| 사유 | 선택 | 필수 |
| 출발 후 | 불가 (`PARTY_ALREADY_DEPARTED`) | **가능** |
| 시스템 메시지 | `방장이 택시팟을 취소했습니다. 사유: …` | `관리자가 택시팟을 취소했습니다. 사유: …` |
| 푸시 | 방장 제외 | 참여자 전원 |
| 기록 | — | `cancelled_by_admin_id` |

**앱에 미치는 영향**: 참여자 전원에게 `message.created`·`party.updated` 가 실시간으로 가고, 접속자 전체에 `parties.changed` 가 간다. 푸시 알림도 발송된다. 채팅은 즉시 읽기 전용이 된다.

---

# 택시 신고 처리

```mermaid
stateDiagram-v2
    [*] --> pending: 앱에서 신고 접수
    pending --> resolved: 제재 부과<br/>POST …/sanction
    pending --> resolved: 상태만 변경<br/>PATCH (status=resolved)
    pending --> dismissed: 기각<br/>PATCH (status=dismissed)
    resolved --> pending: PATCH (status=pending)
    dismissed --> pending: PATCH (status=pending)
    resolved --> [*]: 처리 1년 뒤 증거 삭제
    dismissed --> [*]: 처리 1년 뒤 증거 삭제
```

```mermaid
sequenceDiagram
    autonumber
    participant AD as 관리자 SPA
    participant API as FastAPI
    participant DB as Postgres

    AD->>API: GET /taxi-reports?status=pending
    API-->>AD: 신고 목록 (대상별 누적 신고 수 포함)
    AD->>API: GET /taxi-reports/{id}
    API->>DB: 신고 + 증거 채팅 + 같은 대상의 다른 신고 20건<br/>+ 대상의 제재 이력 20건 + 권장 단계 계산
    API-->>AD: 상세 (suggested_level 포함)

    alt 제재
        AD->>API: POST /taxi-reports/{id}/sanction<br/>{ level, reason, resolve_pending_reports: true }
        API->>DB: taxi_sanctions 생성<br/>이 신고 + 같은 대상의 pending 신고 전부 resolved 로 연결
        API-->>AD: 갱신된 신고 상세
    else 기각
        AD->>API: PATCH /taxi-reports/{id} { status: "dismissed", admin_note }
        API-->>AD: 갱신된 신고 상세
    end

    opt 잘못된 제재
        AD->>API: POST /taxi-sanctions/{id}/revoke { reason }
        API-->>AD: 철회된 제재
    end
```

관리자는 대상 사용자의 ID를 모르므로, 제재는 항상 **신고를 통해** 대상을 지정한다. 신고 없이 임의의 사용자를 제재하는 API는 없다.

## GET /api/admin-v2/taxi-reports

- **소스**: [routers/admin_v2.py:501](../../routers/admin_v2.py) → `services/admin_taxi_report.py`

**쿼리 파라미터**

| 이름 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `status` | string | — | `pending` / `resolved` / `dismissed` |
| `target` | string | — | 대상의 `target_key` (16진수 6자리) |
| `cursor` | string | — | 이전 응답의 `next_cursor` (신고 ID) |
| `limit` | int | 50 | 1~100 |

**응답 200**: `{ items: AdminTaxiReportSummary[], next_cursor }` — ID 내림차순(최신순)

**AdminTaxiReportSummary**

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `reason` | string | `no_show` / `abuse` / `payment` / `other` |
| `status` | string | |
| `created_at` | datetime | |
| `reviewed_at` | datetime \| null | |
| `party_id` | UUID \| null | 팟이 1년 뒤 삭제되면 `null` |
| `departure_location_name` | string \| null | 팟이 삭제됐으면 증거에 저장해 둔 값 |
| `destination_location_name` | string \| null | |
| `departure_at` | datetime \| null | |
| `target_key` | string | 대상의 익명 ID |
| `target_label` | string | 신고 당시 라벨 (`방장` / `참여자 N`) |
| `target_stats` | object | `{total_reports, distinct_reporters}` — 이 대상이 받은 전체 신고 수와 서로 다른 신고자 수 |

**에러**: 400 `INVALID_CURSOR` / 422 (형식 위반)

## GET /api/admin-v2/taxi-reports/{report_id}

- **소스**: [routers/admin_v2.py:524](../../routers/admin_v2.py) → `get_admin_taxi_report`

**응답 200**: `AdminTaxiReportSummary` 의 모든 필드 + 아래

| 필드 | 타입 | 설명 |
|---|---|---|
| `detail` | string \| null | 신고자가 적은 내용 |
| `admin_note` | string \| null | 관리자 메모 |
| `reporter_key` | string | 신고자의 익명 ID |
| `reported_message_id` | int \| null | 신고자가 지목한 메시지 |
| `departure_summary` | string \| null | |
| `messages` | array | 증거 채팅 (신고 시점의 최근 200건) |
| `evidence_purged` | boolean | 증거가 보관 기한이 지나 삭제됐는가 |
| `other_reports` | AdminTaxiReportSummary[] | 같은 대상에 대한 다른 신고, 최근 20건 |
| `sanction_id` | int \| null | 이 신고로 부과한 제재 |
| `target_sanctions` | AdminTaxiSanction[] | 대상의 제재 이력, 최근 20건 |
| `suggested_level` | string | 권장 제재 단계 |

`messages[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `type` | string | `chat` / `system` |
| `label` | string \| null | 보낸 사람 라벨 |
| `content` | string | |
| `created_at` | datetime | |
| `is_target` | boolean | 신고 대상이 보낸 메시지인가 |

**권장 단계(`suggested_level`)**: 대상이 최근 1년 안에 받은 **철회되지 않은 제재 수**로 정한다.

| 최근 1년 제재 수 | 권장 |
|---|---|
| 0 | `warning` |
| 1 | `suspend_3d` |
| 2 | `suspend_7d` |
| 3 이상 | `permanent` |

권장일 뿐이며 관리자가 다른 단계를 골라도 된다.

**에러**: 404 `REPORT_NOT_FOUND` — 신고를 찾을 수 없습니다.

## PATCH /api/admin-v2/taxi-reports/{report_id}

제재 없이 신고 상태·메모만 바꾼다(기각, 보류로 되돌리기 등).

- **소스**: [routers/admin_v2.py:537](../../routers/admin_v2.py) → `update_admin_taxi_report`

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `status` | string | 예 | `pending` / `resolved` / `dismissed` |
| `admin_note` | string \| null | 아니오 | 최대 1000자. **생략하면 기존 메모가 지워진다** |

**응답 200**: 갱신된 신고 상세

**동작**: `pending` 으로 되돌리면 검토 시각·검토자를 비운다. 그 외 상태면 지금 시각과 현재 관리자를 기록한다. 증거 보관 기한(처리 후 1년)은 이 시각부터 센다.

**에러**: 404 `REPORT_NOT_FOUND`

## POST /api/admin-v2/taxi-reports/{report_id}/sanction

신고 대상에게 제재를 부과한다.

- **소스**: [routers/admin_v2.py:550](../../routers/admin_v2.py) → `services/taxi_sanction.py` `issue_sanction`

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 | 검증 |
|---|---|---|---|---|
| `level` | string | 예 | — | `warning` / `suspend_3d` / `suspend_7d` / `permanent` |
| `reason` | string | 예 | — | 1~300자. **사용자에게 그대로 보이는 문구** |
| `admin_note` | string \| null | 아니오 | `null` | 최대 1000자. 내부 메모 |
| `resolve_pending_reports` | boolean | 아니오 | `true` | 같은 대상의 다른 pending 신고도 함께 처리 완료로 |

**응답 200**: 갱신된 신고 상세 (`sanction_id`, `target_sanctions` 반영)

**동작**

| level | `starts_at` | `ends_at` | 효과 |
|---|---|---|---|
| `warning` | 지금 | `null` | 안내만. 이용 제한 없음 |
| `suspend_3d` | 지금 | 지금 + 3일 | 새 팟 생성·참여 차단 |
| `suspend_7d` | 지금 | 지금 + 7일 | 위와 같음 |
| `permanent` | 지금 | `null` | 영구 차단 |

- 근거 신고(그리고 `resolve_pending_reports` 가 true면 같은 대상의 pending 신고 전부)를 `resolved` 로 바꾸고 이 제재에 연결한다.
- 이미 `resolved` 인 신고에도 다시 호출할 수 있다. 호출할 때마다 제재가 새로 생긴다.

**에러**: 404 `REPORT_NOT_FOUND` / 400 `INVALID_SANCTION_LEVEL`

**앱에 미치는 영향**: 대상이 다음에 택시 화면에 들어오면 `restriction.notice` 로 제재 안내가 뜨고, 정지면 `restriction.suspension` 이 채워진다. 정지 중 생성·참여 시도는 `403 TAXI_SUSPENDED`. **실시간 알림이나 푸시는 보내지 않는다** — 대상이 앱을 열어야 알게 된다. 이미 참여 중인 팟에서 내보내지도 않는다.

---

# 택시 제재 관리

**AdminTaxiSanction**

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `level` | string | |
| `reason` | string | 사용자에게 보이는 사유 |
| `admin_note` | string \| null | 내부 메모. 탈퇴 후 재가입으로 이어받은 제재는 `탈퇴 전 제재 이어받음` |
| `starts_at` | datetime | |
| `ends_at` | datetime \| null | |
| `created_at` | datetime | |
| `acknowledged_at` | datetime \| null | 사용자가 안내를 확인한 시각 |
| `revoked_at` | datetime \| null | |
| `revoke_reason` | string \| null | |
| `is_active` | boolean | 지금 이용을 막고 있는 정지인가 (경고는 항상 `false`) |
| `target_key` | string | 대상의 익명 ID |
| `report_count` | int | 이 제재에 연결된 신고 수 |

## GET /api/admin-v2/taxi-sanctions

- **소스**: [routers/admin_v2.py:573](../../routers/admin_v2.py) → `list_admin_taxi_sanctions`

**쿼리 파라미터**

| 이름 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `active` | boolean | `false` | `true` 면 지금 적용 중인 정지만 |
| `target` | string | — | `target_key` (16진수 6자리) |
| `cursor` | string | — | 제재 ID |
| `limit` | int | 50 | 1~100 |

**응답 200**: `{ items: AdminTaxiSanction[], next_cursor }` — ID 내림차순

**에러**: 400 `INVALID_CURSOR`

## POST /api/admin-v2/taxi-sanctions/{sanction_id}/revoke

제재를 철회한다.

- **소스**: [routers/admin_v2.py:596](../../routers/admin_v2.py) → `revoke_sanction`

**요청 본문**: `{ "reason": "오인 신고로 확인됨" }` (1~300자, 필수)

**응답 200**: 철회된 `AdminTaxiSanction`

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `SANCTION_NOT_FOUND` | 제재 내역을 찾을 수 없습니다. |
| 409 | `SANCTION_ALREADY_REVOKED` | 이미 철회된 제재입니다. |

**동작**: 행을 지우지 않고 `revoked_at`·`revoked_by_admin_id`·`revoke_reason` 을 기록한다. 연결된 신고의 상태는 바꾸지 않는다.

**앱에 미치는 영향**: 즉시 정지가 풀려 생성·참여가 가능해진다. 철회된 제재는 `restriction.notice`·`suspension` 에서 빠지고, 다음 제재의 권장 단계 계산에서도 제외된다.
