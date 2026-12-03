"""pyulog로 뽑는 요약. 기대값은 샘플 로그를 pyulog로 직접 열어 확인한 값이다."""

import json
import multiprocessing.forkserver
import multiprocessing.util
import os
import struct
import time
import urllib.request
from pathlib import Path

import pytest

from flightlog import summary as summary_module
from flightlog.summary import MAX_RESULT_BYTES, NotULogError, stop_workers, summarize

from . import crafted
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
    "message_count",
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
    assert summaries[name].status == "ok"
    assert summary["message_count"] == len(summary["messages"])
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
    """event 토픽은 있지만 이벤트 정의가 들어 있지 않은 로그. pyulog 기본 동작은 정의를 내려받는다.

    내려받기 시도를 이 프로세스에서 잡아야 하므로 워커를 띄우지 않고 추출 함수를 직접 부른다.
    """

    attempts = []

    def refuse(url, *args, **kwargs):
        attempts.append(url)  # pyulog가 예외를 삼키므로 호출 자체를 기록한다
        raise OSError("네트워크 차단")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)

    summary, _ = summary_module._extract(str(sample_path("sample_logging_tagged_and_default_params.ulg")))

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
    result = summarize(path)
    elapsed = time.monotonic() - started

    summary, truncated = result
    assert summary == dict.fromkeys(SUMMARY_KEYS)
    assert truncated is True
    assert result.status == "timeout"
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


# --- 추출이 끝까지 가지 못한 경우: 상태와 파일 머리의 항목 --------------------------------------

IDENTITY = (
    crafted.info("ver_hw", b"TEST_HW"),
    crafted.info("sys_uuid", b"TESTUUID0001"),
    crafted.info("ver_sw", b"0123abcd"),
    crafted.info("ver_sw_release", struct.pack("<I", 0x010F00FF), "uint32_t"),
)
IDENTITY_ITEMS = {
    "vehicle_uuid": "TESTUUID0001",
    "hardware": "TEST_HW",
    "firmware_version": "v1.15.0",
    "firmware_git_hash": "0123abcd",
}
STATUS_FORMAT = crafted.format_definition("vehicle_status:uint64_t timestamp;uint8_t nav_state;")


def nan_flight_mode_log() -> bytes:
    """nav_state 가 실수 NaN 인 로그. 비행 모드를 정수로 바꾸다가 예외가 난다."""
    return crafted.ulog(
        *IDENTITY,
        crafted.format_definition("vehicle_status:uint64_t timestamp;float nav_state;"),
        crafted.subscription(0, "vehicle_status"),
        crafted.data(0, struct.pack("<Qf", 1_000_000, float("nan"))),
        crafted.data(0, struct.pack("<Qf", 2_000_000, 3.0)),
    )


def self_referential_log() -> bytes:
    """자기 자신을 필드로 갖는 형식. pyulog가 필드를 펼치다가 재귀 한도에 걸린다."""
    return crafted.ulog(
        *IDENTITY,
        crafted.format_definition("vehicle_status:uint64_t timestamp;vehicle_status inner;"),
        crafted.subscription(0, "vehicle_status"),
    )


def nested_array_log() -> bytes:
    """65535칸 배열을 세 겹으로 품은 형식. 펼치면 필드가 2.8e14 개다."""
    return crafted.ulog(
        *IDENTITY,
        crafted.format_definition("vehicle_status:uint64_t timestamp;b[65535] x;"),
        crafted.format_definition("b:c[65535] y;"),
        crafted.format_definition("c:d[65535] z;"),
        crafted.format_definition("d:uint8_t v;"),
        crafted.subscription(0, "vehicle_status"),
    )


def written(tmp_path, content: bytes) -> Path:
    path = tmp_path / "crafted.ulg"
    path.write_bytes(content)
    return path


def assert_only_identity(result, status: str) -> None:
    summary, truncated = result
    assert result.status == status
    assert truncated is True
    assert summary == {**dict.fromkeys(SUMMARY_KEYS), **IDENTITY_ITEMS}


