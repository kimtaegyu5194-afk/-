"""1단계 API와 완료 기준 1~5."""

import asyncio
import hashlib
import multiprocessing.forkserver
import multiprocessing.util
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
import httpx2
import pytest
from fastapi.testclient import TestClient
from pyulog import ULog
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from flightlog import app as app_module
from flightlog import upload as upload_module
from flightlog.app import create_app
from flightlog.summary import SUMMARY_KEYS, Extraction

from . import crafted
from .conftest import SAMPLE_NAMES, sample_bytes, sample_path, stored_files, upload
from .test_summary import IDENTITY, IDENTITY_ITEMS, nan_flight_mode_log

SMALL = "sample_appended_multiple.ulg"  # 가장 작은 샘플 (약 0.5 MB)
SMALL_UUID = "0035002B3434511732343031"


def multipart_body(file_content: bytes, boundary: str = "flightlogtestboundary") -> tuple[bytes, str]:
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="log.ulg"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + file_content + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def in_chunks(data: bytes, size: int = 64 * 1024):
    for start in range(0, len(data), size):
        yield data[start : start + size]


# --- 완료 기준 1: 샘플 6종 업로드와 요약 ---------------------------------------------


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_sample_log_uploads_and_has_summary(client, storage_dir, upload_tmp_dir, name):
    content = sample_bytes(name)

    response = upload(client, content, filename=name)

    assert response.status_code == 201, response.text
    body = response.json()
    assert re.fullmatch(r"[0-9a-f]{32}", body["log_id"])
    assert body["sha256"] == hashlib.sha256(content).hexdigest()
    assert body["size_bytes"] == len(content)
    assert body["truncated"] is False
    assert body["summary_status"] == "ok"
    assert body["summary"]["hardware"]
    assert body["summary"]["log_duration_s"] > 0
    assert body["vehicle_uuid"] == body["summary"]["vehicle_uuid"]

    detail = client.get(f"/api/logs/{body['log_id']}")
    assert detail.status_code == 200
    assert detail.json() == body

    assert len(stored_files(storage_dir)) == 1
    assert list(upload_tmp_dir.iterdir()) == []


def test_upload_stores_optional_fields(client):
    response = upload(
        client,
        sample_bytes(SMALL),
        pilot="김조종",
        project="CCRP",
        purpose="시험 비행",
        note="바람 강함",
    )

    body = response.json()
    assert (body["pilot"], body["project"], body["purpose"], body["note"]) == (
        "김조종",
        "CCRP",
        "시험 비행",
        "바람 강함",
    )


def test_optional_fields_default_to_null(client):
    body = upload(client, sample_bytes(SMALL), pilot="", project="  ").json()

    assert (body["pilot"], body["project"], body["purpose"], body["note"]) == (None, None, None, None)


# --- 저장 경로 -------------------------------------------------------------------------


def test_storage_path_layout(client, storage_dir, monkeypatch):
    monkeypatch.setattr(
        app_module, "utcnow", lambda: datetime(2025, 1, 31, 23, 59, tzinfo=timezone.utc)
    )

    body = upload(client, sample_bytes(SMALL)).json()

    assert stored_files(storage_dir) == [f"ulog/2025/01/{SMALL_UUID}/{body['log_id']}.ulg"]
    assert body["uploaded_at"] == "2025-01-31T23:59:00+00:00"


def test_storage_path_without_vehicle_uuid_uses_unknown(client, storage_dir):
    body = upload(client, sample_bytes("sample.ulg")).json()

    now = datetime.now(timezone.utc)
    assert body["vehicle_uuid"] is None
    assert stored_files(storage_dir) == [f"ulog/{now:%Y}/{now:%m}/unknown/{body['log_id']}.ulg"]


# --- 완료 기준 2: 같은 파일 다시 올리기 -----------------------------------------------


def test_duplicate_upload_returns_existing_log_id_with_200(client, storage_dir):
    content = sample_bytes(SMALL)
    first = upload(client, content, filename="a.ulg", pilot="처음")

    second = upload(client, content, filename="b.ulg", pilot="나중")

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["log_id"] == first.json()["log_id"]
    assert second.json() == first.json()
    assert len(stored_files(storage_dir)) == 1
    assert client.get("/api/logs").json()["total"] == 1


