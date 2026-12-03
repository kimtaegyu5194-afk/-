"""환경 변수로 받는 서비스 설정."""

from pathlib import Path

import pytest

from flightlog.config import Settings


def test_default_limit_is_300_mb(tmp_path):
    settings = Settings.from_env(
        {"FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_LOCAL_DIR": str(tmp_path)}
    )

    assert settings.max_upload_bytes == 300 * 1024 * 1024
    assert settings.storage == "local"
    assert settings.local_dir == Path(tmp_path)
    assert settings.database_url == "sqlite:///x.db"


def test_limit_configurable_by_env(tmp_path):
    settings = Settings.from_env(
        {
            "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_LOCAL_DIR": str(tmp_path),
            "FLIGHTLOG_MAX_UPLOAD_BYTES": "1048576",
        }
    )

    assert settings.max_upload_bytes == 1048576


def test_s3_settings_from_env():
    settings = Settings.from_env(
        {
            "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_STORAGE": "s3",
            "FLIGHTLOG_S3_BUCKET": "flightlogs",
        }
    )

    assert settings.storage == "s3"
    assert settings.s3_bucket == "flightlogs"


@pytest.mark.parametrize(
    "env",
    [
        {"FLIGHTLOG_LOCAL_DIR": "/tmp/x"},  # DB 주소 없음
        {"FLIGHTLOG_DATABASE_URL": "sqlite:///x.db"},  # 로컬 폴더 없음
        {"FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_STORAGE": "s3"},  # 버킷 없음
        {"FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_STORAGE": "ftp"},
        {
            "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_LOCAL_DIR": "/tmp/x",
            "FLIGHTLOG_MAX_UPLOAD_BYTES": "많이",
        },
        {
            "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_LOCAL_DIR": "/tmp/x",
            "FLIGHTLOG_MAX_UPLOAD_BYTES": "0",
        },
    ],
)
def test_invalid_env_is_rejected(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)
