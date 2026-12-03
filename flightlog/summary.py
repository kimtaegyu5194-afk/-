"""ULog 파일에서 요약을 뽑는다. 파일 해석은 pyulog가 한다.

로그에 토픽이나 필드가 없어서 구할 수 없는 항목은 `None` 으로 둔다.

올라온 파일은 믿을 수 없는 입력이다. pyulog는 손상된 구간을 1바이트씩 건너뛰느라 몇 분씩 걸릴 수
있고, 조작된 로그는 메모리를 한없이 쓰게 만들 수 있다. 그래서 추출은 별도 프로세스(워커)에서
하고, 워커에는 메모리 상한을 걸며, 시간 제한을 넘으면 워커를 죽인다.
"""

import json
import math
import multiprocessing
import multiprocessing.forkserver
import multiprocessing.util
import os
import re
import resource
import signal
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from pyulog import ULog
from pyulog.exceptions import ULogException
from pyulog.px4_events import PX4Events

from .config import summary_memory_limit, summary_time_limit

# 요약에 쓰는 토픽만 읽는다. 큰 로그를 통째로 메모리에 올리지 않기 위해서다.
TOPICS = [
    "vehicle_status",
    "vehicle_local_position",
    "vehicle_land_detected",
    "battery_status",
    "vehicle_gps_position",
    "sensor_gps",
    "event",
]

# 파일 머리(정의 구간)만 읽어도 나오는 항목. 추출이 끝까지 가지 못해도 여기까지 읽었으면 채운다.
HEADER_KEYS = ("vehicle_uuid", "hardware", "firmware_version", "firmware_git_hash")
SUMMARY_KEYS = HEADER_KEYS + (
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
)

# vehicle_status.nav_state 값의 이름. PX4 버전에 따라 뜻이 달라진 번호(6~9, 11)는 넣지 않았고,
# 표에 없는 번호는 "nav_state_<번호>" 로 낸다.
FLIGHT_MODE_NAMES = {
    0: "Manual",
    1: "Altitude",
    2: "Position",
    3: "Mission",
    4: "Loiter",
    5: "Return",
    10: "Acro",
    12: "Descend",
    13: "Termination",
    14: "Offboard",
    15: "Stabilized",
    16: "Rattitude",
    17: "Takeoff",
    18: "Land",
    19: "Follow Target",
    20: "Precision Land",
    21: "Orbit",
    22: "VTOL Takeoff",
}

WARNING_LEVELS = {"EMERGENCY", "ALERT", "CRITICAL", "ERROR", "WARNING"}

# 로그에서 온 글자는 믿을 수 없다. 기체 UUID는 저장 경로에도 쓰이므로 이 꼴일 때만 받아들이고,
# 나머지 문자열은 NUL을 빼고 길이를 자른다.
SAFE_VEHICLE_UUID = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_INFO_CHARS = 100
MAX_MESSAGE_CHARS = 500
# 요약에 싣는 메시지 수. 넘으면 앞쪽 절반과 뒤쪽 절반을 남기고, 전체 건수는 message_count 에 둔다.
MAX_MESSAGES = 200
# 워커가 보내는 결과 하나의 최대 크기. 메시지 200건이 모두 가장 길어도 이 안에 든다.
MAX_RESULT_BYTES = 1024 * 1024

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# 워커는 forkserver에서 갈라져 나온다. 서버 프로세스는 스레드를 쓰므로 직접 fork 하지 않는다.
# forkserver가 이 모듈(numpy, pyulog 포함)을 미리 불러 두어서 갈라져 나오는 데 수 ms면 된다.
_WORKERS = multiprocessing.get_context("forkserver")
_WORKERS.set_forkserver_preload(["__main__", __name__])
_ORPHAN_GRACE_SECONDS = 5
# 워커에게 필요 없는 환경 변수. 저장소 키와 DB 주소가 여기에 든다.
_SECRET_ENV_PREFIXES = ("AWS_", "FLIGHTLOG_")
_FAILED = {"stage": "failed"}


