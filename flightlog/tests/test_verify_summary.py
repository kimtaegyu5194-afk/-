"""독립 검증: 요약 값, 잘린 로그 판정, 토픽 없는 로그.

요약의 기준값은 서비스 코드를 거치지 않고 구한다 (`verify_helpers.reference_values`: pyulog로
토픽을 전부 읽어 계산, 그리고 pyulog CLI `ulog_info` 의 출력).
"""

import re
import struct
import subprocess
import sys

import pytest
from pyulog import ULog

from flightlog.summary import TOPICS, summarize

from .conftest import SAMPLE_NAMES, sample_bytes, sample_path, stored_files, upload
from .verify_helpers import (
    appended_offsets,
    message_boundaries,
    mid_message_cuts,
    reference_values,
)

# vehicle_status.nav_state 번호의 이름 (PX4 메시지 정의). 샘플에 나오는 것만.
MODE_NAMES = {0: "Manual", 4: "Loiter", 5: "Return", 17: "Takeoff"}


@pytest.fixture(scope="module")
def summaries():
    return {name: summarize(sample_path(name))[0] for name in SAMPLE_NAMES}


@pytest.fixture(scope="module")
def references():
    return {name: reference_values(sample_path(name)) for name in SAMPLE_NAMES}


# --- 요약 값: pyulog로 직접 구한 값과 대조 ----------------------------------------------


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_identity_items_match_pyulog(summaries, references, name):
    summary, reference = summaries[name], references[name]

    assert summary["vehicle_uuid"] == reference["vehicle_uuid"]
    assert summary["hardware"] == reference["hardware"]
    assert summary["firmware_git_hash"] == reference["firmware_git_hash"]


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_dropouts_match_pyulog(summaries, references, name):
    summary, reference = summaries[name], references[name]

    assert summary["dropout_count"] == reference["dropout_count"]
    assert summary["dropout_duration_s"] == pytest.approx(reference["dropout_duration_s"], abs=1e-6)


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_max_altitude_and_speed_match_pyulog(summaries, references, name):
    summary, reference = summaries[name], references[name]

    assert reference["max_altitude_m"] is not None  # 샘플 6종 모두 고도 추정이 유효한 구간이 있다
    assert summary["max_altitude_m"] == pytest.approx(reference["max_altitude_m"], abs=0.001)
    if reference["max_speed_m_s"] is None:  # 수평 속도 추정이 유효한 표본이 하나도 없는 로그
        assert summary["max_speed_m_s"] is None
    else:
        assert summary["max_speed_m_s"] == pytest.approx(reference["max_speed_m_s"], abs=0.001)


def test_only_the_gps_flight_sample_has_a_max_speed(references):
    """기준값 쪽 점검: 속도가 나오는 샘플이 실제로 하나는 있어야 위 대조가 의미가 있다."""
    with_speed = [name for name in SAMPLE_NAMES if references[name]["max_speed_m_s"] is not None]

    assert with_speed == ["sample_px4_events.ulg"]


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_battery_minimum_voltage_matches_pyulog(summaries, references, name):
    summary, reference = summaries[name], references[name]

    if reference["min_battery_voltage_v"] is None:
        assert summary["min_battery_voltage_v"] is None
    else:
        assert summary["min_battery_voltage_v"] == pytest.approx(
            reference["min_battery_voltage_v"], abs=0.001
        )


def test_battery_reference_covers_both_cases(references):
    without_battery = [n for n in SAMPLE_NAMES if references[n]["min_battery_voltage_v"] is None]

    assert without_battery == ["sample.ulg", "sample_appended_multiple.ulg"]


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_flight_time_matches_land_detector(summaries, references, name):
    """비행 시간 = vehicle_land_detected.landed 가 0인 구간의 합. 토픽이 없으면 null."""
    summary, reference = summaries[name], references[name]

    if reference["flight_time_s"] is None:
        assert summary["flight_time_s"] is None
        return
    # 샘플은 모두 착륙 상태로 끝나므로 마지막 표본 뒤의 시간을 어떻게 세는지는 값에 영향이 없다.
    assert reference["landed_at_end"] is True
    assert summary["flight_time_s"] == pytest.approx(reference["flight_time_s"], abs=0.001)


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_flight_mode_durations_match_vehicle_status(summaries, references, name):
    """비행 모드별 시간. 기준값은 vehicle_status 표본 사이의 시간을 nav_state 별로 더한 것이다.

    서비스는 마지막 모드를 로그 끝까지 이어진 것으로 세므로 마지막 모드만 그만큼(1초 미만) 길 수 있다.
    """
    summary, reference = summaries[name], references[name]
    between_samples = reference["mode_seconds_between_samples"]
    assert between_samples is not None
    last_mode = MODE_NAMES[reference["last_mode"]]

    assert set(summary["flight_modes"]) == {MODE_NAMES[mode] for mode in between_samples}
    for mode, seconds in between_samples.items():
        reported = summary["flight_modes"][MODE_NAMES[mode]]
        if MODE_NAMES[mode] == last_mode:
            assert seconds - 0.001 <= reported <= seconds + 1.0
        else:
            assert reported == pytest.approx(seconds, abs=0.001)


