"""독립 검증: 깨진 입력, 크기 경계, 실패 뒤 정리, 동시 중복 업로드, 파일명 경로 조작."""

import gzip
import random
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from flightlog import app as app_module
from flightlog import storage as storage_module
from flightlog.app import create_app

from .conftest import SAMPLE_NAMES, sample_bytes, stored_files, upload
from .verify_helpers import BARE_HEADER

REPO_ROOT = Path(__file__).resolve().parents[2]
SMALL = "sample_appended_multiple.ulg"
SMALL_UUID = "0035002B3434511732343031"
BOUNDARY = "verifyboundary7MA4YWxkTrZu0gW"


def multipart(file_content: bytes, filename: str = "log.ulg", fields_after: dict | None = None) -> tuple[bytes, str]:
    """손으로 만든 multipart 본문. 글자 필드는 파일 부분 뒤에 둔다."""
    body = (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + file_content + b"\r\n"
    for name, value in (fields_after or {}).items():
        body += (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()
    body += f"--{BOUNDARY}--\r\n".encode()
    return body, f"multipart/form-data; boundary={BOUNDARY}"


def post_file(client: TestClient, content: bytes, chunked: bool):
    """`chunked` 면 Content-Length 없이 조각내어 보낸다."""
    if not chunked:
        return upload(client, content)
    body, content_type = multipart(content)
    pieces = (body[start : start + 8192] for start in range(0, len(body), 8192))
    return client.post("/api/logs", content=pieces, headers={"Content-Type": content_type})


def assert_nothing_kept(client: TestClient, storage_dir: Path, upload_tmp_dir: Path) -> None:
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []
    assert client.get("/api/logs").json()["total"] == 0


# --- 깨진 입력 ---------------------------------------------------------------------------


def test_header_only_file_is_not_accepted_as_an_intact_log(client, upload_tmp_dir):
    """ULog 머리 16바이트만 있고 정의·데이터가 하나도 없는 파일.

    ULog가 아니라고 400으로 거절하거나, 받는다면 잘린 로그(`truncated: true`)로 표시해야 한다.
    온전한 비행기록으로 등록하면 안 된다.
    """
    response = upload(client, BARE_HEADER)

    assert response.status_code in (201, 400), response.text
    if response.status_code == 201:
        assert response.json()["truncated"] is True
    assert list(upload_tmp_dir.iterdir()) == []


GARBAGE_BODIES = {
    "text": b"this is not a ulog body, just text\n" * 300,
    "random": random.Random(20261203).randbytes(20_000),
    "zeros": b"\x00" * 20_000,
    "0xff": b"\xff" * 20_000,
    "one-byte": b"\x01",
}


@pytest.mark.parametrize("kind", GARBAGE_BODIES)
def test_valid_header_followed_by_garbage_is_never_an_intact_log(client, storage_dir, upload_tmp_dir, kind):
    """머리는 ULog 인데 뒤가 쓰레기인 파일. 서버 오류 없이 400 이거나, 받더라도 잘린 로그로 표시된다."""
    response = upload(client, BARE_HEADER + GARBAGE_BODIES[kind])

    assert response.status_code in (201, 400), response.text
    assert list(upload_tmp_dir.iterdir()) == []
    if response.status_code == 400:
        assert stored_files(storage_dir) == []
        assert client.get("/api/logs").json()["total"] == 0
    else:
        body = response.json()
        assert body["truncated"] is True
        assert body["summary"]["hardware"] is None
        assert body["summary"]["flight_modes"] is None
        assert len(stored_files(storage_dir)) == 1


def other_formats() -> dict[str, bytes]:
    real = sample_bytes(SMALL)
    return {
        "zip": b"PK\x03\x04\x14\x00\x00\x00\x08\x00" + b"\x00" * 2000,
        "gzip-of-real-log": gzip.compress(real[:100_000]),
        "sqlite": b"SQLite format 3\x00" + b"\x00" * 4096,
        "jpeg": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x11" * 3000,
        "csv": "timestamp,x,y,z\n0,1,2,3\n".encode() * 200,
        "utf16-text": "ULog 아님".encode("utf-16") * 100,
        "magic-wrong-case": b"ulog" + real[4:50_000],
        "magic-last-byte-wrong": real[:6] + b"\x36" + real[7:50_000],
        "magic-only-four-chars": b"ULog" + b"\x00" * 5000,
        "real-log-shifted-by-one-byte": b"\x00" + real[:50_000],
        "header-15-bytes": real[:15],
        "seven-magic-bytes-only": real[:7],
    }


@pytest.mark.parametrize("kind", other_formats())
def test_other_file_with_ulg_extension_is_rejected_with_400(client, storage_dir, upload_tmp_dir, kind):
    response = upload(client, other_formats()[kind], filename="flight.ulg")

    assert response.status_code == 400, response.text
    assert "detail" in response.json()
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)


@pytest.mark.parametrize("prefix", ["bare-header", "sample_px4_events.ulg"])
def test_log_with_megabytes_of_0xff_is_handled_in_bounded_time(tmp_path, prefix):
    """0xFF 로 채워진 구간이 4 MB 있는 파일 (지워진 플래시·SD 카드 블록이 이렇게 보인다).

    받든 거절하든 요약 단계가 몇 초 안에 끝나야 한다. 온전한 4 MB 샘플은 0.1초 안에 끝난다.
    별도 프로세스에서 돌리고 제한 시간을 넘으면 죽인다.
    """
    head = BARE_HEADER if prefix == "bare-header" else sample_bytes(prefix)
    path = tmp_path / "ff-filled.ulg"
    path.write_bytes(head + b"\xff" * 4_000_000)
    script = (
        "import sys\n"
        "from flightlog.summary import NotULogError, summarize\n"
        "try:\n"
        "    summarize(sys.argv[1])\n"
        "except NotULogError:\n"
        "    pass\n"
    )
    limit_seconds = 5

    try:
        subprocess.run(
            [sys.executable, "-c", script, str(path)],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            timeout=limit_seconds,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"{path.stat().st_size} 바이트 파일의 요약이 {limit_seconds}초 안에 끝나지 않았다", pytrace=False
        )


# --- 크기 경계 ---------------------------------------------------------------------------


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_file_one_byte_over_limit_is_413_and_file_at_limit_is_accepted(
    make_settings, storage_dir, upload_tmp_dir, chunked
):
    content = sample_bytes(SMALL)
    limit = len(content)
    client = TestClient(create_app(make_settings(max_upload_bytes=limit)))

    over = post_file(client, content + b"\x00", chunked)

    assert over.status_code == 413, over.text
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)

    exact = post_file(client, content, chunked)

    assert exact.status_code == 201, exact.text
    assert exact.json()["size_bytes"] == limit
    assert exact.json()["truncated"] is False
    assert len(stored_files(storage_dir)) == 1
    assert list(upload_tmp_dir.iterdir()) == []


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_limit_applies_to_file_bytes_not_to_form_overhead(make_settings, storage_dir, chunked):
    """제한과 정확히 같은 크기의 파일은 글자 필드가 같이 와도 받는다."""
    content = sample_bytes(SMALL)
    client = TestClient(create_app(make_settings(max_upload_bytes=len(content))))
    body, content_type = multipart(content, fields_after={"pilot": "김조종", "note": "가" * 5000})
    pieces = (body[start : start + 8192] for start in range(0, len(body), 8192))

    response = client.post(
        "/api/logs", content=pieces if chunked else body, headers={"Content-Type": content_type}
    )

    assert response.status_code == 201, response.text
    assert response.json()["pilot"] == "김조종"  # 파일 부분 뒤에 온 필드도 읽는다
    assert response.json()["note"] == "가" * 5000
    assert len(stored_files(storage_dir)) == 1


