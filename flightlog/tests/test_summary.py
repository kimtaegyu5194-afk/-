"""pyulog로 뽑는 요약. 기대값은 샘플 로그를 pyulog로 직접 열어 확인한 값이다."""

import os
import time
import urllib.request

import pytest

from flightlog import summary as summary_module
from flightlog.summary import NotULogError, summarize

from .conftest import SAMPLE_NAMES, sample_bytes, sample_path

SUMMARY_KEYS = {
    "vehicle_uuid",
    "hardware",
    "firmware_version",
    "firmware_git_hash",
    "start_time_utc",
    "log_duration_s",
    "flight_time_s",
    "flight_modes",
    "max_altitude_m",
    "max_speed_m_s",
    "min_battery_voltage_v",
    "messages",
    "dropout_count",
    "dropout_duration_s",
}


@pytest.fixture(scope="module")
def summaries():
    return {name: summarize(sample_path(name)) for name in SAMPLE_NAMES}


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_every_sample_yields_a_complete_summary(summaries, name):
    summary, truncated = summaries[name]

    assert set(summary) == SUMMARY_KEYS
    assert truncated is False
    assert summary["hardware"]
    assert summary["firmware_git_hash"]
    assert summary["log_duration_s"] > 0
    assert summary["flight_modes"]
    assert isinstance(summary["messages"], list)


def test_old_log_without_topics_has_null_items(summaries):
    """2017년경 로그: GPS, 배터리, 착륙 감지 토픽과 기체 UUID, 릴리스 버전이 없다."""
    summary, _ = summaries["sample.ulg"]

    assert summary["vehicle_uuid"] is None
    assert summary["firmware_version"] is None
    assert summary["start_time_utc"] is None
    assert summary["flight_time_s"] is None
    assert summary["min_battery_voltage_v"] is None
    assert summary["max_speed_m_s"] is None  # 속도 추정이 유효한 구간이 없다
    assert summary["hardware"] == "AUAV_X21"
    assert summary["firmware_git_hash"] == "fd483321a5cf50ead91164356d15aa474643aa73"
    assert summary["log_duration_s"] == pytest.approx(68.9, abs=0.1)
    assert summary["flight_modes"] == {"Manual": pytest.approx(68.9, abs=0.1)}
    assert summary["max_altitude_m"] == pytest.approx(-0.094, abs=0.001)


def test_old_log_errors_and_dropouts(summaries):
    summary, _ = summaries["sample.ulg"]

    assert [m["level"] for m in summary["messages"]] == ["ERROR"] * 4
    assert summary["messages"][0] == {
        "time_s": pytest.approx(45.716, abs=0.001),
        "level": "ERROR",
        "text": "[sensors] no barometer found on /dev/baro0 (2)",
    }
    assert summary["dropout_count"] == 4
    assert summary["dropout_duration_s"] == pytest.approx(0.119)


def test_vehicle_uuid_hardware_and_firmware(summaries):
    summary, _ = summaries["sample_appended.ulg"]
    assert summary["vehicle_uuid"] == "004F00413335510D30383336"
    assert summary["hardware"] == "PX4FMU_V4"
    assert summary["firmware_version"] == "v1.6.0 (dev)"
    assert summary["firmware_git_hash"] == "f54a6c2999e1e2fcbf56dd89de06b615b4186a6e"

    summary, _ = summaries["sample_appended_multiple.ulg"]
    assert summary["vehicle_uuid"] == "0035002B3434511732343031"
    assert summary["hardware"] == "PX4FMU_V4PRO"

    summary, _ = summaries["sample_log_small.ulg"]
    assert summary["vehicle_uuid"] == "000600000000383638393239510d0035002d"
    assert summary["hardware"] == "CUBEPILOT_CUBEORANGE"
    assert summary["firmware_version"] == "v1.11.2 (dev)"

    summary, _ = summaries["sample_px4_events.ulg"]
    assert summary["vehicle_uuid"] is None
    assert summary["hardware"] == "PX4_SITL"
    assert summary["firmware_version"] == "v1.15.0 (dev)"


def test_warning_messages(summaries):
    summary, _ = summaries["sample_appended.ulg"]
    assert summary["messages"] == [
        {
            "time_s": pytest.approx(6.804, abs=0.001),
            "level": "WARNING",
            "text": "[commander_tests] Not ready to fly: Sensors not set up correctly",
        }
    ]
    assert summary["dropout_count"] == 1
    assert summary["dropout_duration_s"] == pytest.approx(0.010)

    # INFO 수준 메시지만 있는 로그는 빈 목록
    assert summaries["sample_log_small.ulg"][0]["messages"] == []
    assert summaries["sample_logging_tagged_and_default_params.ulg"][0]["messages"] == []