@pytest.mark.parametrize("log", [nan_flight_mode_log, self_referential_log], ids=["nan", "self-reference"])
def test_exception_during_extraction_gives_status_failed_and_keeps_header_items(tmp_path, log):
    assert_only_identity(summarize(written(tmp_path, log())), "failed")


def test_event_definitions_that_cannot_be_decoded_give_status_failed(tmp_path):
    """pyulog는 이 오류를 삼키고 이벤트 없이 계속한다. 경고가 빠진 요약을 온전하다고 내면 안 된다."""
    content = sample_bytes("sample_px4_events.ulg")
    xz_magic = b"\xfd7zXZ\x00"
    assert content.count(xz_magic) == 1

    result = summarize(written(tmp_path, content.replace(xz_magic, b"broken")))

    assert result.status == "failed"
    assert tuple(result)[1] is True
    assert result[0]["hardware"] == "PX4_SITL"
    assert result[0]["messages"] is None


def test_hitting_the_memory_limit_gives_status_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_MEMORY_MB", "64")

    started = time.monotonic()
    result = summarize(written(tmp_path, nested_array_log()))

    assert_only_identity(result, "failed")
    assert time.monotonic() - started < 1.5  # 시간 제한(2초)이 아니라 메모리 상한에 걸린 것이다


def test_time_limit_after_the_header_keeps_header_items(tmp_path, short_time_limit):
    """정의 구간은 온전하고 데이터 구간이 쓰레기인 로그."""
    content = crafted.ulog(*IDENTITY, STATUS_FORMAT, crafted.subscription(0, "vehicle_status"), b"\xff" * 3_000_000)

    assert_only_identity(summarize(written(tmp_path, content)), "timeout")


def test_time_limit_inside_the_header_leaves_everything_null(tmp_path, short_time_limit):
    """정의 구간부터 쓰레기라서 머리를 읽는 단계도 끝나지 못한다. 그 뒤에 있는 정보는 쓰지 못한다."""
    content = crafted.ulog(b"\xff" * 3_000_000, *IDENTITY)

    result = summarize(written(tmp_path, content))

    assert result.status == "timeout"
    assert tuple(result) == (dict.fromkeys(SUMMARY_KEYS), True)


def test_log_without_any_trouble_has_header_items_and_status_ok(tmp_path):
    content = crafted.ulog(*IDENTITY, STATUS_FORMAT)

    result = summarize(written(tmp_path, content))

    assert result.status == "ok"
    assert tuple(result)[1] is False
    assert {key: result[0][key] for key in IDENTITY_ITEMS} == IDENTITY_ITEMS


# --- 워커가 보내는 결과 --------------------------------------------------------------------


def send_pickled_result(path, sender, time_limit, memory_limit):
    sender.send({"stage": "done", "summary": {}, "truncated": False})  # Connection.send 는 pickle 로 보낸다


def send_oversized_result(path, sender, time_limit, memory_limit):
    sender.send_bytes(b" " * (MAX_RESULT_BYTES + 1))


def send_nan_result(path, sender, time_limit, memory_limit):
    sender.send_bytes(b'{"stage": "done", "summary": {"max_altitude_m": NaN}, "truncated": false}')


def send_unsafe_vehicle_uuid(path, sender, time_limit, memory_limit):
    for stage in ({"stage": "header", "items": UNSAFE_ITEMS}, {"stage": "done", "summary": UNSAFE_ITEMS, "truncated": 0}):
        sender.send_bytes(json.dumps(stage).encode())


def send_unsafe_vehicle_uuid_then_fail(path, sender, time_limit, memory_limit):
    for stage in ({"stage": "header", "items": UNSAFE_ITEMS}, {"stage": "failed"}):
        sender.send_bytes(json.dumps(stage).encode())


UNSAFE_ITEMS = {"vehicle_uuid": "../../../evil", "hardware": "TEST_HW", "not_a_summary_item": 1}


@pytest.mark.parametrize("worker", [send_unsafe_vehicle_uuid, send_unsafe_vehicle_uuid_then_fail])
def test_vehicle_uuid_from_the_worker_is_checked_again(monkeypatch, worker):
    """저장 경로에 쓰이는 값이다. 워커가 걸러 보내기로 되어 있지만 받는 쪽도 믿지 않는다."""
    monkeypatch.setattr(summary_module, "_extract_into", worker)

    summary, _ = summarize(sample_path("sample_log_small.ulg"))

    assert summary == {**dict.fromkeys(SUMMARY_KEYS), "hardware": "TEST_HW"}


