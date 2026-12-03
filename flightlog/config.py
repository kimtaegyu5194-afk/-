"""서비스 설정. 모두 환경 변수로 받는다.

| 환경 변수 | 뜻 | 기본값 |
| --- | --- | --- |
| `FLIGHTLOG_DATABASE_URL` | SQLAlchemy DB 주소 (SQLite 또는 PostgreSQL) | 없음 (필수) |
| `FLIGHTLOG_STORAGE` | 저장소 종류: `local` 또는 `s3` | `local` |
| `FLIGHTLOG_LOCAL_DIR` | `local` 일 때 원본을 두는 폴더 | 없음 (`local` 이면 필수) |
| `FLIGHTLOG_S3_BUCKET` | `s3` 일 때 버킷 이름 | 없음 (`s3` 이면 필수) |
| `FLIGHTLOG_MAX_UPLOAD_BYTES` | 업로드 파일 크기 제한 (바이트) | 314572800 (300 MB) |
| `FLIGHTLOG_MAX_CONCURRENT_UPLOADS` | 동시에 받는 업로드 수. 넘으면 503 | 32 |
| `FLIGHTLOG_MAX_SUMMARY_WORKERS` | 동시에 도는 요약 추출 프로세스 수. 넘으면 차례를 기다린다 | CPU 코어 수 |
| `FLIGHTLOG_SUMMARY_SECONDS_BASE` | 요약 추출 시간 제한 가운데 파일 크기와 무관한 부분 (초) | 2 |
| `FLIGHTLOG_SUMMARY_SECONDS_PER_MB` | 요약 추출 시간 제한 가운데 파일 1 MB마다 더하는 부분 (초) | 0.1 |
| `FLIGHTLOG_SUMMARY_MEMORY_MB` | 요약 추출 프로세스 하나가 시작한 뒤 더 쓸 수 있는 메모리 (MB) | 768 |
| `FLIGHTLOG_AUTH` | 로그인 확인 방식: `groupware` 또는 `none` | 없음 (필수) |
| `FLIGHTLOG_AUTH_SESSION_URL` | `groupware` 일 때 그룹웨어의 세션 확인 주소 (`.../api/auth/session`) | 없음 (`groupware` 이면 필수) |
| `FLIGHTLOG_LOGIN_URL` | 로그인하지 않은 사람이 화면을 열었을 때 보낼 주소 | 없음 (401로 답한다) |
| `FLIGHTLOG_ALLOWED_ORIGIN` | 올리기 요청을 받아 줄 출처. 예: `https://www.skyed.net` | 없음 (`groupware` 이면 필수) |

`FLIGHTLOG_AUTH` 에는 기본값이 없다. 빠뜨린 채 띄워서 로그인 없이 열리는 일이 없게 하려는 것이다.

S3 접속 키, 리전, 엔드포인트는 boto3가 직접 읽는 표준 환경 변수로 준다:
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`,
`AWS_ENDPOINT_URL_S3` (MinIO 같은 S3 호환 저장소의 주소).
"""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MAX_UPLOAD_BYTES = 300 * 1024 * 1024
# 업로드 하나는 스레드 하나와 임시 파일 하나(최대 업로드 크기)를 쥔다. 32개면 임시 파일이 많아야 9.6 GB다.
DEFAULT_MAX_CONCURRENT_UPLOADS = 32
# 추출 프로세스는 코어 하나를 다 쓴다. 코어 수보다 많이 띄워도 빨라지지 않는다.
DEFAULT_MAX_SUMMARY_WORKERS = os.cpu_count() or 1
# 온전한 로그의 요약 추출은 1 MB에 약 0.01초가 걸린다 (300 MB에 3초 안팎). 그 열 배를 허용한다.
# 손상된 구간을 건너뛰는 데는 1 MB에 0.5~4초가 걸려서 이 제한에 걸린다.
DEFAULT_SUMMARY_SECONDS_BASE = 2.0
DEFAULT_SUMMARY_SECONDS_PER_MB = 0.1
# 기다릴 수 있는 가장 긴 시간(약 24.8일)보다 한참 짧게, 계산된 제한이 넘지 못하는 값.
MAX_SUMMARY_SECONDS = 24 * 60 * 60
# 요약에 쓰는 토픽만으로 채운 300 MB 로그(전부 메모리에 올라간다)가 360 MB를 더 쓴다. 그 두 배 남짓.
DEFAULT_SUMMARY_MEMORY_MB = 768