def test_one_byte_limit_distinguishes_too_large_from_not_ulog(make_settings, storage_dir, upload_tmp_dir):
    client = TestClient(create_app(make_settings(max_upload_bytes=1)))

    assert upload(client, b"U").status_code == 400  # 제한 안이지만 ULog가 아니다
    assert upload(client, b"UL").status_code == 413
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_zero_byte_file_is_400_and_leaves_nothing(client, storage_dir, upload_tmp_dir, chunked):
    response = post_file(client, b"", chunked)

    assert response.status_code == 400, response.text
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)


def test_default_limit_is_300_mb_when_not_configured(make_settings):
    """설정을 주지 않은 앱은 Content-Length 가 300 MB + 여유분을 넘는 요청만 미리 거절한다."""
    client = TestClient(create_app(make_settings()))
    body, content_type = multipart(b"not a ulog")
    limit = 300 * 1024 * 1024

    def declared(length: int) -> int:
        # 본문은 작게 보내고 Content-Length 만 크게 알린다. 미리 거절하지 않으면 400 (ULog 아님).
        request = client.build_request(
            "POST", "/api/logs", content=body, headers={"Content-Type": content_type}
        )
        request.headers["Content-Length"] = str(length)
        return client.send(request).status_code

    assert declared(limit) == 400
    assert declared(limit * 2) == 413


# --- 실패 뒤 정리 ------------------------------------------------------------------------