@pytest.mark.parametrize(
    "worker, error",
    [(send_pickled_result, ValueError), (send_oversized_result, OSError), (send_nan_result, ValueError)],
)
def test_result_that_is_not_bounded_json_is_refused(monkeypatch, worker, error):
    """워커가 장악되어 약속과 다른 것을 보내도 받는 쪽은 JSON으로만, 정한 크기까지만 읽는다."""
    monkeypatch.setattr(summary_module, "_extract_into", worker)

    with pytest.raises(error):
        summarize(sample_path("sample_log_small.ulg"))


class RecordingSender:
    def __init__(self):
        self.sent = []

    def send_bytes(self, data):
        self.sent.append(data)


def test_worker_sends_json_bytes():
    sender = RecordingSender()

    summary_module._send(sender, {"stage": "header", "items": {"hardware": "하드웨어"}})

    assert [json.loads(data) for data in sender.sent] == [{"stage": "header", "items": {"hardware": "하드웨어"}}]


@pytest.mark.parametrize("value", ["x" * MAX_RESULT_BYTES, float("nan"), float("inf")], ids=["huge", "nan", "inf"])
def test_worker_reports_failure_instead_of_a_result_it_cannot_send(value):
    sender = RecordingSender()

    summary_module._send(sender, {"stage": "done", "summary": {"max_altitude_m": value}})

    assert [json.loads(data) for data in sender.sent] == [{"stage": "failed"}]