class NotULogError(Exception):
    """ULog로 해석할 수 없는 파일."""


class Extraction(tuple):
    """`summarize` 의 결과. `(요약, 잘림 여부)` 로 풀리고, `status` 는 추출이 어떻게 끝났는지다.

    - `ok`: 끝까지 뽑았다.
    - `timeout`: 시간 제한에 걸렸다.
    - `failed`: 추출 도중 예외가 났다 (메모리 상한에 걸린 경우 포함).

    `ok` 가 아니면 잘림 여부는 `True` 이고, 요약은 파일 머리에서 읽은 항목 말고는 `None` 이다.
    """

    status: str

    def __new__(cls, summary: dict, truncated: bool, status: str):
        self = super().__new__(cls, (summary, truncated))
        self.status = status
        return self


def summarize(path: Path) -> Extraction:
    """요약을 뽑는다. ULog가 아니면 `NotULogError`.

    시간 제한(`config.summary_time_limit`)을 넘거나 추출이 실패해도 예외를 내지 않고 그 사실을
    `Extraction.status` 에 담아 돌려준다. 손상된 로그도 원본은 보관할 수 있게 하기 위해서다.
    워커가 결과 없이 죽은 경우(밖에서 죽임 등)만 `RuntimeError` 다.

    multiprocessing으로 프로세스를 띄우므로, 스크립트에서 직접 부를 때는 multiprocessing의 규칙대로
    `if __name__ == "__main__":` 아래에서 불러야 한다.
    """
    time_limit = summary_time_limit(os.path.getsize(path))
    receiver, sender = _WORKERS.Pipe(duplex=False)
    worker = _WORKERS.Process(
        target=_extract_into, args=(str(path), sender, time_limit, summary_memory_limit()), daemon=True
    )
    worker.start()
    sender.close()  # 워커만 쥐고 있어야, 워커가 죽었을 때 받는 쪽이 알 수 있다
    deadline = time.monotonic() + time_limit
    header: dict = {}
    worker_is_done = False
    try:
        while True:
            if not receiver.poll(max(deadline - time.monotonic(), 0)):
                return _unfinished(header, "timeout")
            try:
                message = json.loads(receiver.recv_bytes(maxlength=MAX_RESULT_BYTES), parse_constant=_not_json)
            except EOFError:
                worker_is_done = True
                raise RuntimeError("요약 추출 프로세스가 결과 없이 끝났다") from None
            if message["stage"] != "header":
                worker_is_done = True
                break
            header = message["items"]
    finally:
        if not worker_is_done:  # 제한을 넘겼거나 약속과 다른 것을 보낸 워커
            worker.kill()
        worker.join()
        receiver.close()

    if message["stage"] == "not_ulog":
        raise NotULogError(message["detail"])
    if message["stage"] == "failed":
        return _unfinished(header, "failed")
    return Extraction(_received(message["summary"]), bool(message["truncated"]), "ok")


def _unfinished(header: dict, status: str) -> Extraction:
    return Extraction(_received({key: header.get(key) for key in HEADER_KEYS}), True, status)


def _received(items: dict) -> dict:
    """워커가 보낸 항목 가운데 요약에 드는 것만 받는다. 없는 항목은 `None`.

    기체 UUID는 저장 경로에 쓰이므로 워커가 걸러 보냈더라도 여기서 다시 확인한다.
    """
    summary = {key: items.get(key) for key in SUMMARY_KEYS}
    summary["vehicle_uuid"] = _plain_identifier(summary["vehicle_uuid"])
    return summary


def _plain_identifier(value) -> str | None:
    return value if isinstance(value, str) and SAFE_VEHICLE_UUID.fullmatch(value) else None


def _not_json(constant: str):
    raise ValueError(f"JSON에 없는 값이다: {constant}")


