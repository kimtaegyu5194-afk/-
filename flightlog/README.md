# 비행기록 서비스 (flightlog) 설치 안내

PX4 비행기록 파일(`.ulg`)을 받아 원본을 보관하고, 기체 번호·비행 시간·최대 고도 같은 요약을 뽑아
목록으로 보여 주는 서비스다. 화면(올리기, 목록, 상세)과 HTTP API가 함께 들어 있다.

**회사 서버에 설치해 그룹웨어에 붙이는 방법은 [`deploy/README.md`](deploy/README.md) 에 있다.**
이 문서는 내 컴퓨터나 시험 서버에서 로그인 없이 돌려 보는 방법이다.

## 지금 상태

- 올리기, 보관, 요약, 목록·상세 조회, 원본 내려받기와 그 화면을 만들고 검증했다. 자동 테스트 417개가 통과한다.
- 그룹웨어 로그인 확인이 들어 있다 (`FLIGHTLOG_AUTH=groupware`). 실제 그룹웨어 계정으로는 아직 시험하지 못했다.
- `FLIGHTLOG_AUTH=none` 으로 띄우면 **로그인 확인이 없다.** 주소를 아는 사람은 누구나 올리고 내려받을 수 있으므로
  서버 자신(`127.0.0.1`)에서만 열어 둔다.
- 로그인한 사람은 모든 기록을 본다. 사람이나 부서별 권한은 없다.
- 상세 그래프 화면(Flight Review) 연결은 들어 있지 않다.

## 필요한 것

- 리눅스 서버. 윈도우와 macOS에서는 돌지 않는다 (요약 프로세스의 메모리 상한이 리눅스 기능을 쓴다).
- Python 3.11 이상. 3.13에서 시험했다.
- 메모리: 요약 프로세스 하나가 최대 768 MB를 쓰고, 동시에 CPU 코어 수만큼 돈다.
- 디스크: 원본 보관 공간과, 올라오는 중인 파일을 두는 임시 폴더(`/tmp`, 파일 1개당 최대 300 MB).

## 설치

묶음을 푼 폴더(`flightlog/` 와 `docs/` 가 보이는 곳)에서 실행한다.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r flightlog/requirements.txt
```

## 실행

원본을 서버 폴더에 두고 DB는 SQLite 파일로 쓰는 가장 간단한 구성이다.

```bash
mkdir -p data/ulog
```

```bash
FLIGHTLOG_AUTH=none \
FLIGHTLOG_DATABASE_URL=sqlite:///data/flightlog.db \
FLIGHTLOG_STORAGE=local \
FLIGHTLOG_LOCAL_DIR=data/ulog \
.venv/bin/uvicorn flightlog.app:create_app --factory --host 127.0.0.1 --port 8000
```

- 테이블은 처음 실행할 때 자동으로 만들어진다.
- uvicorn 프로세스는 하나만 띄운다. `--workers` 로 여러 개 띄우는 구성은 시험하지 않았다.
- 앞단(Apache, nginx)을 거쳐 열 때는 요청 본문 크기 제한을 300 MB 이상으로 맞춘다.

## 동작 확인

브라우저로 `http://127.0.0.1:8000/` 을 열면 화면이 나온다. 명령으로는 아래처럼 한다.

들어 있는 샘플 기록을 올려 본다. 처음 올리면 HTTP 201, 같은 파일을 다시 올리면 200과 같은 `log_id` 가 온다.

```bash
curl -F file=@flightlog/tests/data/sample.ulg -F pilot=test http://127.0.0.1:8000/api/logs
```

```bash
curl http://127.0.0.1:8000/api/logs
```

원본은 `data/ulog/ulog/{연}/{월}/{기체 UUID}/{log_id}.ulg` 에 저장된다.
기록 안에 기체 UUID가 없으면 그 자리에 `unknown` 을 쓴다 (`sample.ulg` 가 그렇다).

## API

| 요청 | 하는 일 |
| --- | --- |
| `POST /api/logs` | 올리기. multipart, 파일 필드명 `file`. 선택 필드 `pilot`, `project`, `purpose`, `note` |
| `GET /api/logs` | 목록. `vehicle_uuid`, `pilot`, `project`, `uploaded_from`, `uploaded_to`, `page`, `page_size` 로 거른다 |
| `GET /api/logs/{log_id}` | 한 건의 요약과 경고 메시지 |
| `GET /api/logs/{log_id}/file` | 원본 내려받기 |
| `GET /api/me` | 로그인한 사람의 이름 (화면이 쓴다) |
| `GET /` | 화면 |

응답 코드: 201 새로 저장, 200 이미 있는 파일, 400 ULog가 아니거나 빈 파일, 413 크기 초과,
503 동시 업로드 한도 초과(`Retry-After` 뒤에 다시 올린다) 또는 그룹웨어 로그인 확인 실패, 404 없는 기록,
401 로그인 필요, 403 다른 사이트에서 보낸 올리기 요청.

