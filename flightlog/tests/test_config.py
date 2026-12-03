"""환경 변수로 받는 서비스 설정."""

import os
import re
from pathlib import Path

import pytest

from flightlog.config import MAX_SUMMARY_SECONDS, Settings, summary_memory_limit, summary_time_limit

REQUIRED = {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_LOCAL_DIR": "/tmp/x"}


def test_default_limit_is_300_mb(tmp_path):
    settings = Settings.from_env(
        {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_LOCAL_DIR": str(tmp_path)}
    )

    assert settings.max_upload_bytes == 300 * 1024 * 1024
    assert settings.storage == "local"
    assert settings.local_dir == Path(tmp_path)
    assert settings.database_url == "sqlite:///x.db"


def test_limit_configurable_by_env(tmp_path):
    settings = Settings.from_env(
        {
            "FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_LOCAL_DIR": str(tmp_path),
            "FLIGHTLOG_MAX_UPLOAD_BYTES": "1048576",
        }
    )

    assert settings.max_upload_bytes == 1048576


def test_s3_settings_from_env():
    settings = Settings.from_env(
        {
            "FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_STORAGE": "s3",
            "FLIGHTLOG_S3_BUCKET": "flightlogs",
        }
    )

    assert settings.storage == "s3"
    assert settings.s3_bucket == "flightlogs"


@pytest.mark.parametrize(
    "env",
    [
        {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_LOCAL_DIR": "/tmp/x"},  # DB 주소 없음
        {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db"},  # 로컬 폴더 없음
        {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_STORAGE": "s3"},  # 버킷 없음
        {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_STORAGE": "ftp"},
        {
            "FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_LOCAL_DIR": "/tmp/x",
            "FLIGHTLOG_MAX_UPLOAD_BYTES": "많이",
        },
        {
            "FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db",
            "FLIGHTLOG_LOCAL_DIR": "/tmp/x",
            "FLIGHTLOG_MAX_UPLOAD_BYTES": "0",
        },
    ],
)
def test_invalid_env_is_rejected(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)


def test_summary_time_limit_defaults_to_2_seconds_plus_a_tenth_per_mb():
    assert summary_time_limit(0, {}) == pytest.approx(2.0)
    assert summary_time_limit(4 * 1024 * 1024, {}) == pytest.approx(2.4)
    assert summary_time_limit(300 * 1024 * 1024, {}) == pytest.approx(32.0)


def test_summary_time_limit_configurable_by_env():
    env = {"FLIGHTLOG_SUMMARY_SECONDS_BASE": "5", "FLIGHTLOG_SUMMARY_SECONDS_PER_MB": "0.5"}

    assert summary_time_limit(10 * 1024 * 1024, env) == pytest.approx(10.0)


@pytest.mark.parametrize("name", ["FLIGHTLOG_SUMMARY_SECONDS_BASE", "FLIGHTLOG_SUMMARY_SECONDS_PER_MB"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "길게"])
def test_invalid_summary_time_limit_is_rejected_at_startup(tmp_path, name, value):
    env = {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_LOCAL_DIR": str(tmp_path), name: value}

    with pytest.raises(ValueError):
        Settings.from_env(env)


@pytest.mark.parametrize("name", ["FLIGHTLOG_SUMMARY_SECONDS_BASE", "FLIGHTLOG_SUMMARY_SECONDS_PER_MB"])
def test_summary_time_limit_never_exceeds_a_day(name):
    """아주 큰 값을 줘도 기다릴 수 있는 시간(프로세스 대기 함수의 한계는 약 24.8일)을 넘지 않는다."""
    limit = summary_time_limit(300 * 1024 * 1024, {name: "1e7"})

    assert limit == MAX_SUMMARY_SECONDS == 24 * 60 * 60
    Settings.from_env({**REQUIRED, name: "1e7"})


def test_summary_memory_limit_defaults_to_768_mb_and_is_configurable():
    assert summary_memory_limit({}) == 768 * 1024 * 1024
    assert summary_memory_limit({"FLIGHTLOG_SUMMARY_MEMORY_MB": "100.5"}) == int(100.5 * 1024 * 1024)


def test_concurrency_limits_default_and_are_configurable():
    defaults = Settings.from_env(REQUIRED)
    assert defaults.max_concurrent_uploads == 32
    assert defaults.max_summary_workers == os.cpu_count()

    settings = Settings.from_env(
        {**REQUIRED, "FLIGHTLOG_MAX_CONCURRENT_UPLOADS": "5", "FLIGHTLOG_MAX_SUMMARY_WORKERS": "3"}
    )
    assert (settings.max_concurrent_uploads, settings.max_summary_workers) == (5, 3)


@pytest.mark.parametrize(
    "name", ["FLIGHTLOG_MAX_CONCURRENT_UPLOADS", "FLIGHTLOG_MAX_SUMMARY_WORKERS", "FLIGHTLOG_SUMMARY_MEMORY_MB"]
)
@pytest.mark.parametrize("value", ["0", "-1", "nan", "많이"])
def test_invalid_resource_limit_is_rejected_at_startup(name, value):
    with pytest.raises(ValueError):
        Settings.from_env({**REQUIRED, name: value})


def test_database_url_is_not_shown_when_settings_are_printed():
    settings = Settings.from_env({**REQUIRED, "FLIGHTLOG_DATABASE_URL": "postgresql://flightlog:hunter2@db/flightlog"})

    assert "hunter2" not in repr(settings)
    assert "hunter2" not in str(settings)
    assert settings.database_url == "postgresql://flightlog:hunter2@db/flightlog"


@pytest.mark.parametrize("name", ["requirements.txt", "requirements-dev.txt"])
def test_every_requirement_has_an_upper_bound(name):
    lines = (Path(__file__).parents[1] / name).read_text().splitlines()
    requirements = [line for line in lines if line and not line.startswith(("#", "-r"))]

    assert requirements
    assert [line for line in requirements if not re.search(r">=[\d.]+,<\d+$", line)] == []
