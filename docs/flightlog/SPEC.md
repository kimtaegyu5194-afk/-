# 비행기록 서비스(flightlog) 작업 명세

PX4 비행기록(`.ulg`)을 그룹웨어 안에서 올리고, 클라우드에 보관하고, 분석 화면으로 여는 기능의
작업 명세다. `.claude/agents/flightlog-*.md` 에이전트가 이 문서를 기준으로 일한다.
조사 내용과 배경은 사람이 읽는 문서에 있다: https://claude.ai/artifact/B1JYDUHRBsfac42mc9RfCP

## 구성

| 요소 | 역할 | 상태 |
| --- | --- | --- |
| 그룹웨어 | 로그인, "비행기록" 메뉴 | 기존 시스템. 종류·연동 방식 미정 |
| 비행기록 서비스 | 업로드, 저장, 요약 추출, 목록 API | 신규 개발 (이 명세의 대상) |
| 객체 저장소 | `.ulg` 원본 보관 (S3 호환 API) | 사업자 미정. 개발·테스트는 MinIO 또는 로컬 폴더 |
| Flight Review | 상세 그래프 화면 | 오픈소스 그대로 사용 (BSD-3-Clause), 내부망 컨테이너 |
| 인증 프록시 | 로그인 확인 후 Flight Review로 전달 | 2단계에서 개발 |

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

### 2단계: 그룹웨어 연결

그룹웨어 종류가 정해진 뒤 명세를 채운다. 정해질 때까지 착수하지 않는다.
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