def test_different_files_get_different_ids(client, storage_dir):
    first = upload(client, sample_bytes(SMALL)).json()
    second = upload(client, sample_bytes("sample_log_small.ulg")).json()

    assert first["log_id"] != second["log_id"]
    assert len(stored_files(storage_dir)) == 2


def test_duplicate_detected_only_at_insert_keeps_single_copy(client, storage_dir, monkeypatch):
    """같은 파일 두 개가 동시에 올라와 조회 시점에는 둘 다 '처음'으로 보인 경우."""
    content = sample_bytes(SMALL)
    first = upload(client, content).json()
    real_find = app_module.find_by_sha256
    calls = []

    def miss_once(session, sha256):
        calls.append(sha256)
        return None if len(calls) == 1 else real_find(session, sha256)

    monkeypatch.setattr(app_module, "find_by_sha256", miss_once)

    second = upload(client, content)

    assert second.status_code == 200
    assert second.json()["log_id"] == first["log_id"]
    files = stored_files(storage_dir)
    assert len(files) == 1
    assert files[0].endswith(f"/{SMALL_UUID}/{first['log_id']}.ulg")


# --- 완료 기준 3: 잘못된 파일, 잘린 로그 ----------------------------------------------


@pytest.mark.parametrize(
    "content",
    [b"this is not a ULog file\n" * 100, b"\x89PNG\r\n\x1a\n" + b"\x00" * 1000, b"ULog"],
    ids=["text", "png", "short-header"],
)
def test_non_ulog_file_is_rejected_with_400(client, storage_dir, upload_tmp_dir, content):
    response = upload(client, content)

    assert response.status_code == 400
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []
    assert client.get("/api/logs").json()["total"] == 0


def test_empty_file_is_rejected_with_400(client, storage_dir, upload_tmp_dir):
    response = upload(client, b"")

    assert response.status_code == 400
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []


def test_truncated_log_is_accepted_and_flagged(client, storage_dir):
    content = sample_bytes(SMALL)
    cut = content[: len(content) // 2 + 1]

    response = upload(client, cut)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["truncated"] is True
    assert body["size_bytes"] == len(cut)
    assert client.get(f"/api/logs/{body['log_id']}").json()["truncated"] is True
    assert client.get(f"/api/logs/{body['log_id']}/file").content == cut


def test_missing_file_field_is_rejected_with_400(client):
    response = client.post("/api/logs", data={"pilot": "김조종"}, files={"other": ("x", b"x")})

    assert response.status_code == 400


def test_non_multipart_body_is_rejected_with_400(client):
    response = client.post(
        "/api/logs", content=sample_bytes(SMALL), headers={"Content-Type": "application/octet-stream"}
    )

    assert response.status_code == 400


def test_log_over_summary_time_limit_is_kept_with_null_summary(client, storage_dir, upload_tmp_dir, monkeypatch):
    """요약 추출이 시간 제한에 걸린 로그도 버리지 않는다: 원본은 저장하고 요약만 비운다."""
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_BASE", "0.3")
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_PER_MB", "0.01")
    content = sample_bytes(SMALL)[:16] + b"\xff" * 3_000_000  # 제한이 없으면 10초쯤 걸린다

    response = upload(client, content)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["truncated"] is True
    assert body["summary_status"] == "timeout"
    assert body["vehicle_uuid"] is None
    assert body["summary"] and set(body["summary"].values()) == {None}
    assert stored_files(storage_dir)[0].endswith(f"/unknown/{body['log_id']}.ulg")
    assert client.get(f"/api/logs/{body['log_id']}/file").content == content
    assert client.get("/api/logs").json()["total"] == 1
    assert list(upload_tmp_dir.iterdir()) == []


# --- 완료 기준 4: 크기 제한 -------------------------------------------------------------


@pytest.mark.parametrize(
    "name, over_by",
    [
        (SMALL, 1),  # 파일을 받다가 제한을 넘는 순간 끊는 경우
        ("sample.ulg", 3_000_000),  # Content-Length 만 보고 본문을 받기 전에 거절하는 경우
    ],
)
def test_oversize_upload_is_rejected_with_413(make_settings, storage_dir, upload_tmp_dir, name, over_by):
    content = sample_bytes(name)
    client = TestClient(create_app(make_settings(max_upload_bytes=len(content) - over_by)))

    response = upload(client, content)

    assert response.status_code == 413
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []
    assert client.get("/api/logs").json()["total"] == 0


def test_declared_oversize_upload_is_rejected_before_receiving(make_settings, monkeypatch):
    """Content-Length 가 이미 제한을 넘으면 임시 파일을 만들기도 전에 거절한다."""
    created = []
    real_temp_file = upload_module.tempfile.NamedTemporaryFile

    def recording_temp_file(*args, **kwargs):
        created.append(kwargs)
        return real_temp_file(*args, **kwargs)

    monkeypatch.setattr(upload_module.tempfile, "NamedTemporaryFile", recording_temp_file)
    client = TestClient(create_app(make_settings(max_upload_bytes=1000)))

    response = upload(client, sample_bytes("sample.ulg"))

    assert response.status_code == 413
    assert created == []


def test_oversize_form_around_small_file_is_rejected_with_413(make_settings, storage_dir, upload_tmp_dir):
    """파일은 제한 안이지만 받지 않는 필드로 본문을 부풀린 요청 (chunked 라 길이를 미리 알 수 없다)."""
    content = sample_bytes(SMALL)
    client = TestClient(create_app(make_settings(max_upload_bytes=len(content))))
    boundary = "flightlogtestboundary"
    file_part, content_type = multipart_body(content, boundary)
    junk_part = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="junk"\r\n\r\n'.encode()
        + b"x" * (upload_module.FORM_OVERHEAD_BYTES + 1)
        + b"\r\n"
    )

    response = client.post(
        "/api/logs", content=in_chunks(junk_part + file_part), headers={"Content-Type": content_type}
    )

    assert response.status_code == 413
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []


