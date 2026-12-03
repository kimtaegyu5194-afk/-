"""서비스 설정. 모두 환경 변수로 받는다.

| 환경 변수 | 뜻 | 기본값 |
| --- | --- | --- |
| `FLIGHTLOG_DATABASE_URL` | SQLAlchemy DB 주소 (SQLite 또는 PostgreSQL) | 없음 (필수) |
| `FLIGHTLOG_STORAGE` | 저장소 종류: `local` 또는 `s3` | `local` |
| `FLIGHTLOG_LOCAL_DIR` | `local` 일 때 원본을 두는 폴더 | 없음 (`local` 이면 필수) |
| `FLIGHTLOG_S3_BUCKET` | `s3` 일 때 버킷 이름 | 없음 (`s3` 이면 필수) |
| `FLIGHTLOG_MAX_UPLOAD_BYTES` | 업로드 파일 크기 제한 (바이트) | 314572800 (300 MB) |
| `FLIGHTLOG_SUMMARY_SECONDS_BASE` | 요약 추출 시간 제한 가운데 파일 크기와 무관한 부분 (초) | 2 |
| `FLIGHTLOG_SUMMARY_SECONDS_PER_MB` | 요약 추출 시간 제한 가운데 파일 1 MB마다 더하는 부분 (초) | 0.1 |

S3 접속 키, 리전, 엔드포인트는 boto3가 직접 읽는 표준 환경 변수로 준다:
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`,
`AWS_ENDPOINT_URL_S3` (MinIO 같은 S3 호환 저장소의 주소).
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_UPLOAD_BYTES = 300 * 1024 * 1024
# 온전한 로그의 요약 추출은 1 MB에 약 0.01초가 걸린다 (300 MB에 3초 안팎). 그 열 배를 허용한다.
# 손상된 구간을 건너뛰는 데는 1 MB에 0.5~4초가 걸려서 이 제한에 걸린다.
DEFAULT_SUMMARY_SECONDS_BASE = 2.0
DEFAULT_SUMMARY_SECONDS_PER_MB = 0.1


def summary_time_limit(size_bytes: int, env: Mapping[str, str] = os.environ) -> float:
    """`size_bytes` 크기의 로그에서 요약을 뽑는 데 허용하는 시간(초).

    `Settings` 에 담지 않고 쓸 때마다 환경 변수에서 읽는다. 요약 추출(`summary.summarize`)은
    서비스 설정 없이 파일 경로만 받아 따로도 쓰이기 때문이다.
    """
    base = _positive_number(env, "FLIGHTLOG_SUMMARY_SECONDS_BASE", DEFAULT_SUMMARY_SECONDS_BASE)
    per_mb = _positive_number(env, "FLIGHTLOG_SUMMARY_SECONDS_PER_MB", DEFAULT_SUMMARY_SECONDS_PER_MB)
    return base + per_mb * size_bytes / (1024 * 1024)


def _positive_number(env: Mapping[str, str], name: str, default: float) -> float:
    value = float(env.get(name, default))
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} 는 0보다 큰 수여야 한다")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str
    storage: str
    local_dir: Path | None
    s3_bucket: str | None
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES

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

        max_upload_bytes = int(env.get("FLIGHTLOG_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES))
        if max_upload_bytes <= 0:
            raise ValueError("FLIGHTLOG_MAX_UPLOAD_BYTES 는 1 이상이어야 한다")

        summary_time_limit(0, env)  # 잘못된 값이면 첫 업로드가 아니라 시작할 때 알린다

        return cls(
            database_url=database_url,
            storage=storage,
            local_dir=Path(local_dir) if local_dir else None,
            s3_bucket=s3_bucket or None,
            max_upload_bytes=max_upload_bytes,
        )
