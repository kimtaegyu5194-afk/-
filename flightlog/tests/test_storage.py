"""`Storage` 인터페이스의 두 구현: 로컬 폴더, S3 호환(boto3, moto로 대체)."""

import boto3
import pytest

from flightlog.storage import LocalStorage, S3Storage, build_storage

KEY = "ulog/2026/12/unknown/0123456789abcdef.ulg"


@pytest.fixture(params=["local", "s3"])
def storage(request, tmp_path):
    if request.param == "local":
        return LocalStorage(tmp_path / "objects")
    return S3Storage(request.getfixturevalue("s3_bucket"))


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "upload.tmp"
    path.write_bytes(b"ULog-bytes" * 1000)
    return path


def read_all(storage, key) -> bytes:
    stream = storage.open(key)
    try:
        return stream.read()
    finally:
        stream.close()


def test_save_then_open_returns_same_bytes(storage, source):
    storage.save(KEY, source)

    assert read_all(storage, KEY) == source.read_bytes()


def test_open_reads_in_chunks(storage, source):
    storage.save(KEY, source)

    stream = storage.open(KEY)
    try:
        assert stream.read(4) == b"ULog"
        assert stream.read(6) == b"-bytes"
    finally:
        stream.close()


def test_delete_removes_object(storage, source):
    storage.save(KEY, source)

    storage.delete(KEY)

    with pytest.raises(FileNotFoundError):
        read_all(storage, KEY)


def test_exists_tells_whether_the_object_is_stored(storage, source):
    assert storage.exists(KEY) is False

    storage.save(KEY, source)
    assert storage.exists(KEY) is True

    storage.delete(KEY)
    assert storage.exists(KEY) is False


def test_open_missing_object_raises(storage):
    with pytest.raises(FileNotFoundError):
        read_all(storage, KEY)


def test_local_storage_writes_under_key_path(tmp_path, source):
    root = tmp_path / "objects"

    LocalStorage(root).save(KEY, source)

    assert (root / KEY).read_bytes() == source.read_bytes()
    assert source.exists()  # 원본 임시 파일은 호출한 쪽이 지운다
    assert [p for p in root.rglob("*") if p.is_file()] == [root / KEY]


@pytest.mark.parametrize("key", ["../outside.ulg", "ulog/../../outside.ulg", "/etc/outside.ulg"])
def test_local_storage_rejects_keys_outside_root(tmp_path, source, key):
    storage = LocalStorage(tmp_path / "objects")

    with pytest.raises(ValueError):
        storage.save(key, source)
    with pytest.raises(ValueError):
        storage.open(key)

    assert not (tmp_path / "outside.ulg").exists()


def test_s3_storage_puts_object_in_bucket(s3_bucket, source):
    S3Storage(s3_bucket).save(KEY, source)

    listed = boto3.client("s3").list_objects_v2(Bucket=s3_bucket)
    assert [item["Key"] for item in listed["Contents"]] == [KEY]


def test_build_storage_local(make_settings, storage_dir):
    storage = build_storage(make_settings())

    assert isinstance(storage, LocalStorage)


def test_build_storage_s3(make_settings, s3_bucket, source):
    storage = build_storage(make_settings(storage="s3", local_dir=None, s3_bucket=s3_bucket))

    assert isinstance(storage, S3Storage)
    storage.save(KEY, source)
    assert read_all(storage, KEY) == source.read_bytes()
