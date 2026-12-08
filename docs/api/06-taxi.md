# 06. 택시팟

[← 목차](README.md)

같은 방향으로 가는 학생끼리 택시를 함께 탈 사람을 모으는 기능. 학교 이메일로 인증한 사용자만 쓸 수 있고, 서로에게는 **익명 라벨**(`방장`, `참여자 N`)만 보인다.

- REST: `/api/taxi/*` — [routers/taxi.py](../../routers/taxi.py)
- 실시간: `/ws/taxi` — 같은 파일의 `websocket_router`
- 비즈니스 로직: [services/taxi.py](../../services/taxi.py), `services/taxi_block.py`, `services/taxi_report.py`, `services/taxi_sanction.py`, `services/taxi_terms.py`, `services/taxi_push.py`
- 실시간 전달: [utils/taxi_realtime.py](../../utils/taxi_realtime.py)
- 앱: `lib/features/taxi/repository/taxi_repository.dart`, `lib/features/taxi/services/*.dart`

## 공통 규칙

| 항목 | 내용 |
|---|---|
| 인증 | 모든 엔드포인트가 Supabase Bearer 필요. 검증 규칙과 401/503 응답은 [01-auth.md](01-auth.md#access-token-검증-규칙) |
| 캐시 | 모든 응답에 `Cache-Control: no-store` |
| 시각 | 모든 `datetime` 은 UTC(ISO 8601, `+00:00`/`Z`). 날짜 필터(`date`)만 KST 기준 하루로 해석 |
| ID | 팟 ID는 UUID, 메시지·신고·제재·차단 ID는 정수 |
| 비즈니스 에러 | `detail` 이 객체: `{"code": "PARTY_FULL", "message": "택시팟 정원이 마감되었습니다."}` |
| 입력 검증 에러 | 422, FastAPI 기본 형식 (`detail` 이 배열) |

```json
{ "detail": { "code": "PARTY_NOT_FOUND", "message": "택시팟을 찾을 수 없습니다." } }
```

`message` 는 앱이 사용자에게 그대로 보여주는 문구다.

## 엔드포인트 목록

| 메서드 | 경로 | 용도 |
|---|---|---|
| GET | [`/api/taxi/home`](#get-apitaxihome) | 택시 화면 진입용 묶음 조회 |
| GET | [`/api/taxi/locations`](#get-apitaxilocations) | 거점 목록 |
| GET | [`/api/taxi/parties`](#get-apitaxiparties) | 팟 검색 목록 |
| GET | [`/api/taxi/my-parties`](#get-apitaximy-parties) | 내 팟 목록 |
| POST | [`/api/taxi/parties`](#post-apitaxiparties) | 팟 만들기 |
| GET | [`/api/taxi/parties/{party_id}`](#get-apitaxipartiesparty_id) | 팟 상세 |
| PATCH | [`/api/taxi/parties/{party_id}`](#patch-apitaxipartiesparty_id) | 팟 수정 (방장) |
| POST | [`/api/taxi/parties/{party_id}/join`](#post-apitaxipartiesparty_idjoin) | 참여 |
| DELETE | [`/api/taxi/parties/{party_id}/members/me`](#delete-apitaxipartiesparty_idmembersme) | 나가기 |
| POST | [`/api/taxi/parties/{party_id}/cancel`](#post-apitaxipartiesparty_idcancel) | 팟 취소 (방장) |
| PUT | [`/api/taxi/parties/{party_id}/recruitment`](#put-apitaxipartiesparty_idrecruitment) | 모집 마감·재개 (방장) |
| GET | [`/api/taxi/parties/{party_id}/messages`](#get-apitaxipartiesparty_idmessages) | 채팅 내역 |
| PUT | [`/api/taxi/parties/{party_id}/messages/read`](#put-apitaxipartiesparty_idmessagesread) | 읽음 처리 |
| POST | [`/api/taxi/parties/{party_id}/reports`](#post-apitaxipartiesparty_idreports) | 참여자 신고 |
| POST | [`/api/taxi/parties/{party_id}/blocks`](#post-apitaxipartiesparty_idblocks) | 참여자 차단 |
| GET | [`/api/taxi/me/blocks`](#get-apitaximeblocks) | 내 차단 목록 |
| DELETE | [`/api/taxi/me/blocks/{block_id}`](#delete-apitaximeblocksblock_id) | 차단 해제 |
| GET | [`/api/taxi/me/restriction`](#get-apitaximerestriction) | 내 제재·약관 상태 |
| POST | [`/api/taxi/me/sanctions/{sanction_id}/ack`](#post-apitaximesanctionssanction_idack) | 제재 안내 확인 |
| PUT | [`/api/taxi/me/terms`](#put-apitaximeterms) | 이용약관 동의 |
| PUT | [`/api/taxi/me/push-token`](#put-apitaximepush-token) | 푸시 토큰 등록 |
| DELETE | [`/api/taxi/me/push-token`](#delete-apitaximepush-token) | 푸시 토큰 삭제 |
| WS | [`/ws/taxi`](#ws-wstaxi) | 채팅 전송, 실시간 이벤트 수신 |

---

# 동작 원리

## 데이터 모델

```mermaid
erDiagram
    taxi_locations ||--o{ taxi_parties : "departure / destination"
    taxi_parties ||--o{ taxi_party_members : "party_id (cascade)"
    taxi_parties ||--o{ taxi_messages : "party_id (cascade)"
    taxi_parties ||--o{ taxi_reports : "party_id (set null)"
    taxi_parties ||--o{ taxi_blocks : "party_id (set null)"
    taxi_sanctions ||--o{ taxi_reports : "sanction_id"

    taxi_locations {
        int id PK
        string name UK
        string category "campus|station|terminal|other"
        int sort_order
        bool is_active
    }
    taxi_parties {
        uuid id PK
        uuid client_request_id "owner_id와 함께 유일"
        string meeting_code UK "4자리"
        uuid owner_id "auth.users.id"
        int departure_location_id FK
        int destination_location_id FK
        string departure_summary
        string destination_summary
        string member_note
        timestamptz departure_at
        int max_members "2~4"
        bool recruitment_open
        string status "active|cancelled"
        string cancellation_reason
        timestamptz cancelled_at
    }
    taxi_party_members {
        int id PK
        uuid party_id FK
        uuid user_id
        int anonymous_number "방장은 null"
        timestamptz joined_at
        timestamptz left_at "null이면 참여 중"
        int last_read_message_id
    }
    taxi_messages {
        int id PK
        uuid party_id FK
        uuid sender_id "system이면 null"
        string message_type "chat|system"
        text content
        uuid client_message_id "sender_id와 함께 유일"
        timestamptz created_at
    }
    taxi_reports {
        int id PK
        uuid reporter_id
        uuid target_id
        string target_label
        string reason
        json evidence "신고 시점 채팅 사본"
        string status "pending|resolved|dismissed"
        int sanction_id FK
    }
    taxi_sanctions {
        int id PK
        uuid user_id
        string level "warning|suspend_3d|suspend_7d|permanent"
        string reason
        timestamptz starts_at
        timestamptz ends_at
        timestamptz acknowledged_at
        timestamptz revoked_at
    }
    taxi_blocks {
        int id PK
        uuid blocker_id
        uuid blocked_id
        string target_label
    }
    taxi_push_tokens {
        string token PK
        uuid user_id
        string platform "android|ios"
        timestamptz updated_at
    }
    taxi_terms_agreements {
        uuid user_id PK
        int version
    }
    taxi_sanction_holds {
        string email_hash PK "HMAC"
        string level
        timestamptz ends_at
    }
```

`user_id` 류 컬럼은 Supabase `auth.users.id` 를 가리킨다(스키마가 달라 다이어그램에는 관계선이 없다).

## 익명 라벨

API 응답과 채팅에는 이메일·사용자 UUID가 절대 나가지 않는다. 대신 팟마다 정해지는 라벨을 쓴다.

| 대상 | 라벨 | 결정 방식 |
|---|---|---|
| 방장 | `방장` | `party.owner_id` 와 일치 |
| 그 외 | `참여자 1`, `참여자 2`, … | 참여 순서대로 `anonymous_number` 부여. 나갔다 다시 들어와도 같은 번호 유지 |

신고·차단 요청은 이 라벨(`target_label`)로 대상을 지정한다. 서버가 라벨을 실제 사용자로 되돌려 찾는다.

## 팟 상태

DB에는 `status`(`active`/`cancelled`)와 `recruitment_open` 두 값만 저장한다. 응답의 상태 세 가지는 **조회 시점의 현재 시각으로 계산**한다.

```mermaid
stateDiagram-v2
    [*] --> recruiting: 생성
    recruiting --> full: 정원 참
    full --> recruiting: 누가 나감
    recruiting --> closed: 방장이 모집 마감
    closed --> recruiting: 방장이 모집 재개<br/>(정원이 차 있으면 불가)
    recruiting --> in_progress: 출발 시각 도달
    full --> in_progress: 출발 시각 도달
    closed --> in_progress: 출발 시각 도달
    in_progress --> completed: 출발 + 3시간
    recruiting --> cancelled: 방장 취소 (출발 전만)
    full --> cancelled
    closed --> cancelled
    in_progress --> cancelled: 관리자 강제 취소만 가능
    completed --> [*]
    cancelled --> [*]
```

| 응답 필드 | 값 | 판정 (위에서부터 먼저 맞는 것) |
|---|---|---|
| `status` | `cancelled` | DB status가 cancelled |
| | `completed` | 현재 ≥ 출발 + 3시간 |
| | `in_progress` | 현재 ≥ 출발 |
| | `closed` | `recruitment_open = false` |
| | `full` | 참여 인원 ≥ 정원 |
| | `recruiting` | 그 외 |
| `recruitment_status` | `cancelled` / `ended` / `closed` / `full` / `recruiting` | 위와 같되 출발 이후는 모두 `ended` |
| `chat_status` | `expired` | 현재 ≥ `chat_visible_until` |
| | `read_only` | 취소됐거나 현재 ≥ `chat_writable_until` |
| | `writable` | 그 외 |

채팅 기한(`chat_deadlines`):

| 팟 | `chat_writable_until` | `chat_visible_until` |
|---|---|---|
| 정상 | 출발 + 3시간 | 출발 + 48시간 |
| 취소됨 | 취소 시각 (즉시 읽기 전용) | 취소 + 48시간 |

## 시간에 따른 제한과 데이터 보존

```mermaid
flowchart LR
    A[생성] -->|출발 5분 전까지 생성 가능<br/>오늘·내일만| B[출발 시각]
    B -->|+3시간| C[채팅 읽기 전용]
    C -->|+48시간| D[채팅 열람 종료<br/>메시지 삭제]
    D -->|+7일| E[신고 접수 마감]
    E -->|+30일| F[만남 코드 삭제<br/>이용 내역에서 사라짐]
    F -->|+1년| G[팟·참여 기록 삭제]
```

| 기준 | 시점 | 처리 |
|---|---|---|
| 출발 | — | 수정·나가기·방장 취소·모집 변경 불가. 새 팟 생성·참여 가능해짐 |
| 출발 + 3시간 | API 계산 | 채팅 쓰기 불가 (`CHAT_READ_ONLY`) |
| 출발(취소) + 48시간 | API 계산 | 채팅 조회 불가 (`410 CHAT_EXPIRED`) |
| | pg_cron 매일 19:00 UTC (04:00 KST) | `taxi_messages` 행 삭제 (`cleanup_expired_taxi_messages`) |
| 출발 + 7일 | API 계산 | 신고 불가 (`REPORT_WINDOW_CLOSED`) |
| 출발 + 30일 | API 계산 | `meeting_code` 를 `null` 로 응답, `history` 목록에서 제외 |
| | pg_cron (위와 같은 작업) | `meeting_code` 컬럼을 null로 |
| 출발(취소) + 1년 | pg_cron 매일 19:20 UTC (04:20 KST) | `taxi_parties` 삭제 → 참여자·메시지 cascade (`purge_expired_taxi_records`) |
| 제재 종료·철회 + 1년, 경고 + 1년 | 같은 작업 | `taxi_sanctions` 삭제 |
| 정지 보류 종료 | 같은 작업 | `taxi_sanction_holds` 삭제 |
| 푸시 토큰 60일 미갱신 | 같은 작업 | `taxi_push_tokens` 삭제 |

채팅은 48시간 뒤 지워지므로, 신고가 들어오면 그 시점의 최근 채팅 200건을 라벨로 바꿔 `taxi_reports.evidence` 에 따로 저장한다.

## 생성·참여 제약

| 제약 | 값 | 에러 코드 |
|---|---|---|
| 약관 동의 | 현재 버전(`TAXI_TERMS_VERSION = 1`)에 동의해야 생성·참여·채팅 가능 | `TERMS_REQUIRED` |
| 서비스 스위치 | 관리자가 끄면 새 생성·참여만 차단. 조회·채팅·나가기는 가능 | `TAXI_DISABLED` |
| 이용 정지 | 정지 중이면 새 생성·참여만 차단 | `TAXI_SUSPENDED` |
| 출발 시각 하한 | 현재 + 5분 이후 | `DEPARTURE_TOO_SOON` |
| 출발 시각 상한 | KST 기준 오늘 또는 내일 | `DEPARTURE_TOO_FAR` |
| 출발 시각 단위 | 5분 단위, 초·마이크로초 0 | `DEPARTURE_INTERVAL_INVALID` |
| 정원 | 방장 포함 2~4명 | 422 |
| 거점 | 출발지 ≠ 도착지, 둘 다 존재하고 활성 | `SAME_LOCATION`, `LOCATION_NOT_FOUND`, `LOCATION_INACTIVE` |
| 동시 참여 | **출발 전인 활성 팟은 사용자당 하나** | `ACTIVE_PARTY_EXISTS` |
| 차단 | 서로 차단 관계인 사람이 있는 팟은 목록에서 숨기고 참여도 막음 | `PARTY_NOT_JOINABLE` |

동시성: 생성·참여 시 사용자 단위 advisory lock(`pg_advisory_xact_lock`)을 잡고, 팟 행은 `SELECT … FOR UPDATE` 로 잠근다. 같은 사용자가 동시에 두 팟에 들어가거나 정원을 넘겨 참여하는 것을 막는다.

## 실시간 구조

```mermaid
flowchart LR
    subgraph Apps[Flutter 앱들]
        U1[사용자 A]
        U2[사용자 B]
    end
    subgraph API[FastAPI]
        REST[REST 핸들러]
        WS1[A의 WebSocket 핸들러]
        WS2[B의 WebSocket 핸들러]
    end
    R[(Redis Pub/Sub)]
    DB[(Postgres)]
    FCM[Firebase Cloud Messaging]

    U1 -->|POST join 등| REST
    U1 <-->|/ws/taxi| WS1
    U2 <-->|/ws/taxi| WS2
    REST --> DB
    WS1 -->|message.send 저장| DB
    REST -->|PUBLISH taxi:user:B<br/>PUBLISH taxi:parties| R
    WS1 -->|PUBLISH taxi:user:A, taxi:user:B| R
    R -->|SUBSCRIBE taxi:user:A + taxi:parties| WS1
    R -->|SUBSCRIBE taxi:user:B + taxi:parties| WS2
    REST -.비동기.-> FCM
    WS1 -.비동기.-> FCM
    FCM -.푸시.-> U2
```

- 각 WebSocket 연결은 Redis 채널 두 개를 구독한다: 개인 채널 `taxi:user:{user_id}`, 공용 채널 `taxi:parties`.
- 서버는 상태를 바꾼 뒤 **참여자별로 따로 직렬화한 이벤트**를 각자의 개인 채널에 발행한다(`is_mine`, `is_me`, `unread_count`, `sender_blocked` 가 보는 사람마다 다르기 때문).
- 공용 채널에는 팟 ID만 실은 `parties.changed` 를 보낸다. 앱은 이를 받으면 자기 필터로 목록을 다시 조회한다.
- Pub/Sub이라 워커·서버가 여러 대여도 동작한다.
- `REDIS_ENABLED=false` 는 캐시만 끈다. 택시 실시간은 대체 수단이 없어 **항상 Redis에 연결**한다.
- 발행은 best-effort다. Redis 발행이 실패해도 이미 커밋된 DB 변경은 되돌리지 않는다.

### 어떤 동작이 어떤 이벤트·푸시를 만드는가

| 동작 | 시스템 메시지 | `message.created` | `party.updated` + `parties.changed` | 푸시 |
|---|---|---|---|---|
| 팟 생성 | `택시팟이 만들어졌습니다.` | — | 예 | — |
| 팟 수정 (변경 있음) | `방장이 택시팟 안내를 수정했습니다.` | 예 | 예 | 방장 제외 |
| 참여 | `{라벨}님이 참여했습니다.` | 예 | 예 | 참여한 본인 제외 |
| 나가기 | `{라벨}님이 나갔습니다.` | 예 | 예 | 남은 전원 |
| 방장 취소 | `방장이 택시팟을 취소했습니다. 사유: …` | 예 | 예 | 방장 제외 |
| 모집 마감·재개 | `방장이 모집을 마감했습니다.` / `…다시 시작했습니다.` | 예 | 예 | **없음** |
| 채팅 전송 | — | 예 | — | 보낸 사람 제외, 보낸 사람을 차단한 사람 제외 |
| 신고 · 차단 | — | — | — | — (상대에게 알리지 않음) |

## 채팅 전송 흐름

```mermaid
sequenceDiagram
    autonumber
    participant A as 앱 (보내는 사람)
    participant WS as FastAPI /ws/taxi
    participant DB as Postgres
    participant R as Redis Pub/Sub
    participant B as 앱 (다른 참여자)
    participant F as FCM

    A->>A: client_message_id(UUID) 생성<br/>화면에 "전송 중" 말풍선 표시
    A->>WS: {"type":"message.send", party_id, client_message_id, content}
    WS->>DB: 같은 client_message_id로 보낸 메시지가 있는가?
    alt 처음 보내는 메시지
        WS->>DB: 약관·참여 여부·chat_status·속도 제한 확인
        WS->>DB: INSERT taxi_messages<br/>보낸 사람의 last_read_message_id 갱신
        WS->>R: 참여자마다 PUBLISH taxi:user:{id}
        R-->>WS: (자기 채널 구독으로 수신)
        WS-->>A: message.created (is_mine=true, client_message_id 포함)
        R-->>B: message.created (is_mine=false)
        WS--)F: 푸시 예약 (taxi:push:message:{id} 로 중복 방지)
        F--)B: 알림 (앱을 닫은 참여자)
    else 재전송 (응답을 못 받아 다시 보냄)
        WS-->>A: 기존 메시지의 message.created 만 다시 전달<br/>다른 참여자·푸시는 생략
    end
    A->>A: client_message_id로 "전송 중" 말풍선을 확정 메시지로 교체

    opt 실패
        WS-->>A: {"type":"error", code, message, party_id, client_message_id}
    end
```

- 보낸 사람에게 돌아오는 `message.created`(자기 메시지, `client_message_id` 포함)가 **전송 확인(ack)** 역할을 한다.
- Redis 발행이 실패하면 서버가 보낸 사람의 이벤트만 소켓에 직접 써서 ack는 보장한다.
- 속도 제한: 같은 팟에서 같은 사용자가 **10초에 5건**까지.

## 신고 → 제재 → 확인

```mermaid
sequenceDiagram
    autonumber
    participant U as 신고자 앱
    participant API as FastAPI
    participant DB as Postgres
    participant AD as 관리자 (admin-v2)
    participant T as 제재 대상 앱

    U->>API: POST /api/taxi/parties/{id}/reports<br/>{target_label, reason, detail, message_id}
    API->>DB: 라벨 → 사용자 변환, 최근 채팅 200건을 evidence로 저장
    API-->>U: 201 {id, created_at}
    Note over T: 신고당한 사람에게는 알리지 않는다

    AD->>API: GET /api/admin-v2/taxi-reports
    AD->>API: POST /api/admin-v2/taxi-reports/{id}/sanction {level, reason}
    API->>DB: taxi_sanctions 생성, 신고를 resolved로

    T->>API: GET /api/taxi/home (또는 /me/restriction)
    API-->>T: restriction.notice = 미확인 제재<br/>restriction.suspension = 적용 중 정지
    T->>T: 제재 안내 화면 표시
    T->>API: POST /api/taxi/me/sanctions/{id}/ack
    API-->>T: 204

    T->>API: POST /api/taxi/parties (정지 중)
    API-->>T: 403 TAXI_SUSPENDED "10월 12일 14:00까지 택시팟을 만들거나 참여할 수 없어요."
```

제재 단계: `warning`(경고) → `suspend_3d`(3일) → `suspend_7d`(7일) → `permanent`(영구). 정지 중에도 **이미 참여한 팟의 조회·채팅·나가기·신고는 가능**하고 새 생성·참여만 막힌다. 관리자 쪽 API는 [07-admin-v2.md](07-admin-v2.md).

## 앱 화면 진입 흐름

```mermaid
sequenceDiagram
    autonumber
    participant App as Flutter 앱
    participant API as FastAPI
    participant F as FCM

    Note over App: 택시 메뉴 탭 → 인증 게이트
    App->>API: GET /api/app-auth/me
    Note over App: 택시 홈 진입 (TaxiHomeViewModel)
    App->>API: GET /api/taxi/home?date=오늘&include=locations
    API-->>App: locations, parties, my_parties, recent_chats, restriction
    alt restriction.terms_required
        App->>API: PUT /api/taxi/me/terms {version: 1}
    end
    alt restriction.notice 있음
        App->>API: POST /api/taxi/me/sanctions/{id}/ack
    end
    App->>API: WebSocket /ws/taxi (Authorization 헤더)
    opt 알림 켜짐
        App->>F: getToken()
        App->>API: PUT /api/taxi/me/push-token {token, platform}
    end

    Note over App: 채팅방 진입
    App->>API: GET /api/taxi/parties/{id}/messages
    App->>API: PUT /api/taxi/parties/{id}/messages/read {last_message_id}

    Note over App: 소켓 재연결 시 (onConnected)
    App->>API: 놓친 내용 다시 조회 (home / messages)
```

앱의 WebSocket 동작(`taxi_realtime_service.dart`): 연결 타임아웃 5초, WebSocket 프로토콜 ping 25초 간격, 끊기면 1·2·4·8·16초 후 재시도하고 그 이후로는 30초 간격. 포그라운드로 돌아오면 기존 연결을 버리고 새로 맺는다.

---

# 공통 스키마

## TaxiLocation

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | |
| `name` | string | 거점 이름 (예: `아산캠퍼스`, `천안아산역`) |
| `category` | string | `campus` / `station` / `terminal` / `other` |
| `sort_order` | int | 표시 순서 |
| `is_active` | boolean | |

## TaxiPartySummary

목록·이벤트에 쓰이는 팟 요약.

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | UUID | |
| `meeting_code` | string \| null | 만나서 서로 확인하는 4자리 코드(혼동되는 `0 1 I O` 제외). 출발 30일 뒤 `null` |
| `departure_location` | TaxiLocation | 출발 거점 |
| `destination_location` | TaxiLocation | 도착 거점 |
| `departure_summary` | string | 출발 위치 상세 (최대 80자) |
| `destination_summary` | string \| null | 도착 위치 상세 |
| `departure_at` | datetime (UTC) | 출발 시각 |
| `max_members` | int | 정원 (2~4) |
| `current_members` | int | 현재 인원 |
| `remaining_seats` | int | 남은 자리 |
| `status` | string | [팟 상태](#팟-상태) |
| `recruitment_status` | string | |
| `chat_status` | string | `writable` / `read_only` / `expired` |
| `chat_writable_until` | datetime | |
| `chat_visible_until` | datetime | |
| `is_owner` | boolean | 내가 방장인가 |
| `is_member` | boolean | 내가 참여 중인가 |
| `unread_count` | int | 안 읽은 메시지 수. 참여 중이 아니거나 채팅이 만료되면 0 |

## TaxiPartyDetail

`TaxiPartySummary` 의 모든 필드 + 아래.

| 필드 | 타입 | 설명 |
|---|---|---|
| `member_note` | string \| null | 참여자에게만 보이는 안내. **참여자가 아니면 항상 `null`** |
| `members` | array | 현재 참여자 (참여 순) |
| `cancellation_reason` | string \| null | |
| `created_at` | datetime | |

`members[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `label` | string | `방장` / `참여자 N` |
| `is_owner` | boolean | |
| `is_me` | boolean | |
| `joined_at` | datetime | |
| `is_blocked` | boolean | 내가 차단한 사람인가 |

```json
{
  "id": "0b6f5d6e-2c1a-4e55-9f0b-6f3f3d0a9c11",
  "meeting_code": "K7QP",
  "departure_location": { "id": 1, "name": "아산캠퍼스", "category": "campus", "sort_order": 1, "is_active": true },
  "destination_location": { "id": 3, "name": "천안아산역", "category": "station", "sort_order": 3, "is_active": true },
  "departure_summary": "정문 택시 승강장",
  "destination_summary": null,
  "departure_at": "2026-10-09T09:30:00Z",
  "max_members": 4,
  "current_members": 2,
  "remaining_seats": 2,
  "status": "recruiting",
  "recruitment_status": "recruiting",
  "chat_status": "writable",
  "chat_writable_until": "2026-10-09T12:30:00Z",
  "chat_visible_until": "2026-10-11T09:30:00Z",
  "is_owner": true,
  "is_member": true,
  "unread_count": 0,
  "member_note": "검은색 백팩 메고 있어요",
  "members": [
    { "label": "방장", "is_owner": true, "is_me": true, "joined_at": "2026-10-09T08:50:00Z", "is_blocked": false },
    { "label": "참여자 1", "is_owner": false, "is_me": false, "joined_at": "2026-10-09T08:55:12Z", "is_blocked": false }
  ],
  "cancellation_reason": null,
  "created_at": "2026-10-09T08:50:00Z"
}
```

## TaxiMessage

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | 팟 구분 없이 증가하는 메시지 ID |
| `party_id` | UUID | |
| `message_type` | string | `chat` / `system` |
| `sender_label` | string \| null | 보낸 사람 라벨. 시스템 메시지는 `null`. 탈퇴 등으로 참여 기록을 찾을 수 없으면 `참여자` |
| `is_mine` | boolean | |
| `content` | string | 최대 500자 |
| `created_at` | datetime | |
| `client_message_id` | UUID \| null | **보낸 본인에게만** 채워짐 |
| `sender_blocked` | boolean | 내가 차단한 사람의 메시지. 앱이 접어서 보여줌 |

## TaxiRestriction

| 필드 | 타입 | 설명 |
|---|---|---|
| `user_key` | string | 내 고유번호 6자리(16진수). 관리자 화면의 익명 ID와 같아 이의제기 때 알려주는 용도 |
| `suspension` | TaxiSanction \| null | 지금 적용 중인 정지. 여러 건이면 영구 정지, 그다음 가장 늦게 끝나는 것 |
| `notice` | TaxiSanction \| null | 아직 확인하지 않은 가장 최근 제재(경고 포함). 이미 끝난 기간 정지는 제외 |
| `terms_required` | boolean | 약관 동의가 필요한가 |

`TaxiSanction`: `id` (int), `level`, `reason` (사용자에게 그대로 보여주는 사유), `starts_at`, `ends_at` (경고·영구 정지는 `null`)

---

# 조회

## GET /api/taxi/home

택시 화면에 들어오거나 돌아올 때 필요한 데이터를 한 번에 받는다. 개별 API 여러 개를 요청 하나로 대신한다.

- **소스**: [routers/taxi.py:115](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.getHome()` — `taxi_repository.dart:59`

**쿼리 파라미터**

| 이름 | 타입 | 필수 | 기본값 | 설명 |
|---|---|---|---|---|
| `date` | date | 예 | — | 검색할 날짜 (KST) |
| `departure_location_id` | int | 아니오 | — | 출발 거점 필터 |
| `destination_location_id` | int | 아니오 | — | 도착 거점 필터 |
| `include_unavailable` | boolean | 아니오 | `false` | 마감·정원 찬 팟도 포함 |
| `include` | string | 아니오 | `""` | 쉼표로 구분한 추가 항목: `locations`, `history`. 소문자와 쉼표만 허용 |
| `limit` | int | 아니오 | 20 | 1~50 |

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `locations` | TaxiLocation[] \| null | `include` 에 `locations` 가 있을 때만 |
| `parties` | `{items, next_cursor}` | [`GET /parties`](#get-apitaxiparties) 의 첫 페이지와 동일 |
| `my_parties` | TaxiPartyDetail[] | 출발 전인 내 팟. 대개 0~1건 |
| `recent_chats` | TaxiPartySummary[] | [`my-parties?scope=recent_chats`](#get-apitaximy-parties) 와 동일 |
| `history` | TaxiPartySummary[] \| null | `include` 에 `history` 가 있을 때만 |
| `restriction` | TaxiRestriction | [`/me/restriction`](#get-apitaximerestriction) 과 동일 |

**에러**: 422 (`date` 누락, `include` 형식 위반, `limit` 범위 밖)

**부수효과**: `restriction` 을 만들면서 탈퇴 전 정지 이어받기(`claim_sanction_hold`)가 실행될 수 있다. [/me/restriction](#get-apitaximerestriction) 참고.

---

## GET /api/taxi/locations

활성 거점 목록.

- **소스**: [routers/taxi.py:105](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.getLocations()` — `taxi_repository.dart:27`

**응답 200**: `TaxiLocation[]` — `sort_order` → `name` 오름차순. 비활성 거점은 제외.

거점은 관리자가 [`/api/admin-v2/taxi-locations`](07-admin-v2.md) 로 관리한다.

---

## GET /api/taxi/parties

날짜별 팟 검색 목록. 커서 기반 페이지네이션.

- **소스**: [routers/taxi.py:158](../../routers/taxi.py) → `services/taxi.py` `list_parties`
- **앱 호출 위치**: `TaxiRepository.getParties()` — `taxi_repository.dart:34`

**쿼리 파라미터**: [`/home`](#get-apitaxihome) 의 `date`, `departure_location_id`, `destination_location_id`, `include_unavailable`, `limit` 과 같고, 추가로:

| 이름 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `cursor` | string | 아니오 | 이전 응답의 `next_cursor` |

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `items` | TaxiPartySummary[] | 출발 시각 → ID 오름차순 |
| `next_cursor` | string \| null | 다음 페이지가 있으면 불투명 문자열, 없으면 `null` |

**포함 조건**

1. DB status가 `active` 이고, 출발 시각이 **지금 이후**이면서 `date` 의 KST 하루 범위 안.
2. 거점 필터가 있으면 일치하는 것.
3. `include_unavailable=false` 이면 `status = recruiting` 이거나 내가 참여 중인 팟만.
4. 나와 차단 관계(어느 쪽이 차단했든)인 사람이 참여 중인 팟은 제외. 단, 내가 이미 참여한 팟은 남긴다.

**에러**

| 상태 | code | 조건 |
|---|---|---|
| 400 | `INVALID_CURSOR` | `cursor` 를 해석할 수 없음 |

`cursor` 는 `{departure_at, id}` 를 base64url로 인코딩한 값이다. 클라이언트는 내용을 해석하지 말고 그대로 돌려보낸다.

---

## GET /api/taxi/my-parties

내가 **현재 참여 중인**(나가지 않은) 팟 목록.

- **소스**: [routers/taxi.py:187](../../routers/taxi.py) → `list_my_parties`
- **앱 호출 위치**: `TaxiRepository.getMyParties()` — `taxi_repository.dart:88`

**쿼리 파라미터**

| 이름 | 타입 | 기본값 | 값 |
|---|---|---|---|
| `scope` | string | `active` | `active` / `recent_chats` / `history` |

| scope | 포함 조건 | 정렬 |
|---|---|---|
| `active` | 취소되지 않았고 출발 전 | 출발 시각 오름차순 |
| `recent_chats` | 출발한 지 48시간 이내, 또는 취소된 지 48시간 이내 | 채팅 쓰기 가능한 것 먼저, 그 안에서 출발 시각 내림차순 |
| `history` | 취소됐거나 출발했고, 출발 시각이 최근 30일 이내 | 출발 시각 내림차순 |

**응답 200**: `TaxiPartySummary[]`

**에러**: 422 (`scope` 가 세 값이 아님)

---

## GET /api/taxi/parties/{party_id}

팟 상세.

- **소스**: [routers/taxi.py:215](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.getParty()` — `taxi_repository.dart:97`

**응답 200**: `TaxiPartyDetail`

참여자가 아니어도 조회할 수 있다. 이때 `member_note` 는 `null`, `is_member` 는 `false` 다. 참여자 목록(라벨)은 보인다.

**에러**: 404 `PARTY_NOT_FOUND`

---

# 팟 만들기와 참여

## POST /api/taxi/parties

- **소스**: [routers/taxi.py:198](../../routers/taxi.py) → `create_party`
- **앱 호출 위치**: `TaxiRepository.createParty()` — `taxi_repository.dart:101`

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `client_request_id` | UUID | 예 | 앱이 생성. 중복 생성 방지 키 |
| `departure_location_id` | int | 예 | |
| `destination_location_id` | int | 예 | 출발지와 달라야 함 |
| `departure_summary` | string | 예 | 1~80자, 앞뒤 공백 제거 후 비어 있으면 안 됨 |
| `destination_summary` | string \| null | 아니오 | 최대 80자. 빈 문자열은 `null` 로 저장 |
| `member_note` | string \| null | 아니오 | 최대 500자 |
| `departure_at` | datetime | 예 | [생성·참여 제약](#생성참여-제약) |
| `max_members` | int | 예 | 2~4 |

```json
{
  "client_request_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "departure_location_id": 1,
  "destination_location_id": 3,
  "departure_summary": "정문 택시 승강장",
  "member_note": "검은색 백팩 메고 있어요",
  "departure_at": "2026-10-09T09:30:00Z",
  "max_members": 4
}
```

**응답 201**: 생성된 `TaxiPartyDetail`

**멱등성**: 같은 사용자가 같은 `client_request_id` 로 다시 보내면 새로 만들지 않고 **기존 팟을 201로** 돌려준다. 이 경우 아래 검증을 다시 하지 않는다(약관 확인은 예외). 네트워크 오류로 응답을 못 받았을 때 그대로 재전송하면 된다.

**에러** (검사 순서대로)

| 상태 | code | message |
|---|---|---|
| 403 | `TERMS_REQUIRED` | 택시팟 이용약관에 동의한 뒤 이용할 수 있어요. |
| 503 | `TAXI_DISABLED` | 현재 택시팟 서비스를 운영하지 않아요. |
| 403 | `TAXI_SUSPENDED` | N월 N일 HH:MM까지 택시팟을 만들거나 참여할 수 없어요. / 택시팟 이용이 영구 제한됐어요. |
| 400 | `DEPARTURE_TOO_SOON` | 출발 시각은 현재보다 5분 이후여야 합니다. |
| 400 | `DEPARTURE_TOO_FAR` | 출발 시각은 오늘 또는 내일만 선택할 수 있습니다. |
| 400 | `DEPARTURE_INTERVAL_INVALID` | 출발 시각은 5분 단위로 선택해야 합니다. |
| 400 | `SAME_LOCATION` | 출발지와 도착지는 달라야 합니다. |
| 404 | `LOCATION_NOT_FOUND` | 택시 거점을 찾을 수 없습니다. |
| 409 | `LOCATION_INACTIVE` | 현재 사용할 수 없는 택시 거점입니다. |
| 409 | `ACTIVE_PARTY_EXISTS` | 이미 모집 중인 택시팟이 있습니다. 모집 종료 후 다시 시도해주세요. |
| 409 | `PARTY_CREATE_CONFLICT` | 택시팟 생성 요청이 충돌했습니다. |
| 503 | `MEETING_CODE_UNAVAILABLE` | 택시팟 코드를 발급하지 못했습니다. 잠시 후 다시 시도해주세요. |

**동작**: 만남 코드 4자리를 무작위로 만들고, 유일 제약에 걸리면 최대 10번 다시 뽑는다. 방장을 참여자로 추가하고(`anonymous_number = null`) 시스템 메시지를 남긴다. 커밋 후 `party.updated`·`parties.changed` 를 발행한다.

---

## POST /api/taxi/parties/{party_id}/join

- **소스**: [routers/taxi.py:250](../../routers/taxi.py) → `join_party`
- **앱 호출 위치**: `TaxiRepository.joinParty()` — `taxi_repository.dart:128`

**요청**: 본문 없음.

**응답 200**: 참여 후의 `TaxiPartyDetail`

**멱등성**: 이미 참여 중이면 아무것도 바꾸지 않고 현재 상세를 200으로 돌려준다(서비스 스위치·정지 여부도 다시 확인하지 않는다).

**에러**

| 상태 | code | message |
|---|---|---|
| 403 | `TERMS_REQUIRED` | 택시팟 이용약관에 동의한 뒤 이용할 수 있어요. |
| 503 | `TAXI_DISABLED` | 현재 택시팟 서비스를 운영하지 않아요. |
| 403 | `TAXI_SUSPENDED` | (정지 안내) |
| 404 | `PARTY_NOT_FOUND` | 택시팟을 찾을 수 없습니다. |
| 409 | `PARTY_NOT_JOINABLE` | 현재 참여할 수 없는 택시팟입니다. |
| 409 | `ACTIVE_PARTY_EXISTS` | 이미 모집 중인 택시팟이 있습니다. 모집 종료 후 다시 시도해주세요. |
| 409 | `PARTY_FULL` | 택시팟 정원이 마감되었습니다. |

`PARTY_NOT_JOINABLE` 은 두 경우에 난다: (1) 팟 상태가 `recruiting` 이 아님(정원 참·마감·출발·취소), (2) 차단 관계인 사람이 참여 중. 차단 사실이 드러나지 않도록 같은 코드와 문구를 쓴다.

**동작**

```mermaid
flowchart TD
    A[POST join] --> T{약관 동의?}
    T -- 아니오 --> E1[403 TERMS_REQUIRED]
    T -- 예 --> M{이미 참여 중?}
    M -- 예 --> OK0[200 현재 상세 그대로]
    M -- 아니오 --> S{서비스 켜짐? 정지 아님?}
    S -- 아니오 --> E2[503 TAXI_DISABLED / 403 TAXI_SUSPENDED]
    S -- 예 --> L[팟 행 FOR UPDATE 잠금]
    L --> R{status = recruiting?<br/>차단 관계 없음?}
    R -- 아니오 --> E3[409 PARTY_NOT_JOINABLE]
    R -- 예 --> U[사용자 advisory lock]
    U --> P{출발 전 활성 팟이 이미 있음?}
    P -- 예 --> E4[409 ACTIVE_PARTY_EXISTS]
    P -- 아니오 --> N{예전에 참여했다 나간 팟?}
    N -- 예 --> N1[기존 행 재사용<br/>같은 번호, joined_at 갱신]
    N -- 아니오 --> N2[새 참여 행<br/>번호 = 최대 번호 + 1]
    N1 --> C[시스템 메시지 + commit]
    N2 --> C
    C --> PUB[message.created, party.updated,<br/>parties.changed 발행 + 푸시]
    PUB --> OK[200 상세]
```

---

## DELETE /api/taxi/parties/{party_id}/members/me

팟에서 나간다.

- **소스**: [routers/taxi.py:269](../../routers/taxi.py) → `leave_party`
- **앱 호출 위치**: `TaxiRepository.leaveParty()` — `taxi_repository.dart:167`

**응답 200**: `{ "success": true }`

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | 택시팟을 찾을 수 없습니다. |
| 409 | `OWNER_CANNOT_LEAVE` | 방장은 택시팟을 취소해야 합니다. |
| 404 | `MEMBERSHIP_NOT_FOUND` | 참여 중인 택시팟이 아닙니다. |
| 409 | `PARTY_ALREADY_DEPARTED` | 출발 후에는 택시팟에서 나갈 수 없습니다. |

**동작**: 참여 행을 지우지 않고 `left_at` 만 기록한다. 그래서 나간 뒤에도 그 사람을 신고·차단할 수 있고, 다시 들어오면 같은 번호를 받는다. 정원이 찼던 팟이면 자리가 나 다시 `recruiting` 이 된다.

---

# 방장 전용

## PATCH /api/taxi/parties/{party_id}

- **소스**: [routers/taxi.py:229](../../routers/taxi.py) → `update_party`
- **앱 호출 위치**: `TaxiRepository.updateParty()` — `taxi_repository.dart:134`

**요청 본문** — 모두 선택

| 필드 | 타입 | 다른 참여자가 있을 때 | 비고 |
|---|---|---|---|
| `departure_location_id` | int | **변경 불가** | |
| `destination_location_id` | int | **변경 불가** | |
| `departure_at` | datetime | **변경 불가** | 생성과 같은 시각 규칙 적용 |
| `max_members` | int (2~4) | **변경 불가** | |
| `departure_summary` | string (1~80) | 변경 가능 | `null`·생략은 "변경 없음" |
| `destination_summary` | string \| null (≤80) | 변경 가능 | 필드를 보내고 값이 `null`·빈 문자열이면 **지움** |
| `member_note` | string \| null (≤500) | 변경 가능 | 위와 같음 |

**응답 200**: 수정 후의 `TaxiPartyDetail`

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | 택시팟을 찾을 수 없습니다. |
| 403 | `OWNER_REQUIRED` | 방장만 택시팟을 수정할 수 있습니다. |
| 409 | `PARTY_NOT_EDITABLE` | 더 이상 수정할 수 없는 택시팟입니다. (취소됐거나 출발함) |
| 409 | `PARTY_CORE_FIELDS_LOCKED` | 참여자가 있는 방은 경로, 시간, 정원을 변경할 수 없습니다. |
| 400 / 404 / 409 | `SAME_LOCATION` / `LOCATION_NOT_FOUND` / `LOCATION_INACTIVE` | 거점 검증 |
| 400 | `DEPARTURE_TOO_SOON` / `DEPARTURE_TOO_FAR` / `DEPARTURE_INTERVAL_INVALID` | 시각 검증 |
| 409 | `OVERLAPPING_PARTY` | 출발 시각이 2시간 이내인 다른 택시팟에 이미 참여 중입니다. |

**동작**: 실제로 바뀐 값이 없으면 메시지·이벤트 없이 현재 상세를 돌려준다(이때도 `party.updated` 는 발행된다). 바뀐 값이 있으면 시스템 메시지 `방장이 택시팟 안내를 수정했습니다.` 를 남긴다.

---

## POST /api/taxi/parties/{party_id}/cancel

- **소스**: [routers/taxi.py:286](../../routers/taxi.py) → `cancel_party`
- **앱 호출 위치**: `TaxiRepository.cancelParty()` — `taxi_repository.dart:170`

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `reason` | string \| null | 아니오 | 최대 200자. 본문 `{}` 는 필수 |

**응답 200**: `{ "success": true }`

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | |
| 403 | `OWNER_REQUIRED` | 방장만 택시팟을 취소할 수 있습니다. |
| 409 | `PARTY_ALREADY_DEPARTED` | 출발 후에는 택시팟을 취소할 수 없습니다. |

이미 취소된 팟이면 아무것도 하지 않고 성공을 돌려준다.

**동작**: `status = cancelled`, `recruitment_open = false`, 취소 시각·사유 기록. 채팅은 즉시 읽기 전용이 되고 취소 후 48시간 동안 볼 수 있다. 참여자들은 새 팟을 만들거나 다른 팟에 참여할 수 있게 된다.

---

## PUT /api/taxi/parties/{party_id}/recruitment

모집을 마감하거나 다시 연다.

- **소스**: [routers/taxi.py:307](../../routers/taxi.py) → `set_recruitment`
- **앱 호출 위치**: `TaxiRepository.setRecruitment()` — `taxi_repository.dart:176`

**요청 본문**: `{ "is_open": false }`

**응답 200**: `{ "success": true }`

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | |
| 403 | `OWNER_REQUIRED` | 방장만 모집 상태를 변경할 수 있습니다. |
| 409 | `PARTY_NOT_EDITABLE` | 모집 상태를 변경할 수 없습니다. (취소됐거나 출발함) |
| 409 | `PARTY_FULL` | 정원이 가득 차 모집을 다시 열 수 없습니다. |

이미 같은 상태면 메시지 없이 성공. 상태가 바뀌면 시스템 메시지를 남기되 **푸시는 보내지 않는다.**

---

# 채팅

메시지 **보내기**는 REST가 아니라 [WebSocket](#ws-wstaxi) 으로 한다. REST는 내역 조회와 읽음 처리만 제공한다.

## GET /api/taxi/parties/{party_id}/messages

- **소스**: [routers/taxi.py:329](../../routers/taxi.py) → `list_messages`
- **앱 호출 위치**: `TaxiRepository.getMessages()` / `getMessagePage()` — `taxi_repository.dart:182, 188`

**쿼리 파라미터**

| 이름 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `before_id` | int | — | 이 ID보다 **작은** 메시지만. 생략하면 최신부터 |
| `limit` | int | 50 | 1~100 |

**응답 200**

| 필드 | 타입 | 설명 |
|---|---|---|
| `items` | TaxiMessage[] | **오래된 것 → 최신** 순 |
| `next_before_id` | int \| null | 더 과거 메시지가 있으면 이 값을 `before_id` 로 다시 요청. 없으면 `null` |

```json
{
  "items": [
    { "id": 5012, "party_id": "0b6f5d6e-…", "message_type": "system", "sender_label": null,
      "is_mine": false, "content": "참여자 1님이 참여했습니다.", "created_at": "2026-10-09T08:55:12Z",
      "client_message_id": null, "sender_blocked": false },
    { "id": 5013, "party_id": "0b6f5d6e-…", "message_type": "chat", "sender_label": "참여자 1",
      "is_mine": false, "content": "정문 앞에 있어요", "created_at": "2026-10-09T08:56:00Z",
      "client_message_id": null, "sender_blocked": false }
  ],
  "next_before_id": null
}
```

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | |
| 403 | `MEMBERSHIP_REQUIRED` | 참여자만 채팅을 볼 수 있습니다. |
| 410 | `CHAT_EXPIRED` | 보관 기간이 지나 삭제된 채팅입니다. |

나간 사람은 조회할 수 없다. 참여 전에 오간 메시지도 참여 후에는 모두 보인다.

---

## PUT /api/taxi/parties/{party_id}/messages/read

- **소스**: [routers/taxi.py:352](../../routers/taxi.py) → `mark_messages_read`
- **앱 호출 위치**: `TaxiRepository.markRead()` — `taxi_repository.dart:207`

**요청 본문**: `{ "last_message_id": 5013 }` (0보다 큰 정수)

**응답 200**: `{ "success": true }`

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | |
| 403 | `MEMBERSHIP_REQUIRED` | 참여자만 읽음 상태를 변경할 수 있습니다. |
| 410 | `CHAT_EXPIRED` | 보관 기간이 지나 삭제된 채팅입니다. |
| 404 | `MESSAGE_NOT_FOUND` | 메시지를 찾을 수 없습니다. (이 팟의 메시지가 아님) |

**동작**: `last_read_message_id` 를 기존 값과 요청 값 중 **큰 쪽**으로 둔다(뒤로 되돌아가지 않는다). `unread_count` 는 이 값보다 ID가 큰 메시지 수다. 메시지를 보낸 사람은 자기 메시지까지 자동으로 읽음 처리되므로 따로 호출할 필요가 없다.

---

## WS /ws/taxi

- **소스**: [routers/taxi.py:556](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRealtimeService.connect()` — `lib/features/taxi/services/taxi_realtime_service.dart:45`
- **URL**: `wss://hotong.click/ws/taxi`

### 연결·인증

| 단계 | 내용 |
|---|---|
| 인증 | HTTP 업그레이드 요청의 **`Authorization: Bearer <supabase access token>` 헤더**. 쿼리스트링이나 첫 메시지로는 받지 않는다 |
| 검증 | REST와 같은 [access token 검증](01-auth.md#access-token-검증-규칙) |
| 실패 | 연결을 수락하지 않고 닫는다 (close code 4401, reason `Authentication required` 또는 `Invalid access token`). 수락 전이라 클라이언트는 핸드셰이크 실패로 받는다 |
| 성공 | 수락 후 Redis `taxi:user:{user_id}`, `taxi:parties` 구독 |
| 토큰 만료 | 토큰의 `exp` 시각이 되면 서버가 **close code 4401, reason `Access token expired`** 로 끊는다. 앱은 재연결하면서 새 토큰을 쓴다 |

브라우저 WebSocket API는 헤더를 설정할 수 없으므로 이 엔드포인트는 네이티브 클라이언트 전용이다.

### 클라이언트 → 서버

모든 메시지는 JSON 객체다.

**`ping`**

```json
{ "type": "ping" }
```

→ `{ "type": "pong" }`

**`message.send`** — 채팅 보내기

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `type` | string | 예 | `"message.send"` |
| `party_id` | UUID | 예 | |
| `client_message_id` | UUID | 예 | 앱이 생성. 재전송 판별 키 |
| `content` | string | 예 | 1~500자, 앞뒤 공백 제거 후 비어 있으면 안 됨 |

```json
{
  "type": "message.send",
  "party_id": "0b6f5d6e-2c1a-4e55-9f0b-6f3f3d0a9c11",
  "client_message_id": "f3b1c5a0-1d2e-4f3a-8b9c-0d1e2f3a4b5c",
  "content": "정문 앞에 있어요"
}
```

`type` 이 `ping` 도 `message.send` 도 아니면 `INVALID_EVENT` 오류가 돌아온다.

### 서버 → 클라이언트

| type | 받는 사람 | 페이로드 |
|---|---|---|
| `pong` | 요청자 | `{type}` |
| `message.created` | 팟의 현재 참여자 각자 | `{type, party_id, message: TaxiMessage, party: TaxiPartySummary}` |
| `party.updated` | 팟의 현재 참여자 각자 | `{type, party_id, party: TaxiPartyDetail}` |
| `parties.changed` | **접속 중인 모든 사용자** | `{type, party_id}` |
| `error` | 요청자 | `{type, code, message, party_id?, client_message_id?}` |

```json
{
  "type": "message.created",
  "party_id": "0b6f5d6e-2c1a-4e55-9f0b-6f3f3d0a9c11",
  "message": {
    "id": 5014, "party_id": "0b6f5d6e-2c1a-4e55-9f0b-6f3f3d0a9c11",
    "message_type": "chat", "sender_label": "방장", "is_mine": true,
    "content": "정문 앞에 있어요", "created_at": "2026-10-09T08:57:10Z",
    "client_message_id": "f3b1c5a0-1d2e-4f3a-8b9c-0d1e2f3a4b5c", "sender_blocked": false
  },
  "party": { "id": "0b6f5d6e-…", "unread_count": 0, "…": "TaxiPartySummary 전체" }
}
```

- `message.created` 의 `party` 에는 받는 사람 기준의 `unread_count` 가 들어 있어, 앱이 목록의 안 읽음 배지를 다시 조회 없이 갱신한다.
- `party.updated` 는 참여자 목록까지 담긴 상세라 앱이 상세를 다시 조회하지 않는다.
- `parties.changed` 는 팟 ID만 담는다. 참여자 전용 정보가 전체에게 퍼지지 않게 하기 위함이며, 앱은 자기 필터로 목록을 다시 받는다.
- `error` 의 `party_id`·`client_message_id` 는 요청에 문자열로 들어 있었을 때만 그대로 돌려준다. 앱이 어떤 "전송 중" 말풍선이 실패했는지 찾는 데 쓴다.

**`error` 코드** (`message.send` 에 대한 응답)

| code | message | 원인 |
|---|---|---|
| `INVALID_EVENT` | 채팅 요청이 올바르지 않습니다. | 스키마 검증 실패 |
| `TERMS_REQUIRED` | 택시팟 이용약관에 동의한 뒤 이용할 수 있어요. | 약관 미동의 |
| `PARTY_NOT_FOUND` | 택시팟을 찾을 수 없습니다. | |
| `MEMBERSHIP_REQUIRED` | 참여자만 채팅을 보낼 수 있습니다. | 참여 중이 아님 |
| `CHAT_READ_ONLY` | 종료된 택시팟의 채팅은 읽기 전용입니다. | 출발 + 3시간 경과 또는 취소 |
| `MESSAGE_RATE_LIMITED` | 메시지를 너무 빠르게 보내고 있습니다. | 10초에 5건 초과 |
| `INVALID_MESSAGE` | 메시지는 1자 이상 500자 이하여야 합니다. | |

오류가 나도 연결은 유지된다.

### 재전송과 중복

같은 사용자가 같은 `client_message_id` 로 다시 보내면 메시지를 새로 만들지 않는다. 기존 메시지의 `message.created` 를 **보낸 사람에게만** 다시 주고, 다른 참여자에게 재전달하거나 푸시를 다시 보내지 않는다. DB에도 `(sender_id, client_message_id)` 유일 제약이 있다.

---

# 푸시 알림

앱을 닫은 참여자에게 FCM으로 알린다. 서버에 `FIREBASE_CREDENTIALS_B64`(서비스 계정 키의 base64)가 없으면 푸시 전체가 꺼지고 나머지 기능은 그대로 동작한다.

```mermaid
sequenceDiagram
    autonumber
    participant API as FastAPI
    participant R as Redis
    participant DB as Postgres
    participant F as FCM (HTTP v1)
    participant App as 받는 사람 앱

    Note over API: 메시지 저장·발행 후, 응답과 별개로 실행
    API->>R: SET taxi:push:message:{id} NX EX 3600
    alt 이미 있음 (다른 워커·재전송이 먼저 처리)
        Note over API: 종료
    else 선점 성공
        API->>DB: 현재 참여자 − 보낸 사람 − 행위자<br/>− (채팅이면) 보낸 사람을 차단한 사람
        API->>DB: 대상들의 taxi_push_tokens 조회
        loop 토큰마다
            API->>F: POST /v1/projects/{id}/messages:send
            alt 404 또는 UNREGISTERED
                API->>DB: 해당 토큰 삭제
            end
        end
        F--)App: 알림
    end
    App->>App: 알림 탭 → data.party_id 의 채팅방 열기
```

**알림 내용**

| 항목 | 값 |
|---|---|
| 제목 | `택시팟 · {출발 거점} → {도착 거점}` |
| 본문 (채팅) | `{보낸 사람 라벨}: {내용}` — 내용이 100자를 넘으면 잘라 `…` |
| 본문 (시스템) | 시스템 메시지 그대로 |
| `data` | `{"type": "taxi_message", "party_id": "<UUID>"}` |
| Android | 우선순위 HIGH, 채널 `taxi_party`, `tag` = 팟 ID (같은 팟 알림은 하나로 갱신) |
| iOS | 기본 소리, `thread-id` = 팟 ID (같은 팟끼리 묶임) |

앱이 포그라운드일 때는 OS 알림 대신 앱 안 배너를 띄우고, 지금 보고 있는 채팅방의 알림은 표시하지 않는다(`TaxiPushService._handleForeground`).

## PUT /api/taxi/me/push-token

이 기기의 FCM 토큰을 현재 계정에 묶는다.

- **소스**: [routers/taxi.py:480](../../routers/taxi.py) → `services/taxi_push.py` `register_token`
- **앱 호출 위치**: `TaxiRepository.registerPushToken()` — `taxi_repository.dart:262`, `TaxiPushService.sync()` (택시 화면 진입 시, 토큰 갱신 시)

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `token` | string | 예 | 1~512자 |
| `platform` | string | 예 | `android` / `ios` |

**응답 204**

**동작**: 토큰이 기본키다. 이미 있는 토큰이면 `user_id`·`platform`·`updated_at` 을 덮어쓴다. 즉 **같은 기기에서 계정을 바꾸면 토큰이 새 계정으로 옮겨간다.** 60일 동안 갱신되지 않은 토큰은 야간 작업이 지운다.

## DELETE /api/taxi/me/push-token

- **소스**: [routers/taxi.py:490](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.removePushToken()` — `taxi_repository.dart:269`, `TaxiPushService.unregister()` (알림 끄기, 로그아웃·탈퇴 전)

**요청 본문**: `{ "token": "<FCM 토큰>" }` — DELETE지만 본문이 필요하다.

**응답 204**

**동작**: 토큰이 **내 계정에 묶여 있을 때만** 지운다. 없거나 다른 계정 것이면 아무 일 없이 204.

---

# 안전 기능

## POST /api/taxi/parties/{party_id}/reports

같은 팟에 있던 사람을 신고한다. 신고당한 사람에게는 알리지 않는다.

- **소스**: [routers/taxi.py:500](../../routers/taxi.py) → `services/taxi_report.py` `create_report`
- **앱 호출 위치**: `TaxiRepository.reportMember()` — `taxi_repository.dart:214`

**요청 본문**

| 필드 | 타입 | 필수 | 검증 |
|---|---|---|---|
| `target_label` | string | 예 | `방장` 또는 `참여자 N` (1~20자) |
| `reason` | string | 예 | `no_show` (노쇼) / `abuse` (욕설·비매너) / `payment` (정산) / `other` |
| `detail` | string \| null | `other` 일 때 필수 | 최대 500자 |
| `message_id` | int \| null | 아니오 | 문제가 된 채팅 메시지 |

**응답 201**

```json
{ "id": 31, "created_at": "2026-10-09T10:02:11Z" }
```

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | |
| 403 | `NOT_PARTY_MEMBER` | 이 택시팟에 참여한 사람만 신고할 수 있어요. |
| 400 | `REPORT_WINDOW_CLOSED` | 출발 후 7일이 지나 신고할 수 없어요. |
| 400 | `REPORT_DETAIL_REQUIRED` | 기타 사유는 내용을 적어주세요. |
| 404 | `REPORT_TARGET_NOT_FOUND` | 신고할 참여자를 찾을 수 없어요. |
| 400 | `CANNOT_REPORT_SELF` | 자기 자신은 신고할 수 없어요. |
| 400 | `INVALID_REPORT_MESSAGE` | 신고할 메시지를 찾을 수 없어요. |
| 409 | `ALREADY_REPORTED` | 이미 신고한 참여자예요. |
| 429 | `REPORT_LIMIT` | 신고가 너무 많아요. 잠시 후 다시 시도해주세요. |

**규칙**

- 신고자는 그 팟에 **참여한 적이 있으면** 된다(나간 사람도 가능). 대상도 이미 나간 사람일 수 있다.
- 신고 기한: 출발(취소된 팟은 취소 시각) + 7일.
- `message_id` 는 이 팟의 **채팅** 메시지이고 **대상이 보낸 것**이어야 한다.
- 한 팟에서 같은 대상은 한 번만 신고할 수 있다.
- 신고자당 24시간에 10건까지.
- 저장 시 최근 채팅 200건(+ 지목한 메시지)을 라벨로 바꿔 `evidence` 에 넣는다. 각 메시지에 "대상이 보낸 것인지"(`is_target`)가 표시된다.

---

## POST /api/taxi/parties/{party_id}/blocks

같은 팟에 있던 사람을 차단한다. 상대에게는 알리지 않는다.

- **소스**: [routers/taxi.py:460](../../routers/taxi.py) → `services/taxi_block.py` `block_member`
- **앱 호출 위치**: `TaxiRepository.blockMember()` — `taxi_repository.dart:243`

**요청 본문**: `{ "target_label": "참여자 2" }`

**응답 201**: `TaxiBlock`

| 필드 | 타입 | 설명 |
|---|---|---|
| `id` | int | 차단 ID (해제할 때 사용) |
| `target_label` | string | 차단 당시의 라벨 |
| `departure_location` | string | 차단 당시 팟의 출발 거점 **이름** |
| `destination_location` | string | 도착 거점 이름 |
| `departure_at` | datetime | 그 팟의 출발 시각 |
| `created_at` | datetime | |

상대가 누구인지 알 수 없으므로, 차단 목록에서는 "언제 어느 팟의 누구"로 구분한다. 팟이 나중에 삭제돼도 보이도록 차단 시점의 값을 복사해 둔다.

**에러**

| 상태 | code | message |
|---|---|---|
| 404 | `PARTY_NOT_FOUND` | |
| 403 | `NOT_PARTY_MEMBER` | 이 택시팟에 참여한 사람만 차단할 수 있어요. |
| 404 | `BLOCK_TARGET_NOT_FOUND` | 차단할 참여자를 찾을 수 없어요. |
| 400 | `CANNOT_BLOCK_SELF` | 자기 자신은 차단할 수 없어요. |
| 409 | `BLOCK_LIMIT` | 차단은 100명까지 할 수 있어요. 차단 목록에서 정리해주세요. |

이미 차단한 사람이면 기존 차단을 201로 돌려준다.

**차단의 효과**

| 범위 | 효과 | 방향 |
|---|---|---|
| 팟 검색 목록 | 상대가 참여 중인 팟이 보이지 않음 | **양방향** |
| 참여 | 상대가 있는 팟에 참여 불가 (`PARTY_NOT_JOINABLE`) | **양방향** |
| 채팅 표시 | 상대 메시지에 `sender_blocked: true`, 참여자 목록에 `is_blocked: true` | 차단한 쪽만 |
| 푸시 | 상대의 채팅 알림을 받지 않음 | 차단한 쪽만 |

이미 같은 팟에 있는 상태에서 차단하면 팟에서 내보내지는 않는다.

---

## GET /api/taxi/me/blocks

- **소스**: [routers/taxi.py:437](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.getBlocks()` — `taxi_repository.dart:252`

**응답 200**: `TaxiBlock[]` — 최근 차단 순

---

## DELETE /api/taxi/me/blocks/{block_id}

- **소스**: [routers/taxi.py:447](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.unblock()` — `taxi_repository.dart:259`

**응답 204**

**에러**: 404 `BLOCK_NOT_FOUND` — 차단 기록을 찾을 수 없어요. (없거나 내 것이 아님)

---

## GET /api/taxi/me/restriction

내 제재·약관 상태.

- **소스**: [routers/taxi.py:390](../../routers/taxi.py) → `_restriction`
- **앱 호출 위치**: `TaxiRepository.getRestriction()` — `taxi_repository.dart:231`

**응답 200**: [TaxiRestriction](#taxirestriction)

```json
{
  "user_key": "a3f09c",
  "suspension": {
    "id": 12, "level": "suspend_3d", "reason": "약속 시간에 나타나지 않았습니다.",
    "starts_at": "2026-10-09T05:00:00Z", "ends_at": "2026-10-12T05:00:00Z"
  },
  "notice": {
    "id": 12, "level": "suspend_3d", "reason": "약속 시간에 나타나지 않았습니다.",
    "starts_at": "2026-10-09T05:00:00Z", "ends_at": "2026-10-12T05:00:00Z"
  },
  "terms_required": false
}
```

**부수효과 — 탈퇴 전 정지 이어받기**: 정지 중에 탈퇴했다가 같은 이메일로 다시 가입한 사용자라면, 이 조회 시점에 보관돼 있던 남은 정지(`taxi_sanction_holds`)를 새 계정의 제재로 옮긴다. 보류 행이 하나도 없으면 이메일 조회 없이 바로 끝난다. 생성·참여 시의 정지 검사에서도 같은 처리가 일어난다.

---

## POST /api/taxi/me/sanctions/{sanction_id}/ack

제재 안내를 확인했다고 표시한다. 이후 `restriction.notice` 에 다시 나오지 않는다.

- **소스**: [routers/taxi.py:400](../../routers/taxi.py)
- **앱 호출 위치**: `TaxiRepository.acknowledgeSanction()` — `taxi_repository.dart:235`

**응답 204**

**에러**: 404 `SANCTION_NOT_FOUND` — 제재 내역을 찾을 수 없어요. (없거나 내 것이 아님)

확인해도 정지 자체는 그대로다(`suspension` 은 계속 내려온다). 이미 확인한 제재를 다시 호출해도 204.

---

## PUT /api/taxi/me/terms

택시팟 이용약관에 동의한다.

- **소스**: [routers/taxi.py:413](../../routers/taxi.py) → `services/taxi_terms.py` `agree_terms`
- **앱 호출 위치**: `TaxiRepository.agreeTerms()` — `taxi_repository.dart:239`

**요청 본문**: `{ "version": 1 }` (1 이상의 정수)

**응답 204**

**에러**

| 상태 | code | message |
|---|---|---|
| 409 | `TERMS_OUTDATED` | 약관이 바뀌었어요. 앱을 업데이트한 뒤 다시 동의해주세요. |

**동작**: 서버의 `TAXI_TERMS_VERSION`(현재 1)과 **정확히 같은 버전**만 받는다. 앱에도 같은 상수(`taxiTermsVersion`, `taxi_repository.dart:17`)가 있어 둘을 함께 올려야 한다. 서버만 올리면 구버전 앱은 `TERMS_OUTDATED` 를 받고, 모든 사용자의 `terms_required` 가 다시 `true` 가 된다.

동의가 없으면 팟 생성·참여·채팅 전송이 `TERMS_REQUIRED` 로 막힌다. 조회는 가능하다.