def stop_workers() -> None:
    """forkserver를 내리고 그 소켓이 놓인 multiprocessing 임시 폴더를 지운다. 서비스를 내릴 때 부른다.

    multiprocessing은 이 정리를 인터프리터가 정상 종료할 때 하는데, uvicorn은 SIGTERM을 받으면
    정리 단계를 건너뛰고 끝난다. 다시 `summarize` 를 부르면 forkserver는 새로 뜬다.
    공개된 정리 함수가 없어서 multiprocessing 안쪽 함수 둘을 쓴다 (표준 라이브러리 테스트가 쓰는 것).
    """
    multiprocessing.forkserver._forkserver._stop()
    multiprocessing.util._run_finalizers()


def _extract_into(path: str, sender, time_limit: float, memory_limit: int) -> None:
    """워커의 본문. 파일 머리에서 읽은 항목을 먼저 보내고, 이어서 전체 결과를 보낸다.

    결과는 JSON 바이트로 보낸다. 파일을 읽지 못하는 오류(`OSError`)는 입력 탓이 아니므로 워커를
    그대로 끝내서 부른 쪽이 서버 오류로 다루게 한다.
    """
    # 제한을 넘으면 부른 쪽이 죽인다. 부른 쪽이 먼저 죽어서 그러지 못할 때에도 혼자 남아 계속
    # 돌지 않게, 조금 뒤에 스스로 끝나도록 알람을 걸어 둔다 (SIGALRM의 기본 동작은 종료).
    signal.alarm(math.ceil(time_limit) + _ORPHAN_GRACE_SECONDS)
    unconfined = resource.getrlimit(resource.RLIMIT_AS)
    _confine(memory_limit)
    trace = None
    try:
        _send(sender, {"stage": "header", "items": _header_items(path)})
        summary, truncated = _extract(path)
        result = {"stage": "done", "summary": summary, "truncated": truncated}
    except NotULogError as error:
        result = {"stage": "not_ulog", "detail": str(error)}
    except OSError:
        raise
    except Exception:
        # 여기서는 새로 만드는 것을 줄인다. 메모리 상한에 걸려 온 것일 수 있고, 예외가 쥐고 있는
        # 큰 객체들은 이 블록을 나가야 풀린다.
        result = _FAILED
        try:
            trace = traceback.format_exc()
        except MemoryError:
            pass
    # 메모리 상한에 걸려서 온 경우에도 결과는 보낼 수 있게 상한을 푼다. 로그 해석은 이미 끝났다.
    resource.setrlimit(resource.RLIMIT_AS, unconfined)
    if trace:
        print(trace, file=sys.stderr)
    _send(sender, result)


def _confine(memory_limit: int) -> None:
    """워커에서 비밀값이 든 환경 변수를 지우고, 지금보다 `memory_limit` 바이트까지만 더 쓰게 한다.

    상한은 주소 공간(RLIMIT_AS)에 건다. 시작할 때 이미 잡혀 있는 주소 공간은 기계마다 달라서
    (코어 수에 따라 수백 MB 차이) 지금 크기에 더하는 방식으로 정한다. 리눅스의 /proc 을 읽는다.
    """
    for name in [name for name in os.environ if name.startswith(_SECRET_ENV_PREFIXES)]:
        del os.environ[name]
    pages = int(Path("/proc/self/statm").read_text().split()[0])
    limit = pages * resource.getpagesize() + memory_limit
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    resource.setrlimit(resource.RLIMIT_AS, (limit, hard))


def _send(sender, message: dict) -> None:
    """결과를 JSON으로 보낸다. JSON으로 쓸 수 없거나(NaN, 무한대) 너무 크면 실패했다고 보낸다."""
    try:
        data = json.dumps(message, allow_nan=False).encode()
        if len(data) > MAX_RESULT_BYTES:
            raise ValueError(f"{len(data)} 바이트")
    except ValueError as error:
        print(f"요약 결과를 보낼 수 없다: {error}", file=sys.stderr)
        data = json.dumps(_FAILED).encode()
    sender.send_bytes(data)