def test_unknown_form_fields_are_ignored(client):
    response = client.post(
        "/api/logs",
        files={"file": ("log.ulg", sample_bytes(SMALL)), "attachment": ("x.txt", b"ignored")},
        data={"pilot": "kim", "unknown": "ignored"},
    )

    assert response.status_code == 201, response.text
    assert response.json()["pilot"] == "kim"


def test_too_long_text_field_is_rejected_with_400(client, storage_dir):
    response = upload(client, sample_bytes(SMALL), note="가" * upload_module.MAX_TEXT_FIELD_BYTES)

    assert response.status_code == 400
    assert stored_files(storage_dir) == []


def test_upload_exactly_at_limit_is_accepted(make_settings):
    content = sample_bytes(SMALL)
    client = TestClient(create_app(make_settings(max_upload_bytes=len(content))))

    assert upload(client, content).status_code == 201


def test_oversize_streamed_upload_without_content_length_is_rejected_with_413(
    make_settings, storage_dir, upload_tmp_dir
):
    """Content-Length 없이(chunked) 들어오는 업로드도 받는 도중에 끊는다."""
    client = TestClient(create_app(make_settings(max_upload_bytes=100_000)))
    body, content_type = multipart_body(sample_bytes(SMALL))

    response = client.post("/api/logs", content=in_chunks(body), headers={"Content-Type": content_type})

    assert response.status_code == 413
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []


def test_streamed_upload_without_content_length_is_accepted(client):
    content = sample_bytes(SMALL)
    body, content_type = multipart_body(content)

    response = client.post("/api/logs", content=in_chunks(body, 1000), headers={"Content-Type": content_type})

    assert response.status_code == 201, response.text
    assert response.json()["sha256"] == hashlib.sha256(content).hexdigest()


# --- 완료 기준 5: 업로드 파일명을 경로에 쓰지 않는다 ----------------------------------


@pytest.mark.parametrize(
    "filename",
    ["../../evil.ulg", "/etc/cron.d/evil", "..\\..\\evil.ulg", "evil\x00.ulg", "a/b/c.ulg"],
)
def test_upload_filename_is_not_used_in_storage_path(client, tmp_path, storage_dir, filename):
    response = upload(client, sample_bytes(SMALL), filename=filename)

    assert response.status_code == 201, response.text
    log_id = response.json()["log_id"]
    files = stored_files(storage_dir)
    assert len(files) == 1
    assert re.fullmatch(rf"ulog/\d{{4}}/\d{{2}}/{SMALL_UUID}/{log_id}\.ulg", files[0])
    assert not [path for path in tmp_path.rglob("*") if "evil" in path.name]


