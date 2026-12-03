# 비행기록 서비스(flightlog) 작업 명세

PX4 비행기록(`.ulg`)을 그룹웨어 안에서 올리고, 클라우드에 보관하고, 분석 화면으로 여는 기능의
작업 명세다. `.claude/agents/flightlog-*.md` 에이전트가 이 문서를 기준으로 일한다.
조사 내용과 배경은 사람이 읽는 문서에 있다: https://claude.ai/artifact/B1JYDUHRBsfac42mc9RfCP

## 구성

| 요소 | 역할 | 상태 |
| --- | --- | --- |
| 그룹웨어 | 로그인, "비행기록" 메뉴 | Skyed Groupware. 연동 방식은 담당자 확인 대기 (2단계 참고) |
| 비행기록 서비스 | 업로드, 저장, 요약 추출, 목록 API | 신규 개발 (이 명세의 대상) |
| 원본 저장소 | `.ulg` 원본 보관 | 회사 클라우드 `cloud.skyed.net`. 대표 승인 대기, 연결 방식 미확인 (아래 "원본 저장 위치") |
| Flight Review | 상세 그래프 화면 | 오픈소스 그대로 사용 (BSD-3-Clause), 내부망 컨테이너 |
| 인증 프록시 | 로그인 확인 후 Flight Review로 전달 | Flight Review를 붙일 때 개발 |

코드 위치: 이 저장소의 `flightlog/` (그룹웨어 저장소가 정해지면 옮긴다).
`ccrp_sim/`, `ccrp_team/` 은 다른 프로젝트이므로 건드리지 않는다.

## 기술 선택

- Python 3.11 이상, FastAPI, pyulog >= 1.4, SQLAlchemy.
- DB: 개발·테스트는 SQLite, 운영은 PostgreSQL. 둘 다에서 도는 SQL만 쓴다.
- 저장소 접근은 `Storage` 인터페이스 하나로 감싼다. 구현 두 개: 로컬 폴더, S3 호환(boto3).
- 테스트: pytest. 샘플 로그는 pyulog 저장소의 `test/*.ulg` 6종을 `flightlog/tests/data/` 에 둔다.

## 단계와 완료 기준

### 1단계: 비행기록 서비스 핵심

- `POST /api/logs` : multipart 업로드. 파일 필드명 `file`, 선택 필드 `pilot`, `project`, `purpose`, `note`.
- `GET /api/logs` : 목록. 기체 UUID, 기간, 조종자, 프로젝트로 걸러 내기. 페이지 나눔.
- `GET /api/logs/{id}` : 메타데이터와 요약.
- `GET /api/logs/{id}/file` : 원본 내려받기.
- 저장 경로: `ulog/{YYYY}/{MM}/{vehicle_uuid}/{log_id}.ulg`.
- 요약 추출 (pyulog): 기체 UUID, 하드웨어, 펌웨어 버전, 시작 시각, 비행 시간, 비행 모드별 시간,
  최대 고도·속도, 배터리 최저 전압, 경고·failsafe 메시지, 드롭아웃 횟수와 합계 시간.
  로그에 해당 토픽이 없으면 그 항목은 `null` 로 둔다. 오류로 처리하지 않는다.

완료 기준:

1. 샘플 로그 6종이 모두 업로드되고 요약이 나온다.
2. 같은 파일(SHA-256 동일)을 다시 올리면 새로 저장하지 않고 기존 `log_id` 를 돌려준다 (HTTP 200).
3. ULog가 아닌 파일, 0바이트 파일은 HTTP 400. 중간에 잘린 로그는 받아들이고 `truncated: true` 로 표시한다.
4. 크기 제한 초과는 HTTP 413. 기본 제한 300 MB, 설정으로 바꿀 수 있다.
5. 업로드 파일명은 저장 경로에 쓰지 않는다 (경로 조작 방지).
6. `pytest` 전체 통과.

#### 검증·검토를 거치며 정한 동작

1단계 구현 뒤 독립 검증과 보안 검토에서 나온 문제를 고치면서 아래 동작을 추가했다.
위 완료 기준은 그대로이고, 기준이 정하지 않았던 부분을 채운 것이다.

- 응답 필드 `summary_status`: `ok` / `timeout` / `failed`.
  - `timeout`: 요약 추출이 시간 제한 `2 + 0.1 × 크기(MB)` 초를 넘었다.
  - `failed`: 추출 중 오류가 났다 (손상되거나 조작된 로그, 메모리 상한 초과).
  - 둘 다 원본은 저장하고 201로 받으며 `truncated: true` 다. 사고 직후의 손상된 로그를 버리지 않기 위해서다.
  - 이때도 머리에서 읽히는 기체 UUID, 하드웨어, 펌웨어 버전은 채운다.