class _ReadTracker:
    """pyulog에 넘기는 파일 래퍼. 있어야 할 데이터가 파일에 없었는지 본다.

    pyulog는 메시지마다 머리 3바이트를 읽고 이어서 본문을 읽는다. 온전한 파일은 머리를 읽으려
    할 때 정확히 0바이트가 돌아오며 끝난다. 그 밖에 요청한 것보다 적게 읽힌 적이 있으면 메시지
    중간에서 파일이 끝난 것이다. (pyulog의 `file_corruption` 은 데이터 구간이 잘린 것을 알려 주지 않는다.)

    `moved_to_end` 는 파일 끝이나 그 너머로 옮겨 간 적이 있는지다. 덧붙인 데이터가 있다고 알린
    로그에서 그랬다면, 알린 위치에 데이터가 없는 것이다.
    """

    _HEADER_SIZE = 3

    def __init__(self, file):
        self._file = file
        self._size = os.fstat(file.fileno()).st_size
        self.missing_data = False
        self.moved_to_end = False

    def read(self, size):
        data = self._file.read(size)
        if len(data) < size and not (size == self._HEADER_SIZE and not data):
            self.missing_data = True
        return data

    def seek(self, *args):
        position = self._file.seek(*args)
        if position >= self._size:
            self.moved_to_end = True
        return position

    def tell(self):
        return self._file.tell()

    def close(self):
        self._file.close()


def _header_items(path: str) -> dict:
    try:
        return _identity(ULog(path, parse_header_only=True))
    except ULogException as error:
        raise NotULogError(str(error)) from error


def _extract(path: str) -> tuple[dict, bool]:
    with open(path, "rb") as file:
        tracker = _ReadTracker(file)
        try:
            ulog = ULog(tracker, TOPICS)
        except ULogException as error:
            raise NotULogError(str(error)) from error

    max_altitude, max_speed = _max_altitude_and_speed(ulog)
    landed = _state_durations(ulog, "vehicle_land_detected", "landed")
    messages, message_count = _warning_messages(ulog)
    summary = {
        **_identity(ulog),
        "start_time_utc": _start_time_utc(ulog),
        "log_duration_s": _log_duration(ulog),
        "flight_time_s": None if landed is None else landed.get(0, 0.0),
        "flight_modes": _flight_modes(ulog),
        "max_altitude_m": max_altitude,
        "max_speed_m_s": max_speed,
        "min_battery_voltage_v": _min_battery_voltage(ulog),
        "messages": messages,
        "message_count": message_count,
        "dropout_count": len(ulog.dropouts),
        "dropout_duration_s": sum(d.duration for d in ulog.dropouts) / 1000,
    }
    truncated = (
        tracker.missing_data
        # 형식 정의가 하나도 없으면 로그 내용이 시작되기도 전에 끝난 파일이다 (머리 16바이트뿐인 파일 등).
        or not ulog.message_formats
        or (ulog.has_data_appended and tracker.moved_to_end)
    )
    return summary, truncated


def _identity(ulog: ULog) -> dict:
    """파일 머리의 정보 메시지에서 나오는 항목 (`HEADER_KEYS`)."""
    return {
        "vehicle_uuid": _plain_identifier(ulog.msg_info_dict.get("sys_uuid")),
        "hardware": _info_text(ulog, "ver_hw"),
        "firmware_version": _firmware_version(ulog),
        "firmware_git_hash": _info_text(ulog, "ver_sw"),
    }


def _dataset(ulog: ULog, name: str, *fields: str):
    """토픽의 첫 인스턴스. 로그에 토픽이 없거나 `fields` 가운데 없는 필드가 있으면 `None`."""
    try:
        dataset = ulog.get_dataset(name)
    except (KeyError, IndexError, ValueError):
        return None
    return dataset if all(field in dataset.data for field in fields) else None


def _info_text(ulog: ULog, key: str) -> str | None:
    value = ulog.msg_info_dict.get(key)
    if not isinstance(value, str):
        return None
    return _clean(value, MAX_INFO_CHARS) or None