def test_vehicle_uuid_inside_log_cannot_escape_storage_path(client, tmp_path, storage_dir):
    """경로에 들어가는 기체 UUID는 로그 안의 값이다. 로그를 조작해도 경로를 벗어나지 못한다."""
    ulog = ULog(str(sample_path(SMALL)))
    ulog.msg_info_dict["sys_uuid"] = "../../../evil"
    crafted = tmp_path / "crafted.ulg"
    ulog.write_ulog(str(crafted))

    response = upload(client, crafted.read_bytes())

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["vehicle_uuid"] is None
    assert body["summary"]["vehicle_uuid"] is None
    assert body["summary"]["hardware"]
    files = stored_files(storage_dir)
    assert len(files) == 1
    assert re.fullmatch(rf"ulog/\d{{4}}/\d{{2}}/unknown/{body['log_id']}\.ulg", files[0])
    assert not (tmp_path / "evil").exists()
    assert client.get("/api/logs", params={"vehicle_uuid": "../../../evil"}).json()["total"] == 0


# --- 목록 --------------------------------------------------------------------------------


@pytest.fixture
def three_logs(client, monkeypatch):
    """업로드 시각, 기체, 조종자, 프로젝트가 서로 다른 로그 세 개."""
    uploads = [
        (SMALL, datetime(2026, 1, 10, 9, 0, tzinfo=timezone.utc), {"pilot": "kim", "project": "alpha"}),
        ("sample_appended.ulg", datetime(2026, 2, 10, 9, 0, tzinfo=timezone.utc), {"pilot": "lee", "project": "alpha"}),
        ("sample_px4_events.ulg", datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc), {"pilot": "kim", "project": "beta"}),
    ]
    ids = []
    for name, when, fields in uploads:
        monkeypatch.setattr(app_module, "utcnow", lambda when=when: when)
        response = upload(client, sample_bytes(name), **fields)
        assert response.status_code == 201, response.text
        ids.append(response.json()["log_id"])
    return ids


def listed_ids(client, **params) -> list[str]:
    response = client.get("/api/logs", params=params)
    assert response.status_code == 200, response.text
    return [item["log_id"] for item in response.json()["items"]]


def test_list_is_empty_at_first(client):
    assert client.get("/api/logs").json() == {"items": [], "total": 0, "page": 1, "page_size": 20}


def test_list_returns_newest_upload_first(client, three_logs):
    body = client.get("/api/logs").json()

    assert [item["log_id"] for item in body["items"]] == three_logs[::-1]
    assert body["total"] == 3


def test_list_items_are_details_without_messages(client, three_logs):
    """목록에는 길어질 수 있는 메시지 목록을 싣지 않는다. 건수는 남는다."""
    items = client.get("/api/logs").json()["items"]

    for item in items:
        detail = client.get(f"/api/logs/{item['log_id']}").json()
        messages = detail["summary"].pop("messages")
        assert item == detail
        assert item["summary"]["message_count"] == len(messages)
    assert any(item["summary"]["message_count"] for item in items)


def test_list_filters_by_vehicle_uuid(client, three_logs):
    assert listed_ids(client, vehicle_uuid=SMALL_UUID) == [three_logs[0]]
    assert listed_ids(client, vehicle_uuid="004F00413335510D30383336") == [three_logs[1]]
    assert listed_ids(client, vehicle_uuid="no-such-vehicle") == []


def test_list_filters_by_pilot_and_project(client, three_logs):
    assert listed_ids(client, pilot="kim") == [three_logs[2], three_logs[0]]
    assert listed_ids(client, project="alpha") == [three_logs[1], three_logs[0]]
    assert listed_ids(client, pilot="kim", project="alpha") == [three_logs[0]]


def test_list_filters_by_upload_period(client, three_logs):
    assert listed_ids(client, uploaded_from="2026-02-01T00:00:00Z") == [three_logs[2], three_logs[1]]
    assert listed_ids(client, uploaded_to="2026-02-01T00:00:00Z") == [three_logs[0]]
    assert listed_ids(
        client, uploaded_from="2026-02-01T00:00:00Z", uploaded_to="2026-03-01T00:00:00Z"
    ) == [three_logs[1]]
    # 시작은 포함, 끝은 제외
    assert listed_ids(client, uploaded_from="2026-02-10T09:00:00Z") == [three_logs[2], three_logs[1]]
    assert listed_ids(client, uploaded_to="2026-02-10T09:00:00Z") == [three_logs[0]]


