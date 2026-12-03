"""테스트 공통 준비물."""

import multiprocessing.util
import socket
import tempfile
from pathlib import Path

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from flightlog.app import create_app
from flightlog.config import DEFAULT_MAX_UPLOAD_BYTES, Settings

DATA_DIR = Path(__file__).parent / "data"

SAMPLE_NAMES = [
    "sample.ulg",
    "sample_appended.ulg",
    "sample_appended_multiple.ulg",
    "sample_log_small.ulg",
    "sample_logging_tagged_and_default_params.ulg",
    "sample_px4_events.ulg",
]


def sample_path(name: str) -> Path:
    return DATA_DIR / name


def sample_bytes(name: str) -> bytes:
    return sample_path(name).read_bytes()


@pytest.fixture(autouse=True)
def multiprocessing_temp_dir():
    """multiprocessing이 쓰는 임시 폴더(요약 추출 프로세스를 띄우는 소켓이 놓인다)를 미리 만든다.

    처음 쓸 때 `tempfile.tempdir` 아래에 생기므로, 그대로 두면 `upload_tmp_dir` 로 바꿔 둔 폴더에
    생겨서 "업로드 임시 파일이 남지 않았다"는 확인을 흐린다. 서비스를 내리는 테스트가 이 폴더를
    지우므로 (`summary.stop_workers`) 테스트마다 확인한다.
    """
    multiprocessing.util.get_temp_dir()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """어떤 테스트도 바깥 네트워크로 나가지 못하게 막는다. 같은 기계 안의 유닉스 소켓은 둔다."""
    real_connect = socket.socket.connect

    def refuse(self, address):
        if self.family == socket.AF_UNIX:
            return real_connect(self, address)
        raise AssertionError(f"테스트가 네트워크 연결을 시도했다: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def upload_tmp_dir(tmp_path, monkeypatch) -> Path:
    """업로드 임시 파일이 생기는 폴더. 요청이 끝나면 비어 있어야 한다."""
    path = tmp_path / "upload-tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.fixture
def s3_bucket(monkeypatch) -> str:
    """moto가 흉내 내는 S3에 버킷 하나를 만든다. 실제 네트워크로 나가지 않는다."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="flightlog-test")
        yield "flightlog-test"


@pytest.fixture
def storage_dir(tmp_path) -> Path:
    return tmp_path / "objects"


@pytest.fixture
def make_settings(tmp_path, storage_dir):
    def make(**overrides) -> Settings:
        values = {
            "auth": "none",
            "storage": "local",
            "local_dir": storage_dir,
            "s3_bucket": None,
            "database_url": f"sqlite:///{tmp_path / 'flightlog.db'}",
            "max_upload_bytes": DEFAULT_MAX_UPLOAD_BYTES,
        }
        values.update(overrides)
        return Settings(**values)

    return make


@pytest.fixture
def client(make_settings, upload_tmp_dir) -> TestClient:
    return TestClient(create_app(make_settings()))


def upload(client: TestClient, content: bytes, filename: str = "log.ulg", **fields):
    """`POST /api/logs` 로 올린다. `fields` 는 pilot, project, purpose, note."""
    return client.post(
        "/api/logs",
        files={"file": (filename, content, "application/octet-stream")},
        data=fields,
    )


def stored_files(storage_dir: Path) -> list[str]:
    """로컬 저장소에 들어 있는 파일의 상대 경로 목록."""
    if not storage_dir.exists():
        return []
    return sorted(
        path.relative_to(storage_dir).as_posix()
        for path in storage_dir.rglob("*")
        if path.is_file()
    )
