"""독립 검증 테스트(test_verify_*.py)가 같이 쓰는 도구.

서비스 코드(`flightlog.summary`)를 거치지 않고 ULog 바이트와 pyulog 만으로 기준값을 구한다.
"""

import struct
from pathlib import Path

import numpy as np
from pyulog import ULog

HEADER_SIZE = 16
# ULog 파일 머리: 매직 7바이트 + 버전 1바이트 + 시작 타임스탬프 8바이트. 뒤에 아무것도 없다.
BARE_HEADER = b"ULog\x01\x12\x35" + b"\x01" + struct.pack("<Q", 112_500_176)

# 정의 구간이 끝나고 데이터 구간이 시작됨을 알리는 메시지 종류.
_DATA_SECTION_TYPES = (b"A", b"L", b"C")


def message_boundaries(content: bytes) -> list[int]:
    """메시지가 끝나는(다음 메시지가 시작하는) 파일 위치를 차례로 돌려준다. 첫 값은 16(머리 끝)."""
    position = HEADER_SIZE
    boundaries = [position]
    while position + 3 <= len(content):
        (size,) = struct.unpack_from("<H", content, position)
        if position + 3 + size > len(content):
            break
        position += 3 + size
        boundaries.append(position)
    return boundaries


def data_section_start(content: bytes) -> int:
    """정의 구간 다음, 첫 데이터 구간 메시지가 시작하는 위치."""
    for boundary in message_boundaries(content):
        if content[boundary + 2 : boundary + 3] in _DATA_SECTION_TYPES:
            return boundary
    raise AssertionError("데이터 구간을 찾지 못했다")


def appended_offsets(content: bytes) -> list[int]:
    """FLAG_BITS 메시지가 알려 주는 덧붙인 데이터의 시작 위치들 (없으면 빈 목록)."""
    size, kind = struct.unpack_from("<HB", content, HEADER_SIZE)
    if chr(kind) != "B" or size < 40:
        return []
    return [offset for offset in struct.unpack_from("<3Q", content, HEADER_SIZE + 3 + 16) if offset]


def mid_message_cuts(content: bytes) -> list[int]:
    """메시지 한가운데를 자르는 위치 여러 개: 머리 직후, 정의 구간, 데이터 구간 여러 곳, 파일 끝 근처."""
    boundaries = set(message_boundaries(content))
    start = data_section_start(content)
    length = len(content)
    wanted = [
        HEADER_SIZE + 1,  # 메시지 머리 3바이트 가운데 1바이트만
        HEADER_SIZE + 2,
        HEADER_SIZE + 4,  # 첫 메시지 본문 1바이트
        start // 2,  # 정의 구간 한가운데
        start + 1,  # 첫 데이터 구간 메시지의 머리 1바이트
        start + 2,
        length // 10,
        length // 4,
        length // 2,
        3 * length // 4,
        length - 3,
        length - 2,
        length - 1,  # 마지막 1바이트만 빠진 파일
    ]
    cuts = []
    for cut in wanted:
        while cut in boundaries:  # 우연히 메시지 경계면 한 바이트 앞으로
            cut -= 1
        if HEADER_SIZE < cut < length and cut not in cuts:
            cuts.append(cut)
    return cuts


def _first(ulog: ULog, name: str):
    try:
        return ulog.get_dataset(name)
    except (KeyError, IndexError):
        return None


def reference_values(path: Path) -> dict:
    """pyulog로 토픽을 전부 읽어 요약 항목의 기준값을 구한다. 구할 수 없는 항목은 None."""
    ulog = ULog(str(path))
    start = ulog.start_timestamp
    reference = {
        "vehicle_uuid": ulog.msg_info_dict.get("sys_uuid"),
        "hardware": ulog.msg_info_dict.get("ver_hw"),
        "firmware_git_hash": ulog.msg_info_dict.get("ver_sw"),
        "dropout_count": len(ulog.dropouts),
        "dropout_duration_s": sum(dropout.duration for dropout in ulog.dropouts) / 1000,
        "full_duration_s": (ulog.last_timestamp - start) / 1e6,
        "max_altitude_m": None,
        "max_speed_m_s": None,
        "min_battery_voltage_v": None,
        "flight_time_s": None,
        "mode_seconds_between_samples": None,
        "last_mode": None,
        "landed_at_end": None,
    }

    position = _first(ulog, "vehicle_local_position")
    if position is not None:
        data = position.data
        z_ok = data["z_valid"] != 0
        if z_ok.any():
            reference["max_altitude_m"] = float((-data["z"][z_ok]).max())
        v_ok = (data["v_xy_valid"] != 0) & (data["v_z_valid"] != 0)
        if v_ok.any():
            speed = np.sqrt(data["vx"] ** 2 + data["vy"] ** 2 + data["vz"] ** 2)
            reference["max_speed_m_s"] = float(speed[v_ok].max())

    battery = _first(ulog, "battery_status")
    if battery is not None:
        voltage = battery.data["voltage_v"]
        reference["min_battery_voltage_v"] = float(voltage[voltage > 0].min())

    land = _first(ulog, "vehicle_land_detected")
    if land is not None:
        times = [max(int(t), start) for t in land.data["timestamp"]]
        landed = [int(value) for value in land.data["landed"]]
        airborne = sum(
            times[i + 1] - times[i] for i in range(len(times) - 1) if landed[i] == 0
        )
        reference["flight_time_s"] = airborne / 1e6
        reference["landed_at_end"] = landed[-1] != 0

    status = _first(ulog, "vehicle_status")
    if status is not None:
        times = [max(int(t), start) for t in status.data["timestamp"]]
        modes = [int(value) for value in status.data["nav_state"]]
        seconds: dict[int, float] = {}
        for i in range(len(times) - 1):
            seconds[modes[i]] = seconds.get(modes[i], 0.0) + (times[i + 1] - times[i]) / 1e6
        seconds.setdefault(modes[-1], 0.0)
        reference["mode_seconds_between_samples"] = seconds
        reference["last_mode"] = modes[-1]

    return reference