def test_list_period_accepts_other_time_zones(client, three_logs):
    # 2026-02-10 18:00 KST == 09:00 UTC
    assert listed_ids(client, uploaded_from="2026-02-10T18:00:00+09:00") == [three_logs[2], three_logs[1]]
    assert listed_ids(client, uploaded_from="2026-02-10T18:00:01+09:00") == [three_logs[2]]


def test_list_pagination(client, three_logs):
    first = client.get("/api/logs", params={"page_size": 2}).json()
    second = client.get("/api/logs", params={"page_size": 2, "page": 2}).json()
    third = client.get("/api/logs", params={"page_size": 2, "page": 3}).json()

    assert [item["log_id"] for item in first["items"]] == [three_logs[2], three_logs[1]]
    assert [item["log_id"] for item in second["items"]] == [three_logs[0]]
    assert third["items"] == []
    assert (first["total"], first["page"], first["page_size"]) == (3, 1, 2)
    assert (second["total"], second["page"], second["page_size"]) == (3, 2, 2)


@pytest.mark.parametrize("params", [{"page": 0}, {"page_size": 0}, {"page_size": 101}, {"uploaded_from": "어제"}])
def test_list_rejects_invalid_parameters(client, params):
    assert client.get("/api/logs", params=params).status_code == 422


# --- 상세, 내려받기 ---------------------------------------------------------------------


def test_detail_of_unknown_log_is_404(client):
    assert client.get("/api/logs/0123456789abcdef0123456789abcdef").status_code == 404


def test_download_returns_original_bytes(client):
    content = sample_bytes(SMALL)
    log_id = upload(client, content, filename="내 비행.ulg").json()["log_id"]

    response = client.get(f"/api/logs/{log_id}/file")

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == str(len(content))
    assert response.headers["content-disposition"] == f'attachment; filename="{log_id}.ulg"'


def test_download_of_unknown_log_is_404(client):
    assert client.get("/api/logs/0123456789abcdef0123456789abcdef/file").status_code == 404


def test_download_of_log_whose_object_is_missing_is_404(client, storage_dir):
    log_id = upload(client, sample_bytes(SMALL)).json()["log_id"]
    (storage_dir / stored_files(storage_dir)[0]).unlink()

    assert client.get(f"/api/logs/{log_id}/file").status_code == 404
    assert client.get(f"/api/logs/{log_id}").status_code == 200


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_documentation_is_not_served(client, path):
    assert client.get(path).status_code == 404


# --- S3 호환 저장소 ---------------------------------------------------------------------


def test_upload_and_download_through_s3_storage(make_settings, s3_bucket, storage_dir):
    client = TestClient(create_app(make_settings(storage="s3", local_dir=None, s3_bucket=s3_bucket)))
    content = sample_bytes(SMALL)

    body = upload(client, content).json()

    keys = [item["Key"] for item in boto3.client("s3").list_objects_v2(Bucket=s3_bucket)["Contents"]]
    assert len(keys) == 1
    assert re.fullmatch(rf"ulog/\d{{4}}/\d{{2}}/{SMALL_UUID}/{body['log_id']}\.ulg", keys[0])
    assert client.get(f"/api/logs/{body['log_id']}/file").content == content
    assert stored_files(storage_dir) == []


# --- 요약 추출이 끝까지 가지 못한 로그 ------------------------------------------------------


def test_log_whose_extraction_fails_is_kept_with_status_failed(client, storage_dir, upload_tmp_dir):
    content = nan_flight_mode_log()

    response = upload(client, content)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["summary_status"] == "failed"
    assert body["truncated"] is True
    assert body["summary"] == {**dict.fromkeys(SUMMARY_KEYS), **IDENTITY_ITEMS}
    assert body["vehicle_uuid"] == IDENTITY_ITEMS["vehicle_uuid"]
    assert client.get(f"/api/logs/{body['log_id']}").json() == body
    assert client.get(f"/api/logs/{body['log_id']}/file").content == content
    assert stored_files(storage_dir)[0].endswith(f"/{IDENTITY_ITEMS['vehicle_uuid']}/{body['log_id']}.ulg")
    assert list(upload_tmp_dir.iterdir()) == []