@pytest.mark.parametrize("name", [n for n in SAMPLE_NAMES if n != "sample_log_small.ulg"])
def test_log_duration_is_close_to_full_log_duration(summaries, references, name):
    """기록 시간은 토픽 전부를 읽어 구한 값과 0.15초 안에서 같다.

    sample_log_small 은 뺐다: mission 토픽 표본 하나의 타임스탬프가 1174초로 튀어 `ulog_info` 는
    19분 34초라고 하지만 나머지 토픽은 모두 6.5초에서 끝난다 (서비스 값 6.5초가 실제 기록에 맞다).
    """
    assert summaries[name]["log_duration_s"] == pytest.approx(
        references[name]["full_duration_s"], abs=0.15
    )


# --- 요약 값: pyulog CLI(ulog_info) 출력과 대조 ----------------------------------------


def ulog_info_output(name: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", "from pyulog.info import main; main()", str(sample_path(name))],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return result.stdout


def info_value(output: str, key: str) -> str | None:
    found = re.search(rf"^ {key}: (.*)$", output, flags=re.MULTILINE)
    return found.group(1) if found else None


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_summary_matches_ulog_info_cli(summaries, name):
    output = ulog_info_output(name)
    summary = summaries[name]

    assert summary["vehicle_uuid"] == info_value(output, "sys_uuid")
    assert summary["hardware"] == info_value(output, "ver_hw")
    assert summary["firmware_git_hash"] == info_value(output, "ver_sw")

    dropouts = re.search(r"^Dropouts: count: (\d+), total duration: ([\d.]+) s", output, flags=re.MULTILINE)
    if dropouts is None:
        assert "No Dropouts" in output
        assert (summary["dropout_count"], summary["dropout_duration_s"]) == (0, 0.0)
    else:
        assert summary["dropout_count"] == int(dropouts.group(1))
        # ulog_info 는 합계를 소수 첫째 자리까지만 찍는다
        assert summary["dropout_duration_s"] == pytest.approx(float(dropouts.group(2)), abs=0.05)


# --- 경고·failsafe 메시지 ---------------------------------------------------------------


def logged_message(level: str, timestamp: int, text: str) -> bytes:
    """ULog 'L'(문자열 로그) 메시지 하나. `level` 은 '0'(EMERGENCY) ~ '7'(DEBUG)."""
    payload = struct.pack("<BQ", ord(level), timestamp) + text.encode()
    return struct.pack("<HB", len(payload), ord("L")) + payload


def test_failsafe_message_is_listed_even_at_info_level(tmp_path):
    """명세: 경고·failsafe 메시지. 경고 수준이 아니어도 failsafe 를 말하는 문장은 요약에 나와야 한다."""
    content = sample_bytes("sample_log_small.ulg")  # 원본에는 경고 이상 메시지가 없다
    start = ULog(str(sample_path("sample_log_small.ulg"))).start_timestamp
    extra = (
        logged_message("6", start + 1_000_000, "[commander] Failsafe enabled: no datalink")
        + logged_message("6", start + 2_000_000, "[commander] Takeoff detected again")
        + logged_message("2", start + 3_000_000, "[battery] Dangerously low battery")
        + logged_message("7", start + 4_000_000, "[debug] nothing to see")
    )
    path = tmp_path / "with-messages.ulg"
    path.write_bytes(content + extra)

    summary, truncated = summarize(path)

    assert truncated is False
    assert summary["messages"] == [
        {"time_s": 1.0, "level": "INFO", "text": "[commander] Failsafe enabled: no datalink"},
        {"time_s": 3.0, "level": "CRITICAL", "text": "[battery] Dangerously low battery"},
    ]


# --- 잘린 로그 판정 ----------------------------------------------------------------------


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_intact_sample_is_not_flagged_truncated(name):
    assert summarize(sample_path(name))[1] is False


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_log_cut_inside_a_message_is_flagged_at_every_position(tmp_path, name):
    """머리 직후, 정의 구간, 데이터 구간 여러 곳, 마지막 1~3바이트만 빠진 경우까지."""
    content = sample_bytes(name)
    cuts = mid_message_cuts(content)
    assert len(cuts) >= 10
    path = tmp_path / "cut.ulg"

    not_flagged = []
    for cut in cuts:
        path.write_bytes(content[:cut])
        _, truncated = summarize(path)
        if truncated is not True:
            not_flagged.append(cut)

    assert not_flagged == []


@pytest.mark.parametrize("name", ["sample_appended_multiple.ulg", "sample_log_small.ulg", "sample_px4_events.ulg"])
def test_cut_log_upload_is_accepted_and_flagged_at_several_positions(client, name):
    content = sample_bytes(name)
    cuts = mid_message_cuts(content)

    for cut in (cuts[0], cuts[3], cuts[4], cuts[8], cuts[-1]):
        response = upload(client, content[:cut])

        assert response.status_code == 201, (cut, response.text)
        body = response.json()
        assert body["truncated"] is True, cut
        assert body["size_bytes"] == cut
        assert client.get(f"/api/logs/{body['log_id']}").json()["truncated"] is True
        assert client.get(f"/api/logs/{body['log_id']}/file").content == content[:cut]

    intact = upload(client, content)
    assert intact.status_code == 201
    assert intact.json()["truncated"] is False


def test_log_shorter_than_its_declared_appended_data_is_flagged_truncated(tmp_path):
    """파일 머리의 FLAG_BITS 가 '434369 바이트 위치부터 덧붙인 데이터가 있다'고 알리는 로그.

    그 위치보다 앞에서, 메시지 경계에 딱 맞게 잘린 파일은 메시지가 끊기지는 않았어도 잘린 로그다.
    """
    content = sample_bytes("sample_appended_multiple.ulg")
    first_appended = appended_offsets(content)[0]
    cut = max(b for b in message_boundaries(content) if b < first_appended - 10_000)
    path = tmp_path / "cut-before-appended.ulg"
    path.write_bytes(content[:cut])

    _, truncated = summarize(path)

    assert truncated is True


# --- 토픽 없는 로그 ----------------------------------------------------------------------

TOPIC_ITEMS = [
    "start_time_utc",
    "log_duration_s",
    "flight_time_s",
    "flight_modes",
    "max_altitude_m",
    "max_speed_m_s",
    "min_battery_voltage_v",
]


def without_summary_topics(name: str, tmp_path) -> bytes:
    """샘플에서 요약에 쓰는 토픽(GPS, 배터리, 위치, 상태 등)을 모두 뺀 로그를 pyulog로 다시 쓴다."""
    every_topic = {dataset.name for dataset in ULog(str(sample_path(name))).data_list}
    kept = sorted(every_topic - set(TOPICS))
    assert kept and len(kept) < len(every_topic)
    path = tmp_path / f"stripped-{name}"
    ULog(str(sample_path(name)), kept).write_ulog(str(path))
    remaining = {dataset.name for dataset in ULog(str(path)).data_list}
    assert remaining and not remaining & set(TOPICS)
    return path.read_bytes()


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_log_without_any_summary_topic_uploads_with_null_items(client, storage_dir, tmp_path, references, name):
    response = upload(client, without_summary_topics(name, tmp_path))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["truncated"] is False
    summary = body["summary"]
    assert {item: summary[item] for item in TOPIC_ITEMS} == dict.fromkeys(TOPIC_ITEMS)
    # 토픽과 상관없는 항목은 그대로 나온다
    assert summary["hardware"] == references[name]["hardware"]
    assert summary["vehicle_uuid"] == references[name]["vehicle_uuid"]
    assert summary["dropout_count"] == references[name]["dropout_count"]
    assert isinstance(summary["messages"], list)
    assert client.get(f"/api/logs/{body['log_id']}").json()["summary"] == summary
    assert len(stored_files(storage_dir)) == 1


def test_sample_without_gps_and_battery_has_json_null_in_api_response(client):
    """GPS·배터리·착륙 감지 토픽이 없는 2017년 로그를 올리면 JSON `null` 이 온다 (오류가 아니다)."""
    response = upload(client, sample_bytes("sample.ulg"))

    assert response.status_code == 201, response.text
    assert '"start_time_utc":null' in response.text
    assert '"min_battery_voltage_v":null' in response.text
    assert '"flight_time_s":null' in response.text
    summary = response.json()["summary"]
    assert summary["flight_modes"] == {"Manual": pytest.approx(68.9, abs=0.1)}
    assert summary["max_altitude_m"] == pytest.approx(-0.094, abs=0.001)