def test_failed_uploads_in_a_row_leave_nothing_then_valid_upload_works(make_settings, storage_dir, upload_tmp_dir):
    content = sample_bytes(SMALL)
    client = TestClient(create_app(make_settings(max_upload_bytes=len(content))))

    statuses = [
        upload(client, b"").status_code,
        upload(client, b"not a ulog").status_code,
        upload(client, content + b"\x00").status_code,
        post_file(client, sample_bytes("sample_log_small.ulg"), chunked=True).status_code,
        client.post("/api/logs", data={"pilot": "kim"}, files={"other": ("x", b"x")}).status_code,
        client.post("/api/logs", content=content, headers={"Content-Type": "application/octet-stream"}).status_code,
    ]

    assert statuses == [400, 400, 413, 413, 400, 400]
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)

    assert upload(client, content).status_code == 201
    assert len(stored_files(storage_dir)) == 1
    assert list(upload_tmp_dir.iterdir()) == []


def test_multipart_body_that_ends_early_is_400_and_leaves_nothing(client, storage_dir, upload_tmp_dir):
    """올리다 끊긴 요청: 닫는 경계선이 오지 않았다."""
    body, content_type = multipart(sample_bytes(SMALL))

    response = client.post("/api/logs", content=body[:200_000], headers={"Content-Type": content_type})

    assert response.status_code == 400, response.text
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)


def test_storage_failure_leaves_no_record_no_object_no_temp_file(
    make_settings, storage_dir, upload_tmp_dir, monkeypatch
):
    """저장소에 쓰다가 실패하면(디스크 가득 등) 쓰다 만 객체도, DB 행도, 임시 파일도 남지 않는다."""

    def failing_copy(source, target, *args, **kwargs):
        target.write(source.read(1000))
        raise OSError(28, "No space left on device")

    client = TestClient(create_app(make_settings()), raise_server_exceptions=False)
    monkeypatch.setattr(storage_module.shutil, "copyfileobj", failing_copy)

    response = upload(client, sample_bytes(SMALL))

    assert response.status_code == 500
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)

    monkeypatch.undo()
    assert upload(client, sample_bytes(SMALL)).status_code == 201


def test_database_failure_after_saving_removes_the_stored_object(
    make_settings, storage_dir, upload_tmp_dir, monkeypatch
):
    client = TestClient(create_app(make_settings()), raise_server_exceptions=False)
    real_commit = Session.commit

    def failing_commit(self):
        raise RuntimeError("DB 연결이 끊겼다")

    monkeypatch.setattr(Session, "commit", failing_commit)
    response = upload(client, sample_bytes(SMALL))
    monkeypatch.setattr(Session, "commit", real_commit)

    assert response.status_code == 500
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)
    assert upload(client, sample_bytes(SMALL)).status_code == 201
    assert len(stored_files(storage_dir)) == 1


# --- 중복: 동시에 올리기 -----------------------------------------------------------------


def upload_in_parallel(app, contents: list[bytes]) -> list:
    """요청마다 스레드와 클라이언트를 따로 써서 한꺼번에 올린다."""
    start = threading.Barrier(len(contents))
    responses = [None] * len(contents)

    def run(index: int) -> None:
        client = TestClient(app, raise_server_exceptions=False)
        start.wait(timeout=30)
        responses[index] = upload(client, contents[index], filename=f"copy-{index}.ulg", pilot=f"pilot-{index}")

    threads = [threading.Thread(target=run, args=(index,)) for index in range(len(contents))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert all(response is not None for response in responses)
    return responses


def assert_stored_exactly_once(responses, client, storage_dir, upload_tmp_dir) -> None:
    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200] * (len(responses) - 1) + [201], [r.text[:200] for r in responses if r.status_code >= 400]
    log_ids = {response.json()["log_id"] for response in responses}
    assert len(log_ids) == 1
    (log_id,) = log_ids
    created = next(response.json() for response in responses if response.status_code == 201)
    assert all(response.json() == created for response in responses)  # 모두 같은 기록을 돌려받는다

    files = stored_files(storage_dir)
    assert len(files) == 1 and files[0].endswith(f"/{log_id}.ulg")
    listing = client.get("/api/logs").json()
    assert listing["total"] == 1
    assert [item["log_id"] for item in listing["items"]] == [log_id]
    assert list(upload_tmp_dir.iterdir()) == []