def test_time_limited_log_keeps_what_the_header_says(client, monkeypatch):
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_BASE", "0.3")
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_PER_MB", "0.01")
    content = crafted.ulog(
        *IDENTITY,
        crafted.format_definition("vehicle_status:uint64_t timestamp;uint8_t nav_state;"),
        crafted.subscription(0, "vehicle_status"),
        b"\xff" * 3_000_000,
    )

    body = upload(client, content).json()

    assert body["summary_status"] == "timeout"
    assert body["truncated"] is True
    assert body["summary"] == {**dict.fromkeys(SUMMARY_KEYS), **IDENTITY_ITEMS}
    assert body["vehicle_uuid"] == IDENTITY_ITEMS["vehicle_uuid"]


@pytest.fixture
def first_extraction_ends_as(monkeypatch):
    """`summarize` 의 첫 호출만 주어진 상태로 (요약 없이) 끝난 것처럼 만든다."""
    real_summarize = app_module.summarize

    def arrange(status: str):
        calls = []

        def summarize(path):
            calls.append(path)
            if len(calls) == 1:
                return Extraction(dict.fromkeys(SUMMARY_KEYS), True, status)
            return real_summarize(path)

        monkeypatch.setattr(app_module, "summarize", summarize)
        return calls

    return arrange


@pytest.mark.parametrize("status", ["timeout", "failed"])
def test_uploading_again_fills_in_a_summary_that_did_not_finish(
    client, storage_dir, upload_tmp_dir, first_extraction_ends_as, status
):
    calls = first_extraction_ends_as(status)
    content = sample_bytes(SMALL)
    first = upload(client, content, pilot="kim")
    assert first.status_code == 201, first.text
    assert first.json()["summary_status"] == status
    assert first.json()["vehicle_uuid"] is None
    files = stored_files(storage_dir)
    assert files[0].endswith(f"/unknown/{first.json()['log_id']}.ulg")

    again = upload(client, content, pilot="lee")

    assert again.status_code == 200, again.text
    body = again.json()
    assert body["log_id"] == first.json()["log_id"]
    assert body["summary_status"] == "ok"
    assert body["truncated"] is False
    assert body["summary"]["hardware"]
    assert body["vehicle_uuid"] == SMALL_UUID
    assert body["pilot"] == "kim"  # 먼저 올린 사람이 적은 내용은 그대로다
    assert body["uploaded_at"] == first.json()["uploaded_at"]
    assert client.get(f"/api/logs/{body['log_id']}").json() == body
    assert [item["log_id"] for item in client.get("/api/logs", params={"vehicle_uuid": SMALL_UUID}).json()["items"]] == [
        body["log_id"]
    ]
    assert stored_files(storage_dir) == files  # 원본은 옮기지 않는다
    assert list(upload_tmp_dir.iterdir()) == []

    third = upload(client, content)  # 이제 요약이 있으니 다시 뽑지 않는다
    assert third.status_code == 200 and third.json() == body
    assert len(calls) == 2


def test_uploading_again_a_log_that_still_fails_keeps_the_record(client, storage_dir):
    content = nan_flight_mode_log()
    first = upload(client, content)

    again = upload(client, content)

    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    assert again.json()["summary_status"] == "failed"
    assert len(stored_files(storage_dir)) == 1
    assert client.get("/api/logs").json()["total"] == 1


# --- 행과 원본이 어긋나는 경우 ---------------------------------------------------------------


def test_uploading_again_restores_a_missing_object(client, storage_dir, upload_tmp_dir):
    content = sample_bytes(SMALL)
    first = upload(client, content).json()
    files = stored_files(storage_dir)
    (storage_dir / files[0]).unlink()

    again = upload(client, content)

    assert again.status_code == 200, again.text
    assert again.json() == first
    assert stored_files(storage_dir) == files
    assert client.get(f"/api/logs/{first['log_id']}/file").content == content
    assert list(upload_tmp_dir.iterdir()) == []


def lost_connection() -> OperationalError:
    return OperationalError("COMMIT", {}, ConnectionError("server closed the connection unexpectedly"))


def test_object_is_kept_when_the_row_went_in_despite_a_database_error(
    make_settings, storage_dir, upload_tmp_dir, monkeypatch
):
    """커밋은 됐는데 그 응답을 받지 못한 경우. 원본을 지우면 행만 남는다."""
    client = TestClient(create_app(make_settings()), raise_server_exceptions=False)
    content = sample_bytes(SMALL)
    real_commit = Session.commit

    def commit_then_lose_the_answer(session):
        real_commit(session)
        raise lost_connection()

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", commit_then_lose_the_answer)
        response = upload(client, content)

    assert response.status_code == 500
    listing = client.get("/api/logs").json()
    assert listing["total"] == 1
    assert client.get(f"/api/logs/{listing['items'][0]['log_id']}/file").content == content
    assert list(upload_tmp_dir.iterdir()) == []