def _clean(text: str, max_chars: int) -> str:
    return text.replace("\x00", "").strip()[:max_chars]


def _firmware_version(ulog: ULog) -> str | None:
    """`ver_sw_release` 를 "v1.11.2" 꼴로. 정식 릴리스가 아니면 종류를 괄호로 붙인다."""
    if not isinstance(ulog.msg_info_dict.get("ver_sw_release"), int):
        return None
    major, minor, patch, kind = ulog.get_version_info()
    if kind == 255:
        suffix = ""
    elif kind >= 192:
        suffix = " (RC)"
    elif kind >= 128:
        suffix = " (beta)"
    elif kind >= 64:
        suffix = " (alpha)"
    else:
        suffix = " (dev)"
    return f"v{major}.{minor}.{patch}{suffix}"


def _start_time_utc(ulog: ULog) -> str | None:
    """GPS가 준 UTC 시각으로 로그 시작 시각을 구한다. GPS 시각이 없으면 `None`.

    로그의 타임스탬프는 부팅 뒤 흐른 시간이라 그것만으로는 날짜를 알 수 없다.
    """
    for name in ("vehicle_gps_position", "sensor_gps"):
        gps = _dataset(ulog, name, "timestamp", "time_utc_usec")
        if gps is None:
            continue
        utc = gps.data["time_utc_usec"]
        with_time = np.nonzero(utc)[0]
        if len(with_time) == 0:
            continue
        first = with_time[0]
        since_start = int(gps.data["timestamp"][first]) - ulog.start_timestamp
        try:
            return (_EPOCH + timedelta(microseconds=int(utc[first]) - since_start)).isoformat()
        except OverflowError:  # 손상된 로그의 터무니없는 시각
            continue
    return None


def _log_duration(ulog: ULog) -> float | None:
    """기록 시간(초). 읽어 들인 토픽에 데이터가 하나도 없으면 알 수 없다."""
    if ulog.last_timestamp <= ulog.start_timestamp:
        return None
    return _seconds(ulog.last_timestamp - ulog.start_timestamp)


def _state_durations(ulog: ULog, topic: str, field: str) -> dict[int, float] | None:
    """`field` 값별로 그 값이 유지된 시간(초)을 더한다.

    첫 값은 로그 시작부터, 마지막 값은 로그 끝까지 유지된 것으로 본다.
    """
    dataset = _dataset(ulog, topic, "timestamp", field)
    if dataset is None:
        return None
    changes = [(int(t), int(value)) for t, value in dataset.list_value_changes(field)]
    if not changes:
        return None
    starts = [ulog.start_timestamp] + [t for t, _ in changes[1:]]
    ends = starts[1:] + [ulog.last_timestamp]
    durations: dict[int, float] = {}
    for (_, value), start, end in zip(changes, starts, ends):
        durations[value] = durations.get(value, 0.0) + max(end - start, 0) / 1e6
    return {value: round(seconds, 3) for value, seconds in durations.items()}


def _flight_modes(ulog: ULog) -> dict[str, float] | None:
    durations = _state_durations(ulog, "vehicle_status", "nav_state")
    if durations is None:
        return None
    return {
        FLIGHT_MODE_NAMES.get(mode, f"nav_state_{mode}"): seconds
        for mode, seconds in durations.items()
    }


def _max_altitude_and_speed(ulog: ULog) -> tuple[float | None, float | None]:
    """`vehicle_local_position` 에서 최대 고도(로컬 원점 기준, m)와 최대 속력(3차원, m/s).

    추정기가 유효하다고 표시한 구간만 쓴다. 유효한 구간이 없으면 `None`.
    """
    position = _dataset(ulog, "vehicle_local_position")
    if position is None:
        return None, None
    data = position.data
    max_altitude = max_speed = None
    if "z" in data:
        max_altitude = _valid_max(data, -data["z"], ["z_valid"])  # z는 아래쪽이 양수
    if all(name in data for name in ("vx", "vy", "vz")):
        speed = np.sqrt(data["vx"] ** 2 + data["vy"] ** 2 + data["vz"] ** 2)
        max_speed = _valid_max(data, speed, ["v_xy_valid", "v_z_valid"])
    return max_altitude, max_speed