def summary_time_limit(size_bytes: int, env: Mapping[str, str] = os.environ) -> float:
    """`size_bytes` 크기의 로그에서 요약을 뽑는 데 허용하는 시간(초). 하루를 넘지 않는다.

    `Settings` 에 담지 않고 쓸 때마다 환경 변수에서 읽는다. 요약 추출(`summary.summarize`)은
    서비스 설정 없이 파일 경로만 받아 따로도 쓰이기 때문이다. `summary_memory_limit` 도 같다.
    """
    base = _positive_number(env, "FLIGHTLOG_SUMMARY_SECONDS_BASE", DEFAULT_SUMMARY_SECONDS_BASE)
    per_mb = _positive_number(env, "FLIGHTLOG_SUMMARY_SECONDS_PER_MB", DEFAULT_SUMMARY_SECONDS_PER_MB)
    return min(base + per_mb * size_bytes / (1024 * 1024), MAX_SUMMARY_SECONDS)


def summary_memory_limit(env: Mapping[str, str] = os.environ) -> int:
    """요약 추출 프로세스 하나가 시작한 뒤 더 쓸 수 있는 메모리(바이트)."""
    megabytes = _positive_number(env, "FLIGHTLOG_SUMMARY_MEMORY_MB", DEFAULT_SUMMARY_MEMORY_MB)
    return int(megabytes * 1024 * 1024)


def _positive_number(env: Mapping[str, str], name: str, default: float) -> float:
    value = float(env.get(name, default))
    if not 0 < value < math.inf:
        raise ValueError(f"{name} 는 0보다 큰 수여야 한다")
    return value


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    value = int(env.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} 는 1 이상이어야 한다")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)  # 비밀번호가 들어 있을 수 있어 repr에 내지 않는다
    storage: str
    local_dir: Path | None
    s3_bucket: str | None
    auth: str  # 기본값을 두지 않는다. 직접 만들 때도 로그인 확인 여부를 적어야 한다
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    max_concurrent_uploads: int = DEFAULT_MAX_CONCURRENT_UPLOADS
    max_summary_workers: int = DEFAULT_MAX_SUMMARY_WORKERS
    auth_session_url: str | None = None
    login_url: str | None = None
    allowed_origin: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        database_url = env.get("FLIGHTLOG_DATABASE_URL")
        if not database_url:
            raise ValueError("FLIGHTLOG_DATABASE_URL 이 필요하다")

        storage = env.get("FLIGHTLOG_STORAGE", "local")
        local_dir = env.get("FLIGHTLOG_LOCAL_DIR")
        s3_bucket = env.get("FLIGHTLOG_S3_BUCKET")
        if storage == "local":
            if not local_dir:
                raise ValueError("FLIGHTLOG_STORAGE=local 이면 FLIGHTLOG_LOCAL_DIR 이 필요하다")
        elif storage == "s3":
            if not s3_bucket:
                raise ValueError("FLIGHTLOG_STORAGE=s3 이면 FLIGHTLOG_S3_BUCKET 이 필요하다")
        else:
            raise ValueError(f"FLIGHTLOG_STORAGE 는 local 또는 s3 여야 한다: {storage!r}")

        auth = env.get("FLIGHTLOG_AUTH")
        auth_session_url = env.get("FLIGHTLOG_AUTH_SESSION_URL") or None
        allowed_origin = (env.get("FLIGHTLOG_ALLOWED_ORIGIN") or "").rstrip("/") or None
        if auth == "groupware":
            if not auth_session_url:
                raise ValueError("FLIGHTLOG_AUTH=groupware 이면 FLIGHTLOG_AUTH_SESSION_URL 이 필요하다")
            if not auth_session_url.startswith(("http://", "https://")):
                raise ValueError("FLIGHTLOG_AUTH_SESSION_URL 은 http:// 또는 https:// 로 시작해야 한다")
            # 쿠키로 로그인을 확인하므로, 같은 회사의 다른 사이트(예: cloud.skyed.net)가 사용자의 브라우저로
            # 올리기 요청을 보내지 못하게 출처를 반드시 정한다.
            if not allowed_origin:
                raise ValueError("FLIGHTLOG_AUTH=groupware 이면 FLIGHTLOG_ALLOWED_ORIGIN 이 필요하다")
        elif auth != "none":
            raise ValueError(f"FLIGHTLOG_AUTH 를 groupware 또는 none 으로 정해야 한다: {auth!r}")

        # 잘못된 값이면 첫 업로드가 아니라 시작할 때 알린다
        summary_time_limit(0, env)
        summary_memory_limit(env)

        return cls(
            database_url=database_url,
            storage=storage,
            local_dir=Path(local_dir) if local_dir else None,
            s3_bucket=s3_bucket or None,
            max_upload_bytes=_positive_int(env, "FLIGHTLOG_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES),
            max_concurrent_uploads=_positive_int(
                env, "FLIGHTLOG_MAX_CONCURRENT_UPLOADS", DEFAULT_MAX_CONCURRENT_UPLOADS
            ),
            max_summary_workers=_positive_int(env, "FLIGHTLOG_MAX_SUMMARY_WORKERS", DEFAULT_MAX_SUMMARY_WORKERS),
            auth=auth,
            auth_session_url=auth_session_url,
            login_url=env.get("FLIGHTLOG_LOGIN_URL") or None,
            allowed_origin=allowed_origin,
        )