- 같은 파일을 다시 올렸을 때 기존 기록이 `ok` 가 아니면 요약을 다시 뽑아 갱신한다.
  원본이 저장소에 없으면 다시 저장한다. 응답은 200과 같은 `log_id`.
- 요약 추출은 별도 프로세스에서 돌고 시간과 메모리(기본 768 MB)에 상한이 있다.
- 동시 업로드는 기본 32개까지 받고, 넘으면 본문을 받기 전에 HTTP 503과 `Retry-After` 를 준다.
- `messages` 는 200건까지(넘으면 앞 100건과 뒤 100건), 건당 500자다. 전체 건수는 `message_count`.
  목록 응답에는 `messages` 를 넣지 않고 상세 응답에만 넣는다.
- 로그 안의 기체 UUID가 `[A-Za-z0-9_-]{1,64}` 꼴이 아니면 응답과 DB에서도 `null` 이고 저장 경로에는 `unknown` 을 쓴다.
- 원본이 저장소에 없는 로그의 내려받기는 HTTP 404.
- `/docs`, `/redoc`, `/openapi.json` 은 끈다 (외부 CDN 스크립트를 불러오기 때문이다).
- "기간" 필터는 업로드 시각 기준이다 (`uploaded_from` 포함, `uploaded_to` 제외).
- `log_duration_s` 는 요약에 쓰는 토픽의 마지막 시각 기준이다. 모든 토픽을 읽는 pyulog `ulog_info` 와
  다를 수 있다. `sample_log_small.ulg` 는 `mission` 토픽의 메시지 1건만 1194 s 시각을 가져
  `ulog_info` 는 1174 s, 서비스는 6.5 s로 본다 (나머지 5종은 일치). Flight Review 화면의 길이와도 다를 수 있다.

환경 변수:

| 변수 | 기본값 | 뜻 |
| --- | --- | --- |
| `FLIGHTLOG_DATABASE_URL` | (필수) | DB 주소 |
| `FLIGHTLOG_STORAGE` | `local` | `local` 또는 `s3` |
| `FLIGHTLOG_LOCAL_DIR` | | 로컬 저장 폴더 |
| `FLIGHTLOG_S3_BUCKET` | | S3 버킷. 키와 엔드포인트는 boto3 표준 변수로 준다 |
| `FLIGHTLOG_MAX_UPLOAD_BYTES` | 314572800 | 업로드 크기 제한 (300 MB) |
| `FLIGHTLOG_SUMMARY_SECONDS_BASE` | 2 | 요약 시간 제한의 고정 부분 (초) |
| `FLIGHTLOG_SUMMARY_SECONDS_PER_MB` | 0.1 | 요약 시간 제한의 크기 비례 부분 (초/MB) |
| `FLIGHTLOG_SUMMARY_MEMORY_MB` | 768 | 요약 프로세스 메모리 상한 |
| `FLIGHTLOG_MAX_CONCURRENT_UPLOADS` | 32 | 동시 업로드 상한 |
| `FLIGHTLOG_MAX_SUMMARY_WORKERS` | CPU 코어 수 | 동시 요약 프로세스 상한 |
| `FLIGHTLOG_AUTH` | (필수) | `groupware` 또는 `none` |
| `FLIGHTLOG_AUTH_SESSION_URL` | | `groupware` 일 때 그룹웨어의 세션 확인 주소 |
| `FLIGHTLOG_LOGIN_URL` | | 로그인하지 않은 사람이 화면을 열면 보낼 주소 |
| `FLIGHTLOG_ALLOWED_ORIGIN` | | 올리기 요청을 받아 줄 출처 |

#### 1단계에 남은 것

- 사람·부서별 권한이 없다. 로그인한 사람은 모든 기록을 본다 (로그인 확인은 2단계에서 넣었다).
- PostgreSQL에서 돌려 본 적이 없다. DB 마이그레이션 도구가 없어 테이블 구조가 바뀌면 직접 고쳐야 한다.
- 저장소 총량 한도와 업로드 수신 시간 제한이 없다. 클라우드 사업자와 운영 정책이 정해진 뒤 정한다.
- 머리만 맞고 뒤가 쓰레기인 파일도 저장된다. 400으로 거절할지는 정하지 않았다.
- 리눅스 전용이다 (요약 프로세스의 메모리 상한과 forkserver).

### 2단계: 그룹웨어 연결

대상 그룹웨어는 Skyed Groupware (`https://www.skyed.net/groupware`)다. 사내 다른 담당자가 관리한다.

2026-12-03, 담당자의 답을 기다리지 않고 공개 주소로 확인되는 사실만으로 아래 "2단계에서 만든 것"까지 만들었다.
회사 서버에 설치할 수 있게 해 달라는 요청에 따른 것이다. 담당자의 답이 오면 가정한 부분을 고친다.

