"""독립 검증: 목록의 걸러 내기와 페이지 나눔을 조합해도 맞는지.

기대값은 올릴 때 받은 응답을 파이썬에서 직접 걸러서 만든다.
"""

import itertools
from datetime import datetime, timedelta, timezone

import pytest

from flightlog import app as app_module

from .conftest import sample_bytes, upload

VEHICLE_A = "0035002B3434511732343031"
VEHICLE_B = "000600000000383638393239510d0035002d"
SOURCES = [
    ("sample_appended_multiple.ulg", VEHICLE_A),
    ("sample_log_small.ulg", VEHICLE_B),
    ("sample.ulg", None),  # 기체 UUID가 없는 로그
]
PILOTS = ["kim", "lee", None, "박 조종/a&b=c%"]
PROJECTS = ["alpha", "beta", None]
BASE_TIME = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
COUNT = 14


def upload_time(index: int) -> datetime:
    """하루 간격. 단, 6번과 7번, 10번과 11번은 업로드 시각이 완전히 같다."""
    day = {7: 6, 11: 10}.get(index, index)
    return BASE_TIME + timedelta(days=day, hours=index % 3)


@pytest.fixture
def logs(client, monkeypatch) -> list[dict]:
    """기체 3종 x 조종자 4종 x 프로젝트 3종을 엇갈리게 섞은 로그 14개 (올린 순서대로)."""
    uploaded = []
    for index in range(COUNT):
        name, vehicle = SOURCES[index % len(SOURCES)]
        pilot = PILOTS[index % len(PILOTS)]
        project = PROJECTS[(index // 2) % len(PROJECTS)]
        when = upload_time(index)
        monkeypatch.setattr(app_module, "utcnow", lambda when=when: when)
        # 앞부분만 잘라 올린다. 길이를 달리해 서로 다른 파일로 만든다 (기체 UUID는 앞쪽 정의 구간에 있다).
        content = sample_bytes(name)[: 120_001 + index * 13]
        fields = {key: value for key, value in (("pilot", pilot), ("project", project)) if value}
        response = upload(client, content, **fields)
        assert response.status_code == 201, response.text
        body = response.json()
        assert (body["vehicle_uuid"], body["pilot"], body["project"]) == (vehicle, pilot, project)
        assert body["uploaded_at"] == when.isoformat()
        uploaded.append(body)
    return uploaded


def expected_ids(logs, vehicle_uuid=None, pilot=None, project=None, uploaded_from=None, uploaded_to=None) -> set[str]:
    def matches(log: dict) -> bool:
        at = datetime.fromisoformat(log["uploaded_at"])
        return (
            (vehicle_uuid is None or log["vehicle_uuid"] == vehicle_uuid)
            and (pilot is None or log["pilot"] == pilot)
            and (project is None or log["project"] == project)
            and (uploaded_from is None or at >= uploaded_from)
            and (uploaded_to is None or at < uploaded_to)
        )

    return {log["log_id"] for log in logs if matches(log)}


def query(filters: dict) -> dict:
    params = {key: value for key, value in filters.items() if value is not None}
    for key in ("uploaded_from", "uploaded_to"):
        if key in params:
            params[key] = params[key].isoformat()
    return params


def fetch_pages(client, params: dict, page_size: int) -> tuple[list[dict], int]:
    """끝까지 페이지를 넘기며 모은다. 페이지마다 total, page, page_size 가 맞는지도 본다."""
    items = []
    total = None
    for page in range(1, COUNT + 3):
        response = client.get("/api/logs", params={**params, "page": page, "page_size": page_size})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["page"], body["page_size"]) == (page, page_size)
        assert total in (None, body["total"])
        total = body["total"]
        assert len(body["items"]) == min(page_size, max(total - (page - 1) * page_size, 0))
        if not body["items"]:
            break
        items.extend(body["items"])
    return items, total


FILTER_COMBINATIONS = [
    dict(zip(("vehicle_uuid", "pilot", "project", "uploaded_from", "uploaded_to"), values))
    for values in itertools.product(
        [None, VEHICLE_A, VEHICLE_B, "no-such-vehicle"],
        [None, "kim", "lee", "박 조종/a&b=c%"],
        [None, "alpha", "beta"],
        [None, upload_time(4), upload_time(6)],
        [None, upload_time(10), upload_time(12) + timedelta(microseconds=1)],
    )
]


def test_every_filter_combination_returns_exactly_the_matching_logs(client, logs):
    assert len(FILTER_COMBINATIONS) == 432
    non_empty = 0

    for filters in FILTER_COMBINATIONS:
        expected = expected_ids(logs, **filters)
        response = client.get("/api/logs", params={**query(filters), "page_size": 100})

        assert response.status_code == 200, (filters, response.text)
        body = response.json()
        assert {item["log_id"] for item in body["items"]} == expected, filters
        assert len(body["items"]) == len(expected), filters  # 같은 로그가 두 번 나오지 않는다
        assert body["total"] == len(expected), filters
        times = [item["uploaded_at"] for item in body["items"]]
        assert times == sorted(times, reverse=True), filters  # 최근에 올린 것부터
        non_empty += bool(expected)

    assert non_empty >= 100  # 조합 대부분이 빈 결과라서 통과하는 일이 없게


@pytest.mark.parametrize("page_size", [1, 2, 3, 5, 13, 14, 15, 100])
def test_pages_join_into_the_full_list_without_gaps_or_repeats(client, logs, page_size):
    """업로드 시각이 같은 로그가 페이지 경계에 걸려도 빠지거나 겹치지 않는다."""
    whole = client.get("/api/logs", params={"page_size": 100}).json()["items"]
    assert len(whole) == COUNT

    items, total = fetch_pages(client, {}, page_size)

    assert total == COUNT
    assert items == whole
    assert {item["log_id"] for item in items} == {log["log_id"] for log in logs}


@pytest.mark.parametrize("page_size, step", [(1, 7), (2, 3), (5, 2)])
def test_filters_and_pagination_combined(client, logs, page_size, step):
    """걸러 낸 결과를 페이지로 나눠 받아 이으면 한 번에 받은 것과 같다 (조합은 `step` 개마다 하나씩)."""
    checked = 0
    for filters in FILTER_COMBINATIONS[::step]:
        expected = expected_ids(logs, **filters)
        whole = client.get("/api/logs", params={**query(filters), "page_size": 100}).json()["items"]

        items, total = fetch_pages(client, query(filters), page_size)

        assert total == len(expected), filters
        assert items == whole, filters
        checked += 1
    assert checked >= 60


def test_period_bounds_are_inclusive_start_exclusive_end_with_equal_timestamps(client, logs):
    """6번과 7번 로그는 업로드 시각이 같다. 그 시각을 경계로 쓰면 둘이 함께 들어오거나 함께 빠진다."""
    shared = upload_time(6)
    pair = {logs[6]["log_id"], logs[7]["log_id"]}

    from_shared = client.get("/api/logs", params={"uploaded_from": shared.isoformat(), "page_size": 100}).json()
    to_shared = client.get("/api/logs", params={"uploaded_to": shared.isoformat(), "page_size": 100}).json()

    assert pair <= {item["log_id"] for item in from_shared["items"]}
    assert not pair & {item["log_id"] for item in to_shared["items"]}
    assert from_shared["total"] + to_shared["total"] == COUNT


def without_messages(log: dict) -> dict:
    """목록에 실리는 모양: 상세에서 `summary.messages` 만 뺀 것 (건수 `message_count` 는 남는다)."""
    summary = {key: value for key, value in log["summary"].items() if key != "messages"}
    return {**log, "summary": summary}


def test_list_items_equal_detail_responses_without_messages(client, logs):
    """목록 항목은 상세 응답에서 `summary.messages` 만 뺀 것과 같다."""
    items = client.get("/api/logs", params={"page_size": 100}).json()["items"]

    assert len(items) == COUNT
    for item in items:
        detail = client.get(f"/api/logs/{item['log_id']}").json()
        assert "messages" in detail["summary"]
        assert "messages" not in item["summary"]
        assert item["summary"]["message_count"] == detail["summary"]["message_count"]
        assert item == without_messages(detail)
    assert {item["log_id"]: item for item in items} == {log["log_id"]: without_messages(log) for log in logs}


def test_list_keeps_message_count_of_a_log_with_warnings(client):
    """경고가 있는 로그: 목록에는 건수만, 상세에는 문장까지."""
    uploaded = upload(client, sample_bytes("sample_px4_events.ulg")).json()
    assert len(uploaded["summary"]["messages"]) == 2

    (item,) = client.get("/api/logs").json()["items"]

    assert item["summary"]["message_count"] == 2
    assert "messages" not in item["summary"]
    assert client.get(f"/api/logs/{item['log_id']}").json()["summary"]["messages"] == uploaded["summary"]["messages"]