def test_object_is_removed_when_the_row_did_not_go_in(make_settings, storage_dir, upload_tmp_dir, monkeypatch):
    client = TestClient(create_app(make_settings()), raise_server_exceptions=False)

    def fail_to_commit(session):
        session.rollback()
        raise lost_connection()

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", fail_to_commit)
        response = upload(client, sample_bytes(SMALL))

    assert response.status_code == 500
    assert client.get("/api/logs").json()["total"] == 0
    assert stored_files(storage_dir) == []
    assert list(upload_tmp_dir.iterdir()) == []


# --- 동시에 받는 업로드와 추출 프로세스의 수 ---------------------------------------------------


async def post_announcing_a_body(app) -> tuple[int, dict, int]:
    """본문이 있다고 알리는 POST. 서버가 본문을 달라고 하면 빈 본문을 준다.

    `(상태, 헤더, 서버가 본문을 달라고 한 횟수)` 를 돌려준다.
    """
    asked = []
    sent = []

    async def receive():
        asked.append(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/logs",
        "raw_path": b"/api/logs",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"multipart/form-data; boundary=x"), (b"content-length", b"1000000")],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    return start["status"], dict(start["headers"]), len(asked)


@pytest.fixture
def held_summaries(monkeypatch):
    """`summarize` 가 `release` 될 때까지 기다리게 한다. 기다리기 시작한 호출 수는 `waiting` 에 쌓인다."""

    class Held:
        waiting = threading.Semaphore(0)
        release = threading.Event()

    real_summarize = app_module.summarize

    def summarize(path):
        Held.waiting.release()
        Held.release.wait(timeout=30)
        return real_summarize(path)

    monkeypatch.setattr(app_module, "summarize", summarize)
    yield Held
    Held.release.set()


def test_upload_over_the_concurrent_limit_gets_503_before_its_body_is_read(
    make_settings, upload_tmp_dir, held_summaries
):
    app = create_app(make_settings(max_concurrent_uploads=1))
    status, _, asked = asyncio.run(post_announcing_a_body(app))
    assert (status, asked) == (400, 1)  # 자리가 있을 때는 본문을 읽는다 (그리고 비어 있어서 거절한다)

    in_flight = []
    uploader = threading.Thread(target=lambda: in_flight.append(upload(TestClient(app), sample_bytes(SMALL))))
    uploader.start()
    try:
        assert held_summaries.waiting.acquire(timeout=10)
        status, headers, asked = asyncio.run(post_announcing_a_body(app))
    finally:
        held_summaries.release.set()
        uploader.join()

    assert status == 503
    assert int(headers[b"retry-after"]) > 0
    assert asked == 0
    assert in_flight[0].status_code == 201
    assert upload(TestClient(app), sample_bytes("sample_log_small.ulg")).status_code == 201
    assert list(upload_tmp_dir.iterdir()) == []


def test_upload_slot_is_returned_however_the_upload_ends(make_settings, upload_tmp_dir):
    client = TestClient(create_app(make_settings(max_concurrent_uploads=1, max_upload_bytes=1_000_000)))
    small = sample_bytes(SMALL)

    statuses = [
        client.post("/api/logs", content=b"{}", headers={"content-type": "application/json"}).status_code,
        client.post("/api/logs", files={"other": ("a.txt", b"hello")}).status_code,
        upload(client, b"").status_code,
        upload(client, b"not a ulog").status_code,
        upload(client, sample_bytes("sample.ulg")).status_code,  # 크기 제한보다 크다
        upload(client, small).status_code,
        upload(client, small).status_code,
    ]

    assert statuses == [400, 400, 400, 400, 413, 201, 200]
    assert list(upload_tmp_dir.iterdir()) == []