밖에서 확인한 것 (2026-12-03, 로그인하지 않은 상태로 공개 경로만 열어 봄):

- Next.js(App Router) 앱이고 `/groupware` 아래에서 돈다. 앞단 서버는 Apache다.
- 로그인 화면 문구는 "웹메일 아이디로 로그인하세요"다. `/groupware/api/auth/providers` 가
  NextAuth 형식으로 `credentials` 제공자 하나를 돌려준다.
- 하위 앱이 `/groupware/drone-inventory`, `/groupware/task-tracker` 에 있다. 각자 `_next` 정적 파일과
  `api/auth` 경로를 따로 가진다. `task-tracker` 는 자기 `/login` 으로 보낸다.
- `/groupware/flight-logs` 는 지금 404다. 비어 있는 경로다.

여기서 추정한 것 (확인 필요): 상용 제품이 아니라 자체 개발이다. 하위 앱은 각각 별도의 Next.js 앱이고
Apache가 경로별로 넘겨준다. 로그인 세션을 앱끼리 공유하는지는 밖에서 알 수 없다.

방향: 비행기록도 같은 방식으로 `/groupware/flight-logs` 하위 앱으로 붙인다.

담당자에게 확인할 것:

1. 하위 앱을 `/groupware/<이름>` 에 붙이는 방법. Apache 설정에 새 경로를 추가해 줄 수 있는가.
   Python 백엔드로 넘길 수 있는가. 웹소켓을 통과시킬 수 있는가 (Flight Review 그래프에 필요).
   요청 본문 크기 제한은 얼마인가 (업로드 300 MB).
2. 로그인 세션을 하위 앱끼리 공유하는가. 새 앱이 "이 요청은 로그인한 사용자다"를 확인하는 방법은
   무엇인가 (같은 `NEXTAUTH_SECRET` 으로 토큰 검증, 그룹웨어의 세션 확인 API 호출, 앱마다 따로 로그인 중 어느 것).
3. 웹메일 계정은 어떤 방식으로 확인하는가 (IMAP, LDAP, 웹메일 API 등).
4. 사용자의 이름, 부서, 역할 정보를 어디서 얻는가.
5. 서버에서 Docker를 쓸 수 있는가. 배포는 어떻게 하는가. 여유 메모리와 디스크는 얼마인가
   (요약 프로세스가 코어 수 × 최대 768 MB를 쓴다).
6. 기존 하위 앱은 어떤 DB를 쓰는가. 같이 써도 되는가.
7. 그룹웨어 소스 저장소를 읽을 수 있게 해 줄 수 있는가.
8. `cloud.skyed.net` 은 어떤 제품인가 (Nextcloud인가). 서비스 계정으로 파일을 넣는 방법은 무엇인가
   (WebDAV, S3 호환 주소, 서버 디스크 경로 중 어느 것). 남은 용량은 얼마인가.

#### 원본 저장 위치

2026-12-03에 정함: 원본은 회사 클라우드 `https://cloud.skyed.net` 에 둔다. 외부 클라우드 사업자는 쓰지 않는다.
월 약 10 GB(`N × T × r × D = 10 × 15 × 3 × 22 ≈ 9,900 MB`), 연 약 120 GB를 쓰는 것에 대해 대표 승인을 받는 중이다.
승인 요청 문서: https://claude.ai/artifact/YSZNvVt1xEAwmnAcz4vxC1

확인하지 못한 것: 주소 꼴(`/apps/dashboard/`)로 보아 Nextcloud로 추정하지만 접속해 보지 못했다
(작업 환경의 네트워크 허용 목록에 이 주소가 없다). Nextcloud라면 S3 호환 API가 아니라 WebDAV이므로
`Storage` 구현을 하나 더 만들어야 한다 (`save`, `open`, `exists`, `delete`). 위 8번의 답을 받은 뒤 정한다.

#### 2단계에서 만든 것

설치 방법과 확인한 범위는 `flightlog/deploy/README.md` 에 있다.