def _valid_max(data: dict, values: np.ndarray, flag_names: list[str]) -> float | None:
    mask = np.isfinite(values)
    for name in flag_names:
        if name in data:
            mask &= data[name] != 0
    return round(float(values[mask].max()), 3) if mask.any() else None


def _min_battery_voltage(ulog: ULog) -> float | None:
    """첫 번째 배터리의 최저 전압(V). 연결되지 않았거나 0 이하인 표본은 뺀다."""
    battery = _dataset(ulog, "battery_status")
    if battery is None:
        return None
    data = battery.data
    voltage = data.get("voltage_v", data.get("voltage_filtered_v"))
    if voltage is None:
        return None
    mask = np.isfinite(voltage) & (voltage > 0)
    if "connected" in data:
        mask &= data["connected"] != 0
    return round(float(voltage[mask].min()), 3) if mask.any() else None


class _Events(PX4Events):
    """pyulog는 로그에 든 이벤트 정의를 풀다가 난 예외를 삼키고 이벤트가 없는 것처럼 계속한다
    (메모리 상한에 걸린 경우도 그렇다). 그러면 경고가 빠진 요약이 온전한 것으로 나가므로,
    삼켜지기 전에 예외를 기억해 둔다.
    """

    failure: Exception | None = None

    def _get_event_parser(self, ulog: ULog):
        try:
            return super()._get_event_parser(ulog)
        except Exception as error:
            self.failure = error
            raise


def _warning_messages(ulog: ULog) -> tuple[list[dict], int]:
    """경고 이상 수준의 메시지와, 수준과 무관하게 failsafe 를 언급하는 메시지. `(목록, 전체 건수)`.

    목록은 `MAX_MESSAGES` 건까지다. 넘으면 시간순으로 앞쪽 절반과 뒤쪽 절반을 남긴다
    (사고 직전의 메시지가 잘려 나가지 않게).
    """
    events = _Events()
    # pyulog 기본 동작은 로그에 이벤트 정의가 없으면 인터넷에서 내려받는다. 그러지 않게 막는다.
    # 정의가 없는 로그의 이벤트는 "[Unknown event with ID ...]" 로 나온다.
    events.set_default_json_definitions_cb(lambda _already_loaded: None)
    logged_events = events.get_logged_events(ulog)
    if events.failure is not None:
        raise events.failure

    # PX4는 이벤트로도 보내는 문장의 끝에 탭을 붙여 기록한다. 이벤트를 문장으로 풀 수 있으면
    # 그쪽만 써서 같은 내용이 두 번 나오지 않게 한다.
    events_have_text = bool(logged_events) and "metadata_events" in ulog.msg_info_multiple_dict
    found = [(int(t), level, text) for t, level, text in logged_events]
    logged = list(ulog.logged_messages)
    for tagged in ulog.logged_messages_tagged.values():
        logged.extend(tagged)
    for message in logged:
        if events_have_text and message.message.endswith("\t"):
            continue
        found.append((message.timestamp, message.log_level_str(), message.message))

    selected = sorted(
        (t, level, text) for t, level, text in found if level in WARNING_LEVELS or "failsafe" in text.lower()
    )
    kept = selected
    if len(selected) > MAX_MESSAGES:
        kept = selected[: MAX_MESSAGES // 2] + selected[-(MAX_MESSAGES // 2) :]
    messages = [
        {"time_s": _seconds(t - ulog.start_timestamp), "level": level, "text": _clean(text, MAX_MESSAGE_CHARS)}
        for t, level, text in kept
    ]
    return messages, len(selected)


def _seconds(microseconds: int) -> float:
    return round(microseconds / 1e6, 3)