def test_battery_minimum_voltage(summaries):
    assert summaries["sample_log_small.ulg"][0]["min_battery_voltage_v"] == pytest.approx(
        23.336, abs=0.001
    )
    assert summaries["sample_px4_events.ulg"][0]["min_battery_voltage_v"] == pytest.approx(
        15.748, abs=0.001
    )
    # battery_status 토픽이 없는 로그
    assert summaries["sample_appended_multiple.ulg"][0]["min_battery_voltage_v"] is None


def test_start_time_comes_from_gps_utc(summaries):
    """파일 이름이 2024-03-18/14_49_10.ulg 인 SITL 로그."""
    assert summaries["sample_px4_events.ulg"][0]["start_time_utc"] == "2024-03-18T14:49:10.346000+00:00"
    assert summaries["sample_logging_tagged_and_default_params.ulg"][0]["start_time_utc"].startswith(
        "2022-04-29T08:45:27"
    )
    assert summaries["sample_log_small.ulg"][0]["start_time_utc"].startswith("2021-04-21T06:30:58")
    # GPS 토픽이 없는 로그
    assert summaries["sample_appended.ulg"][0]["start_time_utc"] is None


def test_flight_time_is_time_in_the_air(summaries):
    """vehicle_land_detected.landed 가 0인 구간의 합."""
    assert summaries["sample_px4_events.ulg"][0]["flight_time_s"] == pytest.approx(11.392, abs=0.001)
    assert summaries["sample_log_small.ulg"][0]["flight_time_s"] == pytest.approx(1.149, abs=0.001)
    # 내내 착륙 상태인 로그
    assert summaries["sample_appended.ulg"][0]["flight_time_s"] == 0.0


def test_log_duration_ignores_outlier_timestamp(summaries):
    """sample_log_small 은 mission 토픽 하나의 타임스탬프가 1194초로 튄다. 실제 기록은 6.5초."""
    assert summaries["sample_log_small.ulg"][0]["log_duration_s"] == pytest.approx(6.5, abs=0.1)


def test_flight_mode_durations(summaries):
    summary, _ = summaries["sample_px4_events.ulg"]

    assert summary["flight_modes"] == {
        "Loiter": pytest.approx(14.936 + 0.840 + 0.992, abs=0.001),
        "Takeoff": pytest.approx(6.360, abs=0.001),
        "Return": pytest.approx(8.004, abs=0.001),
    }
    assert sum(summary["flight_modes"].values()) == pytest.approx(summary["log_duration_s"], abs=0.01)


def test_max_altitude_and_speed(summaries):
    summary, _ = summaries["sample_px4_events.ulg"]

    assert summary["max_altitude_m"] == pytest.approx(2.159, abs=0.001)
    assert summary["max_speed_m_s"] == pytest.approx(1.035, abs=0.001)


def test_events_are_decoded_without_duplicates(summaries):
    """이벤트 정의가 로그에 들어 있는 로그: 경고는 2건이고, 이벤트와 겹치는 문장은 한 번만 나온다."""
    summary, _ = summaries["sample_px4_events.ulg"]

    assert summary["messages"] == [
        {
            "time_s": pytest.approx(1.568, abs=0.001),
            "level": "WARNING",
            "text": "[health_and_arming_checks] Preflight: GPS fix too low",
        },
        {
            "time_s": pytest.approx(8.504, abs=0.001),
            "level": "WARNING",
            "text": "[health_and_arming_checks] Preflight: GPS fix too low",
        },
    ]


def test_event_decoding_never_downloads_definitions(monkeypatch):
    """event 토픽은 있지만 이벤트 정의가 들어 있지 않은 로그. pyulog 기본 동작은 정의를 내려받는다."""

    attempts = []

    def refuse(url, *args, **kwargs):
        attempts.append(url)  # pyulog가 예외를 삼키므로 호출 자체를 기록한다
        raise OSError("네트워크 차단")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)

    summary, _ = summarize(sample_path("sample_logging_tagged_and_default_params.ulg"))

    assert attempts == []
    assert summary["messages"] == []


def test_topic_without_expected_field_yields_null(tmp_path):
    """토픽은 있지만 필드 이름이 다른 로그 (형식 정의의 필드 이름을 같은 길이로 바꿔 만든다)."""
    content = sample_bytes("sample_px4_events.ulg")
    renamed = content.replace(b"uint8_t nav_state;", b"uint8_t nav_statx;")
    assert renamed != content
    path = tmp_path / "renamed.ulg"
    path.write_bytes(renamed)

    summary, truncated = summarize(path)

    assert summary["flight_modes"] is None
    assert summary["flight_time_s"] == pytest.approx(11.392, abs=0.001)
    assert summary["max_altitude_m"] == pytest.approx(2.159, abs=0.001)
    assert truncated is False