응답의 `summary_status` 는 `ok`, `timeout`, `failed` 중 하나다. `ok` 가 아니어도 원본은 저장되어 있고,
같은 파일을 다시 올리면 요약을 다시 뽑는다.

## 설정 (환경 변수)

| 변수 | 기본값 | 뜻 |
| --- | --- | --- |
| `FLIGHTLOG_AUTH` | 없음 (필수) | `groupware` (그룹웨어 로그인 확인) 또는 `none` (확인 없음). 빠뜨리면 시작하지 않는다 |
| `FLIGHTLOG_AUTH_SESSION_URL` | 없음 | `groupware` 일 때 그룹웨어의 세션 확인 주소 |
| `FLIGHTLOG_LOGIN_URL` | 없음 | 로그인하지 않은 사람이 화면을 열면 보낼 주소 |
| `FLIGHTLOG_ALLOWED_ORIGIN` | 없음 | 올리기 요청을 받아 줄 출처. 예: `https://www.skyed.net`. `groupware` 이면 필수 |
| `FLIGHTLOG_DATABASE_URL` | 없음 (필수) | DB 주소. 예: `sqlite:///data/flightlog.db` |
| `FLIGHTLOG_STORAGE` | `local` | `local` (서버 폴더) 또는 `s3` (S3 호환 저장소) |
| `FLIGHTLOG_LOCAL_DIR` | 없음 | `local` 일 때 원본을 두는 폴더 |
| `FLIGHTLOG_S3_BUCKET` | 없음 | `s3` 일 때 버킷 이름 |
| `FLIGHTLOG_MAX_UPLOAD_BYTES` | 314572800 | 파일 1개 크기 제한 (300 MB) |
| `FLIGHTLOG_MAX_CONCURRENT_UPLOADS` | 32 | 동시에 받는 업로드 수 |
| `FLIGHTLOG_MAX_SUMMARY_WORKERS` | CPU 코어 수 | 동시에 도는 요약 프로세스 수 |
| `FLIGHTLOG_SUMMARY_SECONDS_BASE` | 2 | 요약 시간 제한 `t = 2 + 0.1 × 크기(MB)` 초의 고정 부분 |
| `FLIGHTLOG_SUMMARY_SECONDS_PER_MB` | 0.1 | 위 식의 크기 비례 부분 |
| `FLIGHTLOG_SUMMARY_MEMORY_MB` | 768 | 요약 프로세스 하나의 메모리 상한 |

`s3` 일 때 접속 키와 주소는 boto3 표준 변수로 준다: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_DEFAULT_REGION`, `AWS_ENDPOINT_URL_S3`. 키는 파일에 적어 두지 말고 환경 변수로만 준다.

## 테스트

```bash
.venv/bin/pip install -r flightlog/requirements-dev.txt
```

```bash
.venv/bin/pytest flightlog
```

1분쯤 걸린다. 네트워크와 외부 저장소 없이 돈다 (S3는 흉내 낸 것으로 시험한다).

## 시험하지 않은 것

- PostgreSQL. SQLite에서만 돌려 보았다. 테이블 구조를 바꾸는 도구(마이그레이션)도 없다.
- 실제 S3 호환 저장소. 흉내 낸 S3로만 시험했다. Nextcloud(WebDAV) 저장은 아직 만들지 않았다.
- 회사 기체의 실제 비행기록. pyulog 저장소의 공개 샘플 6종으로만 시험했다.
- 저장소 총량 한도와 업로드 수신 시간 제한은 없다.

## 들어 있는 것

| 경로 | 내용 |
| --- | --- |
| `flightlog/app.py` | API와 등록 흐름 |
| `flightlog/auth.py` | 그룹웨어 로그인 확인 |
| `flightlog/static/` | 화면 (HTML, 스크립트, 스타일). 외부 자원을 불러오지 않는다 |
| `flightlog/deploy/` | 회사 서버 설치 파일: 설치 스크립트, systemd 서비스, 설정 예시, Apache 설정, 설치 안내 |
| `flightlog/upload.py` | 올라오는 파일을 받아 임시 파일에 쓰고 SHA-256을 계산 |
| `flightlog/summary.py` | pyulog로 요약 추출 (별도 프로세스, 시간·메모리 상한) |
| `flightlog/storage.py` | 원본 저장소 (서버 폴더, S3 호환) |
| `flightlog/db.py`, `flightlog/config.py` | DB 테이블, 설정 |
| `flightlog/tests/` | 자동 테스트와 샘플 기록 6종 (pyulog 저장소에서 가져옴, BSD-3-Clause) |
| `docs/flightlog/SPEC.md` | 작업 명세. 정한 동작, 남은 일, 그룹웨어 담당자에게 확인할 질문 |
| `docs/flightlog/DEVLOG.md`, `DEVLOG-SERVER.md` | 개발 과정 기록 (1단계, 서버 설치판) |
| `.claude/agents/` | 이어서 개발할 때 쓰는 Claude Code 에이전트 정의 3개 (개발, 검증, 보안 검토) |
