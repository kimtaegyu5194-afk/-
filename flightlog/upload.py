"""`POST /api/logs` 의 multipart 본문을 스트리밍으로 받는다.

파일 부분은 메모리에 모으지 않고 받는 대로 임시 파일에 쓰면서 SHA-256을 계산한다.
크기 제한을 넘으면 나머지를 받지 않고 바로 413으로 끊는다.
"""

import hashlib
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException, Request
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header

FILE_FIELD = "file"
TEXT_FIELDS = ("pilot", "project", "purpose", "note")
MAX_TEXT_FIELD_BYTES = 16 * 1024
MAX_FILENAME_CHARS = 255
# 본문에서 파일이 아닌 것(경계선, 헤더, 글자 필드)에 허용하는 크기.
FORM_OVERHEAD_BYTES = 1024 * 1024
# 부분 하나에 붙는 헤더의 개수와 한 줄의 길이. 필요한 것은 Content-Disposition 과 Content-Type 둘이고,
# 가장 긴 것은 255자 파일명을 퍼센트 인코딩한 Content-Disposition (2.3 KB 남짓)이다.
MAX_PART_HEADERS = 8
MAX_PART_HEADER_BYTES = 4096


@dataclass
class ReceivedUpload:
    path: Path  # 임시 파일. 다 쓰고 지우는 것은 받은 쪽의 몫.
    size: int
    sha256: str
    filename: str | None  # 올린 사람이 붙인 이름. 표시용이며 경로에는 쓰지 않는다.
    fields: dict[str, str | None]


class _FormReceiver:
    """multipart 파서가 부르는 콜백. `file` 부분은 파일에 쓰고 글자 필드는 모은다."""

    def __init__(self, target: BinaryIO, max_file_bytes: int):
        self.file_seen = False
        self.finished = False
        self.size = 0
        self.digest = hashlib.sha256()
        self.filename: bytes | None = None
        self.texts: dict[str, bytearray] = {}
        self._target = target
        self._max_file_bytes = max_file_bytes
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._disposition: bytes | None = None
        self._current: str | None = None  # 지금 받는 부분의 필드 이름. 받지 않는 필드면 None.

    def callbacks(self) -> dict:
        return {
            "on_part_begin": self._on_part_begin,
            "on_header_field": self._on_header_field,
            "on_header_value": self._on_header_value,
            "on_header_end": self._on_header_end,
            "on_headers_finished": self._on_headers_finished,
            "on_part_data": self._on_part_data,
            "on_end": self._on_end,
        }

    def _on_part_begin(self) -> None:
        self._disposition = None
        self._current = None

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name += data[start:end]

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def _on_header_end(self) -> None:
        if bytes(self._header_name).lower() == b"content-disposition":
            self._disposition = bytes(self._header_value)
        self._header_name.clear()
        self._header_value.clear()

    def _on_headers_finished(self) -> None:
        _, options = parse_options_header(self._disposition)
        name = options.get(b"name", b"").decode("utf-8", errors="replace")
        if name == FILE_FIELD:
            if self.file_seen:
                raise HTTPException(400, "file 필드는 하나만 보낼 수 있다")
            self.file_seen = True
            self.filename = options.get(b"filename")
            self._current = name
        elif name in TEXT_FIELDS and name not in self.texts:
            self.texts[name] = bytearray()
            self._current = name

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current == FILE_FIELD:
            self.size += end - start
            if self.size > self._max_file_bytes:
                raise HTTPException(413, f"파일이 크기 제한({self._max_file_bytes} 바이트)을 넘는다")
            chunk = data[start:end]
            self._target.write(chunk)
            self.digest.update(chunk)
        elif self._current is not None:
            text = self.texts[self._current]
            text += data[start:end]
            if len(text) > MAX_TEXT_FIELD_BYTES:
                raise HTTPException(400, f"{self._current} 필드가 너무 길다")

    def _on_end(self) -> None:
        self.finished = True


async def receive_upload(
    request: Request, max_file_bytes: int, run_blocking: Callable[..., Awaitable]
) -> ReceivedUpload:
    """요청 본문을 받아 임시 파일로 만든다. 잘못된 요청은 `HTTPException` (400, 413).

    파일에 쓰는 일은 `run_blocking(함수, 인자)` 로 넘겨서 이벤트 루프를 붙잡지 않는다.
    """
    content_type, params = parse_options_header(request.headers.get("content-type"))
    boundary = params.get(b"boundary")
    if content_type != b"multipart/form-data" or not boundary:
        raise HTTPException(400, "multipart/form-data 로 올려야 한다")

    max_body_bytes = max_file_bytes + FORM_OVERHEAD_BYTES
    too_large = HTTPException(413, f"파일이 크기 제한({max_file_bytes} 바이트)을 넘는다")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_body_bytes:
        raise too_large

    temp = tempfile.NamedTemporaryFile(prefix="flightlog-upload-", suffix=".ulg", delete=False)
    path = Path(temp.name)
    try:
        with temp:
            receiver = _FormReceiver(temp, max_file_bytes)
            parser = MultipartParser(
                boundary,
                receiver.callbacks(),
                max_header_count=MAX_PART_HEADERS,
                max_header_size=MAX_PART_HEADER_BYTES,
            )
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > max_body_bytes:
                    raise too_large
                try:
                    await run_blocking(parser.write, chunk)
                except FormParserError as error:
                    raise HTTPException(400, f"multipart 본문을 해석할 수 없다: {error}") from error
        if not receiver.finished:
            raise HTTPException(400, "multipart 본문이 끝나지 않았다")
        if not receiver.file_seen:
            raise HTTPException(400, "file 필드가 없다")
        return ReceivedUpload(
            path=path,
            size=receiver.size,
            sha256=receiver.digest.hexdigest(),
            filename=_filename(receiver.filename),
            fields={name: _text(name, receiver.texts.get(name)) for name in TEXT_FIELDS},
        )
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _text(name: str, raw: bytearray | None) -> str | None:
    """글자 필드 값. 비어 있으면 `None`. NUL 문자는 PostgreSQL이 받지 않으므로 뺀다."""
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HTTPException(400, f"{name} 필드가 UTF-8이 아니다") from error
    return text.replace("\x00", "").strip() or None


def _filename(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace").replace("\x00", "")
    return text[:MAX_FILENAME_CHARS] or None