def test_topic_without_timestamp_field_does_not_fail(tmp_path):
    """손상된 로그를 흉내 낸다: 토픽 하나의 timestamp 필드 이름이 깨져 있다."""
    content = sample_bytes("sample_px4_events.ulg")
    renamed = content.replace(
        b"vehicle_land_detected:uint64_t timestamp;", b"vehicle_land_detected:uint64_t timestamq;"
    )
    assert renamed != content
    path = tmp_path / "renamed.ulg"
    path.write_bytes(renamed)

    summary, _ = summarize(path)

    assert summary["flight_time_s"] is None
    assert summary["hardware"] == "PX4_SITL"


@pytest.mark.parametrize("name", SAMPLE_NAMES)
def test_log_cut_in_the_middle_is_flagged_truncated(tmp_path, name):
    content = sample_bytes(name)
    cut = tmp_path / "cut.ulg"
    cut.write_bytes(content[: len(content) // 2 + 1])

    summary, truncated = summarize(cut)

    assert truncated is True
    assert set(summary) == SUMMARY_KEYS


def test_log_cut_in_the_definitions_is_flagged_truncated(tmp_path):
    cut = tmp_path / "cut.ulg"
    cut.write_bytes(sample_bytes("sample.ulg")[:100])

    summary, truncated = summarize(cut)

    assert truncated is True
    assert summary["log_duration_s"] is None
    assert summary["flight_modes"] is None
    assert summary["max_altitude_m"] is None


@pytest.mark.parametrize(
    "content",
    [b"", b"ULog", b"this is not a ULog file, just some text\n" * 10, b"\x00" * 4096],
    ids=["empty", "short-header", "text", "zeros"],
)
def test_non_ulog_content_raises(tmp_path, content):
    path = tmp_path / "not-a-log.ulg"
    path.write_bytes(content)

    with pytest.raises(NotULogError):
        summarize(path)


# --- 머리만 있는 파일, 시간 제한 ----------------------------------------------------------

ULOG_HEADER = sample_bytes("sample.ulg")[:16]


def test_header_only_file_is_flagged_truncated(tmp_path):
    """머리 16바이트는 맞지만 정의도 데이터도 없는 파일. 온전한 로그가 아니다."""
    path = tmp_path / "header-only.ulg"
    path.write_bytes(ULOG_HEADER)

    summary, truncated = summarize(path)

    assert truncated is True
    assert summary["hardware"] is None


def slow_log(tmp_path):
    """제한이 없으면 요약에 10초쯤 걸리는 파일: 머리 뒤가 0xFF 3 MB."""
    path = tmp_path / "slow.ulg"
    path.write_bytes(ULOG_HEADER + b"\xff" * 3_000_000)
    return path


@pytest.fixture
def short_time_limit(monkeypatch):
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_BASE", "0.3")
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_PER_MB", "0.01")


def test_extraction_over_time_limit_yields_null_summary_flagged_truncated(tmp_path, short_time_limit):
    path = slow_log(tmp_path)

    started = time.monotonic()
    summary, truncated = summarize(path)
    elapsed = time.monotonic() - started

    assert summary == dict.fromkeys(SUMMARY_KEYS)
    assert truncated is True
    assert elapsed < 5


def test_extraction_over_time_limit_is_really_stopped(tmp_path, short_time_limit, monkeypatch):
    """제한을 넘긴 추출 프로세스가 남아서 CPU를 계속 쓰면 안 된다."""
    worker_pids = []
    real_process = summary_module._WORKERS.Process

    def recording_process(*args, **kwargs):
        process = real_process(*args, **kwargs)
        real_start = process.start

        def start():
            del process.start  # 프로세스 객체가 워커로 넘어갈 때 이 함수가 딸려 가지 않게
            real_start()
            worker_pids.append(process.pid)

        process.start = start
        return process

    monkeypatch.setattr(summary_module._WORKERS, "Process", recording_process)

    summarize(slow_log(tmp_path))

    assert len(worker_pids) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(worker_pids[0], 0)


def test_time_limit_does_not_affect_intact_logs(short_time_limit):
    """0.3초 남짓한 제한에서도 온전한 4 MB 샘플은 요약이 나온다."""
    summary, truncated = summarize(sample_path("sample.ulg"))

    assert truncated is False
    assert summary["hardware"] == "AUAV_X21"


def test_worker_failure_is_an_error_not_a_null_summary(tmp_path):
    """추출 프로세스가 결과 없이 죽은 것(여기서는 파일 대신 폴더를 줘서)은 시간 제한과 구별한다."""
    with pytest.raises(RuntimeError):
        summarize(tmp_path)