- 로그인 확인 (`flightlog/auth.py`): 요청의 NextAuth 세션 쿠키(이름에 `session-token` 이 든 것)만 골라
  그룹웨어의 `/groupware/api/auth/session` 에 넘기고, `user` 가 돌아오면 로그인한 것으로 본다.
  그룹웨어의 비밀값(`NEXTAUTH_SECRET`)이 필요 없다. 결과는 30초 기억한다.
  - 공개 주소로 확인한 근거: 그 주소가 로그인 전에 `{}` 를 준다. 쿠키는 `Path=/; Secure; SameSite=Lax` 이고
    이름이 `__Secure-next-auth.*` 다 (NextAuth v4). `Path=/` 이므로 `/groupware/flight-logs/` 에도 쿠키가 온다.
  - 로그인하지 않았으면 API는 401, 화면은 `FLIGHTLOG_LOGIN_URL` 로 303. 그룹웨어에 닿지 못하면 503 (열어 주지 않는다).
  - `FLIGHTLOG_AUTH` 에는 기본값이 없다 (`groupware` 또는 `none`). 빠뜨리면 시작하지 않는다.
  - `FLIGHTLOG_ALLOWED_ORIGIN` 은 `groupware` 일 때 필수다. `Origin` 이 다른 POST와, `Origin` 없이
    `Sec-Fetch-Site` 가 `same-origin`·`none` 이 아닌 POST를 403으로 거절한다. `SameSite=Lax` 는
    `cloud.skyed.net` 같은 형제 하위 도메인을 막지 못하기 때문이다.
  - 로그인하지 않은 쿠키도 10초 기억한다. 그룹웨어에 동시에 묻는 수는 8개까지이고 넘으면 바로 503이다.
    프록시 환경 변수를 따르지 않고, 리다이렉트를 따라가지 않는다.
  - 올린 사람(`uploaded_by`)을 그룹웨어가 알려 준 이메일(없으면 이름)로 남긴다. 응답에도 나간다.
  - 모든 응답에 `X-Content-Type-Options: nosniff`, 정적 파일이 아닌 응답에 `Cache-Control: no-store`.
- 화면 (`flightlog/static/`): 올리기, 목록(기체 UUID·조종자·프로젝트로 거르기), 상세, 원본 내려받기.
  상대 주소만 써서 어떤 경로 아래에 붙여도 돈다. 외부 자원을 불러오지 않고 CSP `default-src 'self'` 를 건다.
  서버에서 온 글자는 `textContent` 로만 넣는다.
- 설치 파일 (`flightlog/deploy/`): `install.sh`, `flightlog.service` (systemd, `127.0.0.1:8090`),
  `flightlog.env.example`, `apache-flightlog.conf` (`/groupware/flight-logs/` 를 넘긴다).
- 원본은 당분간 서버 폴더(`/var/lib/flightlog/ulog`)에 둔다. 회사 클라우드 연결은 8번의 답을 받은 뒤 한다.

가정한 것 (담당자 확인 필요): 서버가 리눅스이고 systemd를 쓴다. Apache가 `ProxyPass` 로 그룹웨어를 넘긴다.
로그인한 세션의 `user` 에 `name` 이 들어 있다. 하위 앱(`drone-inventory`, `task-tracker`)의 로그인과 무관하게
그룹웨어 본체의 세션만 본다.

시험하지 못한 것: 실제 그룹웨어 계정으로 로그인한 상태, systemd로 띄우는 것(유닛의 권한 줄이기 설정 포함),
회사 서버의 실제 Apache 설정.

보안 검토(`flightlog-reviewer`, 1회)에서 남긴 것: 파이썬 패키지 버전 잠금 파일이 없다. curl의
`Expect: 100-continue` 업로드가 일찍 거절되면 Apache가 500으로 바꾼다 (브라우저는 해당 없음).
검토 뒤에 고친 내용은 다시 검토받지 않았다.

아직 만들지 않은 것: Flight Review 연결과 그 앞의 인증 프록시, 사람·부서별 권한, 회사 클라우드 저장,
그룹웨어 메뉴의 링크 (그룹웨어 쪽 작업).

미리 정해 둔 것: Flight Review는 외부에 직접 노출하지 않는다. 업로드 후 서비스가 Flight Review의
`POST /upload` (파일 필드명 `filearg`)로 사본을 전달하고, 돌려받은 로그 주소를 DB에 저장한다.

### 3단계: 자동 점검

요약 값에 기준을 적용해 `good` / `warning` / `critical` 을 낸다. 초기 기준은 PX4 문서
"Log Analysis using Flight Review" 를 따른다 (GPS 위성 수 12 이상, 수평 정확도 1 m 미만,
재밍 지표 40 이하, 추정기 watchdog 0 유지). 기준값은 설정 파일로 뺀다.

## 지켜야 할 것

- 비행기록에는 GPS 좌표가 들어 있다. 로그 내용이나 좌표를 외부 서비스로 보내지 않는다.
- 비밀값(저장소 키, DB 비밀번호)은 환경 변수로만 받는다. 저장소에 커밋하지 않는다.
- 내려받은 Flight Review·pyulog 소스는 저장소에 복사하지 않는다. 의존성으로만 쓴다.
- 이 문서의 완료 기준을 바꿔야 하면 코드를 고치기 전에 먼저 사람에게 알린다.
