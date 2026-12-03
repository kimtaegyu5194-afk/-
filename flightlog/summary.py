"""ULog 파일에서 요약을 뽑는다. 파일 해석은 pyulog가 한다.

로그에 토픽이나 필드가 없어서 구할 수 없는 항목은 `None` 으로 둔다.

올라온 파일은 믿을 수 없는 입력이고, pyulog는 손상된 구간을 1바이트씩 건너뛰느라 몇 분씩 걸릴 수
있다. 그래서 추출은 별도 프로세스에서 하고, 시간 제한을 넘으면 그 프로세스를 죽인다.
"""

import math
import multiprocessing
import os
import signal
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from pyulog import ULog
from pyulog.exceptions import ULogException
from pyulog.px4_events import PX4Events

from .config import summary_time_limit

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

SUMMARY_KEYS = (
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

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# 추출 프로세스는 forkserver에서 갈라져 나온다. 서버 프로세스는 스레드를 쓰므로 직접 fork 하지
# 않는다. forkserver가 이 모듈(numpy, pyulog 포함)을 미리 불러 두어서 갈라져 나오는 데 수 ms면 된다.
_WORKERS = multiprocessing.get_context("forkserver")
_WORKERS.set_forkserver_preload(["__main__", __name__])
_ORPHAN_GRACE_SECONDS = 5


class NotULogError(Exception):
    """ULog로 해석할 수 없는 파일."""


def summarize(path: Path) -> tuple[dict, bool]:
    """`(요약, 잘림 여부)` 를 돌려준다. ULog가 아니면 `NotULogError`.

    시간 제한(`config.summary_time_limit`)을 넘으면 추출을 멈추고, 모든 항목이 `None` 인 요약과
    잘림 여부 `True` 를 돌려준다. 손상된 로그도 원본은 보관할 수 있게 하기 위해서다.

    multiprocessing으로 프로세스를 띄우므로, 스크립트에서 직접 부를 때는 multiprocessing의 규칙대로
    `if __name__ == "__main__":` 아래에서 불러야 한다.
    """
    time_limit = summary_time_limit(os.path.getsize(path))
    receiver, sender = _WORKERS.Pipe(duplex=False)
    worker = _WORKERS.Process(target=_extract_into, args=(str(path), sender, time_limit), daemon=True)
    worker.start()
    sender.close()  # 워커만 쥐고 있어야, 워커가 죽었을 때 받는 쪽이 알 수 있다
    try:
        if not receiver.poll(time_limit):
            worker.kill()
            return dict.fromkeys(SUMMARY_KEYS), True
        try:
            outcome, value = receiver.recv()
        except EOFError:
            raise RuntimeError("요약 추출 프로세스가 결과 없이 끝났다") from None
    finally:
        worker.join()
        receiver.close()
    if outcome == "not_ulog":
        raise NotULogError(value)
    return value


def _extract_into(path: str, sender, time_limit: float) -> None:
    """추출 프로세스의 본문. 결과를 `sender` 로 보낸다. 그 밖의 오류는 프로세스를 끝낸다."""
    # 제한을 넘으면 부른 쪽이 죽인다. 부른 쪽이 먼저 죽어서 그러지 못할 때에도 혼자 남아 계속
    # 돌지 않게, 조금 뒤에 스스로 끝나도록 알람을 걸어 둔다 (SIGALRM의 기본 동작은 종료).
    signal.alarm(math.ceil(time_limit) + _ORPHAN_GRACE_SECONDS)
    try:
        result = ("ok", _extract(path))
    except NotULogError as error:
        result = ("not_ulog", str(error))
    sender.send(result)


class _ReadTracker:
    """pyulog에 넘기는 파일 래퍼. 있어야 할 데이터가 파일에 없었는지 본다.

    pyulog는 메시지마다 머리 3바이트를 읽고 이어서 본문을 읽는다. 온전한 파일은 머리를 읽으려
    할 때 정확히 0바이트가 돌아오며 끝난다. 그 밖에 요청한 것보다 적게 읽힌 적이 있으면 메시지
    중간에서 파일이 끝난 것이다. 파일 끝 너머로 옮겨 가려 한 적이 있으면, 파일 머리가 알린
    덧붙인 데이터의 위치보다 파일이 짧은 것이다.
    (pyulog의 `file_corruption` 은 데이터 구간이 잘린 것을 알려 주지 않는다.)
    """

    _HEADER_SIZE = 3

    def __init__(self, file):
        self._file = file
        self._size = os.fstat(file.fileno()).st_size
        self.missing_data = False

    def read(self, size):
        data = self._file.read(size)
        if len(data) < size and not (size == self._HEADER_SIZE and not data):
            self.missing_data = True
        return data

    def seek(self, *args):
        position = self._file.seek(*args)
        if position > self._size:
            self.missing_data = True
        return position

    def tell(self):
        return self._file.tell()

    def close(self):
        self._file.close()


def _extract(path: str) -> tuple[dict, bool]:
    with open(path, "rb") as file:
        tracker = _ReadTracker(file)
        try:
            ulog = ULog(tracker, TOPICS)
        except ULogException as error:
            raise NotULogError(str(error)) from error

    max_altitude, max_speed = _max_altitude_and_speed(ulog)
    landed = _state_durations(ulog, "vehicle_land_detected", "landed")
    summary = {
        "vehicle_uuid": _info_text(ulog, "sys_uuid"),
        "hardware": _info_text(ulog, "ver_hw"),
        "firmware_version": _firmware_version(ulog),
        "firmware_git_hash": _info_text(ulog, "ver_sw"),
        "start_time_utc": _start_time_utc(ulog),
        "log_duration_s": _log_duration(ulog),
        "flight_time_s": None if landed is None else landed.get(0, 0.0),
        "flight_modes": _flight_modes(ulog),
        "max_altitude_m": max_altitude,
        "max_speed_m_s": max_speed,
        "min_battery_voltage_v": _min_battery_voltage(ulog),
        "messages": _warning_messages(ulog),
        "dropout_count": len(ulog.dropouts),
        "dropout_duration_s": sum(d.duration for d in ulog.dropouts) / 1000,
    }
    # 형식 정의가 하나도 없으면 로그 내용이 시작되기도 전에 끝난 파일이다 (머리 16바이트뿐인 파일 등).
    truncated = tracker.missing_data or not ulog.message_formats
    return summary, truncated


def _dataset(ulog: ULog, name: str, *fields: str):
    """토픽의 첫 인스턴스. 로그에 토픽이 없거나 `fields` 가운데 없는 필드가 있으면 `None`."""
    try:
        dataset = ulog.get_dataset(name)
    except (KeyError, IndexError, ValueError):
        return None
    return dataset if all(field in dataset.data for field in fields) else None


def _info_text(ulog: ULog, key: str) -> str | None:
    value = ulog.msg_info_dict.get(key)
    return value if isinstance(value, str) and value else None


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


def _warning_messages(ulog: ULog) -> list[dict]:
    """경고 이상 수준의 메시지와, 수준과 무관하게 failsafe 를 언급하는 메시지."""
    events = PX4Events()
    # pyulog 기본 동작은 로그에 이벤트 정의가 없으면 인터넷에서 내려받는다. 그러지 않게 막는다.
    # 정의가 없는 로그의 이벤트는 "[Unknown event with ID ...]" 로 나온다.
    events.set_default_json_definitions_cb(lambda _already_loaded: None)
    logged_events = events.get_logged_events(ulog)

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

    return [
        {"time_s": _seconds(t - ulog.start_timestamp), "level": level, "text": text.strip()}
        for t, level, text in sorted(found)
        if level in WARNING_LEVELS or "failsafe" in text.lower()
    ]


def _seconds(microseconds: int) -> float:
    return round(microseconds / 1e6, 3)
