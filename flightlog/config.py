"""서비스 설정. 모두 환경 변수로 받는다.

| 환경 변수 | 뜻 | 기본값 |
| --- | --- | --- |
| `FLIGHTLOG_DATABASE_URL` | SQLAlchemy DB 주소 (SQLite 또는 PostgreSQL) | 없음 (필수) |
| `FLIGHTLOG_STORAGE` | 저장소 종류: `local` 또는 `s3` | `local` |
| `FLIGHTLOG_LOCAL_DIR` | `local` 일 때 원본을 두는 폴더 | 없음 (`local` 이면 필수) |
| `FLIGHTLOG_S3_BUCKET` | `s3` 일 때 버킷 이름 | 없음 (`s3` 이면 필수) |
| `FLIGHTLOG_MAX_UPLOAD_BYTES` | 업로드 파일 크기 제한 (바이트) | 314572800 (300 MB) |

S3 접속 키, 리전, 엔드포인트는 boto3가 직접 읽는 표준 환경 변수로 준다:
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`,
`AWS_ENDPOINT_URL_S3` (MinIO 같은 S3 호환 저장소의 주소).
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_UPLOAD_BYTES = 300 * 1024 * 1024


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

        return cls(
            database_url=database_url,
            storage=storage,
            local_dir=Path(local_dir) if local_dir else None,
            s3_bucket=s3_bucket or None,
            max_upload_bytes=max_upload_bytes,
        )
