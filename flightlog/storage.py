"""`.ulg` 원본을 두는 저장소. 서비스는 `Storage` 인터페이스로만 접근한다."""

import os
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO, Protocol

import boto3
from botocore.exceptions import ClientError

from .config import Settings


class Storage(Protocol):
    def save(self, key: str, source: Path) -> None:
        """`source` 파일의 내용을 `key` 에 저장한다. `source` 는 그대로 둔다."""

    def open(self, key: str) -> BinaryIO:
        """`key` 의 내용을 읽는 스트림을 돌려준다. 없으면 `FileNotFoundError`. 닫는 것은 호출한 쪽의 몫."""

    def exists(self, key: str) -> bool:
        """`key` 가 저장되어 있는지."""

    def delete(self, key: str) -> None:
        """`key` 를 지운다. 없어도 오류가 아니다."""


class LocalStorage:
    """로컬 폴더에 `key` 를 상대 경로로 써서 저장한다. 개발·테스트용."""

    def __init__(self, root: Path):
        self._root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root) or path == self._root:
            raise ValueError(f"저장소 폴더를 벗어나는 키: {key!r}")
        return path

    def save(self, key: str, source: Path) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 같은 폴더의 임시 이름에 쓴 뒤 바꿔치기해서, 쓰다 만 파일이 key 이름으로 남지 않게 한다.
        fd, partial = tempfile.mkstemp(dir=path.parent, prefix=".partial-")
        try:
            with os.fdopen(fd, "wb") as target, open(source, "rb") as src:
                shutil.copyfileobj(src, target)
            os.replace(partial, path)
        except BaseException:
            Path(partial).unlink(missing_ok=True)
            raise

    def open(self, key: str) -> BinaryIO:
        return open(self._path(key), "rb")

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class S3Storage:
    """S3 호환 객체 저장소 (boto3). 접속 정보는 boto3 표준 환경 변수에서 읽는다."""

    def __init__(self, bucket: str):
        self._bucket = bucket
        self._client = boto3.client("s3")

    def save(self, key: str, source: Path) -> None:
        self._client.upload_file(str(source), self._bucket, key)

    def open(self, key: str) -> BinaryIO:
        try:
            return self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
        except self._client.exceptions.NoSuchKey as error:
            raise FileNotFoundError(key) from error

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as error:
            if error.response["Error"]["Code"] == "404":
                return False
            raise
        return True

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)


def build_storage(settings: Settings) -> Storage:
    if settings.storage == "s3":
        return S3Storage(settings.s3_bucket)
    return LocalStorage(settings.local_dir)
