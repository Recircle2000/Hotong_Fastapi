# 05. 공지사항 · 긴급 공지

[← 목차](README.md)

공지는 두 종류다.

| 종류 | 테이블 | 성격 | 앱 노출 위치 |
|---|---|---|---|
| **일반 공지** | `notices` | 유형(앱/업데이트/셔틀/시내버스)별 게시글. 고정(pin) 가능 | 홈 상단 1건, 공지 목록 화면 |
| **긴급 공지** | `emergency_notices` | 카테고리별로 기간(`created_at` ~ `end_at`) 동안만 노출 | 셔틀·시내버스·지하철 화면 상단 배너 |

조회 API는 인증이 없다. 쓰기는 관리자 권한이 필요하며, 이 문서의 `/notices` 쓰기 API(JWT 방식)와 [admin-v2의 공지 API](07-admin-v2.md)(세션 쿠키 방식) 두 경로가 같은 테이블을 다룬다.

## 엔드포인트 목록

| 메서드 | 경로 | 인증 | 호출 주체 |
|---|---|---|---|
| GET | [`/notices/`](#get-notices) | 없음 | 플러터 앱 |
| GET | [`/notices/latest`](#get-noticeslatest) | 없음 | 플러터 앱 |
| GET | [`/notices/{notice_id}`](#get-noticesnotice_id) | 없음 | 앱 미사용 |
| POST | [`/notices/`](#post-notices) | 관리자 JWT | 앱 미사용 |
| PUT | [`/notices/{notice_id}`](#put-noticesnotice_id) | 관리자 JWT | 앱 미사용 |
| DELETE | [`/notices/{notice_id}`](#delete-noticesnotice_id) | 관리자 JWT | 앱 미사용 |
| GET | [`/emergency-notices/latest`](#get-emergency-noticeslatest) | 없음 | 플러터 앱 |

## 앱 동작 흐름

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant NGX as Nginx
    participant API as FastAPI
    participant DB as Postgres

    Note over App: 홈 진입 (NoticeViewModel.onInit)
    App->>NGX: GET /notices/latest
    NGX->>API: 프록시 (연결 3초, 읽기 5초)
    alt 정상
        API->>DB: is_pinned=true 중 최신 1건 → 없으면 전체 중 최신 1건
        API-->>App: 200 공지 1건
    else FastAPI가 502/503/504
        NGX-->>App: 200 /usr/share/nginx/html/notices_latest.json<br/>(Cache-Control: no-store)
    end

    Note over App: 홈 공지 영역 탭 → 공지 목록 화면
    App->>API: GET /notices/
    API->>DB: 고정 우선, 최신순 정렬
    API-->>App: 200 공지 배열
    App->>App: 유형 필터(전체/앱/업데이트/셔틀버스/시내버스)는<br/>받은 목록을 기기에서 걸러냄

    Note over App: 셔틀 / 시내버스 / 지하철 화면 진입 (EmergencyNoticeBanner)
    App->>API: GET /emergency-notices/latest?category=shuttle
    API->>DB: category 일치 AND created_at ≤ now(KST) ≤ end_at<br/>중 created_at 최신 1건
    alt 노출 중인 긴급 공지 있음
        API-->>App: 200 공지 객체 → 배너 표시
    else 없음
        API-->>App: 200 null → 배너 숨김
    end
```

- **Nginx 폴백**: `location = /notices/latest` 만 별도 설정이 있다. 백엔드가 죽어 502/503/504가 나면 Nginx가 정적 파일 `notices_latest.json` 을 대신 응답한다([nginx/nginx.conf:100](../../nginx/nginx.conf)). 쿼리스트링이 붙어도 같은 location에 걸리지만, `proxy_pass` 에 경로가 고정돼 있어 Nginx를 거치면 `notice_type` 쿼리는 FastAPI로 전달되지 않는다. 앱은 쿼리 없이 호출하므로 영향이 없다.
- **긴급 공지 캐시(앱)**: 카테고리별로 한 번 받은 결과를 메모리에 두고 재사용한다. 배너 위젯이 화면에 붙을 때는 `force: true` 로 다시 조회한다. 오류가 나면 "공지 없음"으로 처리한다.

---

## 일반 공지 스키마

### `notice_type` 값

| 값 | 의미 | 앱 표시 |
|---|---|---|
| `App` | 앱 일반 공지 (기본값) | 앱 |
| `update` | 업데이트 안내 | 업데이트 |
| `shuttle` | 셔틀버스 | 셔틀버스 |
| `citybus` | 시내버스 | 시내버스 |

`App` 만 첫 글자가 대문자다.

### NoticeResponse

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | 공지 ID |
| `title` | string | 제목 (최대 255자) |
| `content` | string | 본문. 앱은 마크다운으로 렌더링. 관리자가 넣은 이미지는 `![설명](https://…/storage/v1/object/public/notice-images/…)` 형태의 공개 URL로 들어 있다([업로드 API](07-admin-v2.md#post-apiadmin-v2notice-images)) |
| `notice_type` | string | 위 표의 값 |
| `is_pinned` | boolean | 고정 여부 |
| `created_at` | datetime | 작성 시각 |

```json
{
  "id": 42,
  "title": "추석 연휴 셔틀 운행 안내",
  "content": "10/3 ~ 10/9 기간에는 ...",
  "notice_type": "shuttle",
  "is_pinned": true,
  "created_at": "2026-09-28T10:15:00+09:00"
}
```

---

## GET /notices/

공지 전체 목록.

- **인증**: 없음
- **소스**: [routers/notice.py:40](../../routers/notice.py)
- **앱 호출 위치**: `NoticeRepository.fetchAllNotices()` — `lib/features/notice/repository/notice_repository.dart:16`

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `notice_type` | enum | 아니오 | `App` / `update` / `shuttle` / `citybus`. 생략 시 전체 |

**응답 200**: `NoticeResponse[]`. 정렬은 `is_pinned` 내림차순 → `created_at` 내림차순.

**에러**: 422 (`notice_type` 이 enum 값이 아님)

**비고**: 경로 끝의 `/` 가 있어야 한다. `/notices` 로 호출하면 FastAPI가 307로 `/notices/` 에 리다이렉트한다. 앱은 `/notices/` 로 호출한다.

---

## GET /notices/latest

홈 화면에 띄울 공지 1건.

- **인증**: 없음
- **소스**: [routers/notice.py:54](../../routers/notice.py)
- **앱 호출 위치**: `NoticeRepository.fetchLatestNotice()` — `lib/features/notice/repository/notice_repository.dart:35`

**쿼리 파라미터**: `notice_type` (선택, 위와 동일)

**응답 200**: `NoticeResponse` 1건

**선택 규칙**

1. `is_pinned = true` 인 공지가 있으면 그중 `created_at` 이 가장 최신인 1건
2. 없으면 전체 중 `created_at` 이 가장 최신인 1건

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 404 | `공지사항이 없습니다` | 조건에 맞는 공지가 한 건도 없음 |

---

## GET /notices/{notice_id}

공지 1건 조회.

- **인증**: 없음
- **소스**: [routers/notice.py:76](../../routers/notice.py)
- **앱 호출 위치**: 앱 미사용 (앱은 목록 응답에 포함된 본문을 그대로 쓴다)

**경로 파라미터**: `notice_id` (int)

**응답 200**: `NoticeResponse`

**에러**

| 상태 | detail | 발생 조건 |
|---|---|---|
| 404 | `공지사항을 찾을 수 없습니다` | 해당 ID 없음 |
| 422 | (검증 오류) | `notice_id` 가 정수가 아님 |

---

## POST /notices/

공지 생성.

- **인증**: 관리자 JWT (`get_current_admin`) — 에러 형식은 [01-auth.md](01-auth.md#get_current_admin-이-내는-에러-jwt-방식-공통) 참고
- **소스**: [routers/notice.py:88](../../routers/notice.py)
- **호출처**: 앱·admin-v2 SPA 모두 사용하지 않음. admin-v2는 [`POST /api/admin-v2/notices`](07-admin-v2.md) 를 쓴다.

**요청 본문**

| 필드 | 타입 | 필수 | 기본값 |
|---|---|---|---|
| `title` | string | 예 | — |
| `content` | string | 예 | — |
| `notice_type` | enum | 아니오 | `App` |
| `is_pinned` | boolean | 아니오 | `false` |

**응답 201**: 생성된 `NoticeResponse`

---

## PUT /notices/{notice_id}

공지 부분 수정. 보낸 필드만 바뀐다(`exclude_unset`).

- **인증**: 관리자 JWT
- **소스**: [routers/notice.py:105](../../routers/notice.py)

**요청 본문**: `title`, `content`, `notice_type`, `is_pinned` 모두 선택

**응답 200**: 수정된 `NoticeResponse`

**에러**: 404 `공지사항을 찾을 수 없습니다`

---

## DELETE /notices/{notice_id}

공지 삭제.

- **인증**: 관리자 JWT
- **소스**: [routers/notice.py:124](../../routers/notice.py)

**응답 204**: 본문 없음

**에러**: 404 `공지사항을 찾을 수 없습니다`

---

## GET /emergency-notices/latest

지정한 카테고리에서 **지금 노출 기간 안에 있는** 긴급 공지 중 가장 최근 1건.

- **인증**: 없음
- **소스**: [routers/emergency_notice.py:34](../../routers/emergency_notice.py)
- **앱 호출 위치**: `EmergencyNoticeRepository.fetchLatestNotice()` — `lib/features/notice/repository/emergency_notice_repository.dart:13`

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 값 |
|---|---|---|---|
| `category` | enum | **예** | `shuttle` / `asan_citybus` / `cheonan_citybus` / `subway` |

**응답 200**: 공지 객체 또는 `null`

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `category` | string | 위 enum 값 |
| `title` | string | 최대 255자 |
| `content` | string | 본문. 일반 공지처럼 이미지 URL(마크다운)이 들어 있을 수 있다 |
| `created_at` | datetime | 노출 시작 시각 (KST, 타임존 표기 없음) |
| `end_at` | datetime | 노출 종료 시각 (KST, 타임존 표기 없음) |

```json
{
  "id": 7,
  "category": "shuttle",
  "title": "폭설로 셔틀 지연",
  "content": "현재 전 노선 20분 이상 지연되고 있습니다.",
  "created_at": "2026-01-12T07:30:00",
  "end_at": "2026-01-12T12:00:00"
}
```

노출 중인 공지가 없으면 본문이 `null` 이다(상태 코드는 200).

**에러**: 422 (`category` 누락 또는 enum 값이 아님) — 앱은 이를 `FormatException` 으로 구분한다.

**동작**

- 조건: `category = :category AND created_at <= now AND end_at >= now`, 정렬 `created_at DESC`, 1건.
- `now` 는 **KST 기준의 타임존 없는(naive) 시각**이다. `created_at`·`end_at` 도 같은 방식으로 저장되므로, 응답의 시각 문자열에는 오프셋이 없고 KST로 해석해야 한다.
- `created_at` 을 미래로 지정하면 그 시각부터 노출되는 예약 공지가 된다.

**카테고리별 앱 배너 위치**

| category | 화면 |
|---|---|
| `shuttle` | 셔틀 노선 선택 화면 |
| `asan_citybus`, `cheonan_citybus` | 시내버스 화면 |
| `subway` | 지하철 화면 |