def test_same_file_uploaded_by_eight_requests_at_once_is_stored_once(
    make_settings, storage_dir, upload_tmp_dir, monkeypatch
):
    """여덟 요청이 모두 '처음 보는 파일'이라고 판단한 뒤에 한꺼번에 저장·등록으로 넘어가게 맞춘다."""
    count = 8
    app = create_app(make_settings())
    content = sample_bytes(SMALL)
    all_summarized = threading.Barrier(count)
    real_summarize = app_module.summarize

    def summarize_then_wait(path):
        result = real_summarize(path)
        try:
            all_summarized.wait(timeout=5)
        except threading.BrokenBarrierError:
            pass  # 구현이 요청을 줄 세워 처리한다면 다 모이지 않는다. 그래도 결과는 같아야 한다.
        return result

    monkeypatch.setattr(app_module, "summarize", summarize_then_wait)

    responses = upload_in_parallel(app, [content] * count)

    assert_stored_exactly_once(responses, TestClient(app), storage_dir, upload_tmp_dir)
    assert TestClient(app).get(f"/api/logs/{responses[0].json()['log_id']}/file").content == content


@pytest.mark.parametrize("round_number", range(3))
def test_same_file_uploaded_at_once_without_any_coordination(
    make_settings, storage_dir, upload_tmp_dir, round_number
):
    """맞춰 주는 장치 없이 그냥 열두 요청을 동시에 보낸다."""
    app = create_app(make_settings())
    content = sample_bytes("sample_px4_events.ulg")

    responses = upload_in_parallel(app, [content] * 12)

    assert_stored_exactly_once(responses, TestClient(app), storage_dir, upload_tmp_dir)


def test_different_files_uploaded_at_once_are_all_stored(make_settings, storage_dir, upload_tmp_dir):
    app = create_app(make_settings())
    contents = [sample_bytes(name) for name in SAMPLE_NAMES]

    responses = upload_in_parallel(app, contents)

    assert [response.status_code for response in responses] == [201] * 6
    assert len({response.json()["log_id"] for response in responses}) == 6
    assert len(stored_files(storage_dir)) == 6
    assert TestClient(app).get("/api/logs").json()["total"] == 6
    assert list(upload_tmp_dir.iterdir()) == []


# --- 경로 조작 ---------------------------------------------------------------------------


def files_under(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


TRAVERSAL_NAMES = [
    "../evil.ulg",
    "../../../../../../../../tmp/evil.ulg",
    "....//....//evil.ulg",
    "..%2f..%2fevil.ulg",
    "%2e%2e/%2e%2e/evil.ulg",
    "ulog/../../evil.ulg",
    "C:\\Windows\\evil.ulg",
    "\\\\server\\share\\evil.ulg",
    "/absolute/evil.ulg",
    "~/evil.ulg",
    "..",
    ".",
    "evil.ulg/",
    "evil\n../x.ulg",
    "ulog/2026/12/unknown/0123456789abcdef0123456789abcdef.ulg",
    "가나다/../../evil.ulg",
    "../" * 80 + "evil.ulg",
    "e" * 300 + ".ulg",
]


@pytest.mark.parametrize("filename", TRAVERSAL_NAMES)
def test_only_the_storage_key_file_appears_whatever_the_upload_filename(
    client, tmp_path, storage_dir, upload_tmp_dir, filename
):
    """업로드 뒤 테스트 폴더 전체에서 새로 생긴 파일은 규칙대로 된 저장 경로 하나뿐이다."""
    before = files_under(tmp_path)

    response = upload(client, sample_bytes(SMALL), filename=filename)

    assert response.status_code == 201, response.text
    log_id = response.json()["log_id"]
    created = files_under(tmp_path) - before
    assert len(created) == 1, created
    (path,) = created
    assert re.fullmatch(rf"objects/ulog/\d{{4}}/\d{{2}}/{SMALL_UUID}/{log_id}\.ulg", path)
    assert list(upload_tmp_dir.iterdir()) == []
    download = client.get(f"/api/logs/{log_id}/file")
    assert download.headers["content-disposition"] == f'attachment; filename="{log_id}.ulg"'
    assert len(response.json()["original_filename"]) <= 255  # 표시용 이름은 길이만 제한해 보관한다


def test_traversal_filename_sent_as_raw_header_bytes(client, tmp_path, storage_dir):
    """HTTP 클라이언트가 파일명을 손보지 않고 그대로 보내는 경우 (역슬래시, 상위 폴더)."""
    before = files_under(tmp_path)
    body, content_type = multipart(sample_bytes(SMALL), filename="..\\\\..\\\\..\\\\evil/../../evil.ulg")

    response = client.post("/api/logs", content=body, headers={"Content-Type": content_type})

    assert response.status_code == 201, response.text
    created = files_under(tmp_path) - before
    assert created == {f"objects/{stored_files(storage_dir)[0]}"}
    assert re.fullmatch(rf"ulog/\d{{4}}/\d{{2}}/{SMALL_UUID}/{response.json()['log_id']}\.ulg", stored_files(storage_dir)[0])