def test_summary_extractions_wait_for_a_free_worker_slot(make_settings, upload_tmp_dir, monkeypatch):
    real_summarize = app_module.summarize
    lock = threading.Lock()
    running = []
    most_at_once = []

    def summarize(path):
        with lock:
            running.append(path)
            most_at_once.append(len(running))
        try:
            time.sleep(0.2)
            return real_summarize(path)
        finally:
            with lock:
                running.remove(path)

    monkeypatch.setattr(app_module, "summarize", summarize)
    app = create_app(make_settings(max_summary_workers=2))
    responses = []
    uploaders = [
        threading.Thread(target=lambda name=name: responses.append(upload(TestClient(app), sample_bytes(name))))
        for name in SAMPLE_NAMES
    ]
    for uploader in uploaders:
        uploader.start()
    for uploader in uploaders:
        uploader.join()

    assert [response.status_code for response in responses] == [201] * len(SAMPLE_NAMES)
    assert max(most_at_once) == 2


def test_list_answers_while_every_upload_waits_for_its_summary(make_settings, upload_tmp_dir, held_summaries):
    """업로드 40개(Starlette가 동기 엔드포인트에 쓰는 스레드 수)가 요약을 기다리는 동안에도 목록은 바로 나온다."""
    count = 40
    app = create_app(make_settings(max_concurrent_uploads=count, max_summary_workers=count))
    files = {"file": ("log.ulg", sample_bytes(SMALL), "application/octet-stream")}

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://flightlog") as http:
            uploads = [asyncio.create_task(http.post("/api/logs", files=files)) for _ in range(count)]
            try:
                for _ in range(count):
                    assert await asyncio.to_thread(held_summaries.waiting.acquire, timeout=10)
                started = time.monotonic()
                listing = await asyncio.wait_for(http.get("/api/logs"), timeout=5)
                waited = time.monotonic() - started
            finally:
                held_summaries.release.set()
            return listing, waited, await asyncio.gather(*uploads)

    listing, waited, responses = asyncio.run(scenario())

    assert listing.status_code == 200 and listing.json()["total"] == 0
    assert waited < 1
    assert sorted(response.status_code for response in responses) == [200] * (count - 1) + [201]
    assert list(upload_tmp_dir.iterdir()) == []


# --- multipart 헤더 한도 ---------------------------------------------------------------------


def multipart_with_part_headers(extra_headers: list[str]) -> tuple[bytes, dict]:
    boundary = "flightlogtestboundary"
    head = "".join(
        f"{line}\r\n"
        for line in [
            f"--{boundary}",
            'Content-Disposition: form-data; name="file"; filename="log.ulg"',
            "Content-Type: application/octet-stream",
            *extra_headers,
        ]
    )
    body = head.encode() + b"\r\n" + sample_bytes(SMALL) + f"\r\n--{boundary}--\r\n".encode()
    return body, {"content-type": f"multipart/form-data; boundary={boundary}"}


@pytest.mark.parametrize(
    "extra_headers, expected_status",
    [
        ([f"X-Extra-{i}: 1" for i in range(upload_module.MAX_PART_HEADERS - 2)], 201),
        ([f"X-Extra-{i}: 1" for i in range(upload_module.MAX_PART_HEADERS - 1)], 400),
        (["X-Long: " + "a" * (upload_module.MAX_PART_HEADER_BYTES - 8)], 201),
        (["X-Long: " + "a" * (upload_module.MAX_PART_HEADER_BYTES - 7)], 400),
    ],
    ids=["most-headers", "too-many-headers", "longest-header", "too-long-header"],
)
def test_part_headers_are_limited_in_count_and_size(
    client, storage_dir, upload_tmp_dir, extra_headers, expected_status
):
    body, headers = multipart_with_part_headers(extra_headers)

    response = client.post("/api/logs", content=body, headers=headers)

    assert response.status_code == expected_status, response.text
    assert len(stored_files(storage_dir)) == (1 if expected_status == 201 else 0)
    assert list(upload_tmp_dir.iterdir()) == []


# --- 서비스를 내릴 때 -----------------------------------------------------------------------


def test_shutdown_stops_the_forkserver_and_removes_its_temp_dir(make_settings, upload_tmp_dir):
    temp_dir = Path(multiprocessing.util.get_temp_dir())

    with TestClient(create_app(make_settings())) as client:
        assert upload(client, sample_bytes(SMALL)).status_code == 201
        forkserver_pid = multiprocessing.forkserver._forkserver._forkserver_pid
        assert forkserver_pid and temp_dir.is_dir()

    assert multiprocessing.forkserver._forkserver._forkserver_pid is None
    assert not temp_dir.exists()