def report_confinement(sender, memory_limit):
    """워커 안에서 `_confine` 을 건 뒤에 보이는 환경 변수와, 상한보다 큰 메모리를 잡을 수 있는지를 알린다."""
    summary_module._confine(memory_limit)
    try:
        bytearray(2 * memory_limit)
        allocated = True
    except MemoryError:
        allocated = False
    within_limit = len(bytearray(memory_limit // 4))
    sender.send((sorted(os.environ), allocated, within_limit))


def test_worker_is_confined(monkeypatch):
    """워커에는 저장소 키와 DB 주소가 보이지 않고, 메모리는 시작할 때보다 상한만큼만 더 쓸 수 있다."""
    secrets = ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "FLIGHTLOG_DATABASE_URL"]
    for name in secrets:
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("FLIGHTLOG_TEST_CANARY", "kept-out-too")
    monkeypatch.setenv("UNRELATED_SETTING", "stays")
    stop_workers()  # 워커는 forkserver의 환경을 물려받는다. 위 값들이 든 환경으로 다시 뜨게 한다
    memory_limit = 64 * 1024 * 1024
    receiver, sender = summary_module._WORKERS.Pipe(duplex=False)
    worker = summary_module._WORKERS.Process(target=report_confinement, args=(sender, memory_limit))
    try:
        worker.start()
        sender.close()
        names, allocated_over_limit, allocated_within_limit = receiver.recv()
        worker.join()
    finally:
        stop_workers()  # 비밀값을 물려받은 forkserver를 남기지 않는다

    assert not [name for name in names if name.startswith(("AWS_", "FLIGHTLOG_"))]
    assert "UNRELATED_SETTING" in names
    assert allocated_over_limit is False
    assert allocated_within_limit == memory_limit // 4


def test_extraction_worker_is_started_confined(tmp_path, monkeypatch):
    """`summarize` 가 띄우는 워커가 실제로 그 제한 아래에서 돈다: 상한을 낮추면 같은 입력의 결과가 달라진다."""
    path = written(tmp_path, nested_array_log())
    monkeypatch.setenv("FLIGHTLOG_SUMMARY_SECONDS_BASE", "0.5")
    assert summarize(path).status == "timeout"  # 기본 상한(768 MB)에서는 시간 제한이 먼저 온다

    monkeypatch.setenv("FLIGHTLOG_SUMMARY_MEMORY_MB", "16")
    assert summarize(path).status == "failed"


# --- 요약에 싣는 글자 ---------------------------------------------------------------------


def test_messages_are_capped_and_counted(tmp_path):
    warnings = [crafted.logged(i * 1000, b"warning %d" % i) for i in range(250)]
    content = crafted.ulog(STATUS_FORMAT, *warnings, crafted.logged(5, b"just info", level=6))

    summary, truncated = summarize(written(tmp_path, content))

    assert truncated is False
    assert summary["message_count"] == 250
    texts = [message["text"] for message in summary["messages"]]
    assert texts == [f"warning {i}" for i in range(100)] + [f"warning {i}" for i in range(150, 250)]


def test_message_cap_is_not_applied_at_exactly_the_cap(tmp_path):
    warnings = [crafted.logged(i * 1000, b"warning %d" % i) for i in range(200)]

    summary, _ = summarize(written(tmp_path, crafted.ulog(STATUS_FORMAT, *warnings)))

    assert summary["message_count"] == 200
    assert [message["text"] for message in summary["messages"]] == [f"warning {i}" for i in range(200)]


def test_message_text_is_cleaned_and_cut(tmp_path):
    content = crafted.ulog(
        STATUS_FORMAT,
        crafted.logged(1000, b"motor\x00 failure"),
        crafted.logged(2000, b"x" * 2000),
    )

    summary, _ = summarize(written(tmp_path, content))

    assert [message["text"] for message in summary["messages"]] == ["motor failure", "x" * 500]


def test_header_strings_are_cleaned_and_cut(tmp_path):
    content = crafted.ulog(
        crafted.info("ver_hw", b"PX4\x00_FMU\x00"),
        crafted.info("ver_sw", b"a" * 300),
        crafted.info("sys_uuid", b"UUID0001"),
        STATUS_FORMAT,
    )

    summary, _ = summarize(written(tmp_path, content))

    assert summary["hardware"] == "PX4_FMU"
    assert summary["firmware_git_hash"] == "a" * 100
    assert summary["vehicle_uuid"] == "UUID0001"


@pytest.mark.parametrize(
    "sys_uuid",
    [b"../../../evil", b"with space", b"a/b", b"nul\x00inside", b"x" * 65, "한글".encode()],
    ids=["dots", "space", "slash", "nul", "too-long", "non-ascii"],
)
def test_vehicle_uuid_that_is_not_a_plain_identifier_is_null(tmp_path, sys_uuid):
    content = crafted.ulog(crafted.info("sys_uuid", sys_uuid), crafted.info("ver_hw", b"TEST_HW"), STATUS_FORMAT)

    summary, _ = summarize(written(tmp_path, content))

    assert summary["vehicle_uuid"] is None
    assert summary["hardware"] == "TEST_HW"


# --- 덧붙인 데이터 ------------------------------------------------------------------------


def test_log_cut_where_its_last_appended_data_starts_is_flagged_truncated(tmp_path):
    """덧붙인 데이터가 있다고 알린 위치에서 정확히 끝난 파일. 메시지 중간에서 끊긴 곳은 없다."""
    content = sample_bytes("sample_appended_multiple.ulg")
    last_offset = 469_281  # 플래그 메시지에 적힌 마지막 덧붙임 위치 (pyulog로 확인)

    _, truncated = summarize(written(tmp_path, content[:last_offset]))

    assert truncated is True


# --- 서비스를 내릴 때 --------------------------------------------------------------------


def test_stop_workers_leaves_no_forkserver_or_temp_dir_and_workers_start_again():
    summarize(sample_path("sample_log_small.ulg"))
    forkserver_pid = multiprocessing.forkserver._forkserver._forkserver_pid
    temp_dir = Path(multiprocessing.util.get_temp_dir())
    assert forkserver_pid and temp_dir.is_dir()

    stop_workers()

    with pytest.raises(ProcessLookupError):
        os.kill(forkserver_pid, 0)
    assert not temp_dir.exists()

    summary, truncated = summarize(sample_path("sample_log_small.ulg"))
    assert summary["hardware"] and truncated is False


def test_stop_workers_before_any_extraction_does_nothing():
    stop_workers()
    stop_workers()
