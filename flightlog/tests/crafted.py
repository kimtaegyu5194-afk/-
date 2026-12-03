"""테스트 입력으로 쓰는 작은 ULog 파일을 바이트로 짓는다.

샘플 로그로는 만들 수 없는 입력(조작된 형식 정의, 수백 건의 경고 등)을 위한 것이다.
ULog 형식: https://docs.px4.io/main/en/dev_log/ulog_file_format.html
"""

import struct

MAGIC = b"ULog\x01\x12\x35\x01"


def message(kind: bytes, payload: bytes) -> bytes:
    return struct.pack("<HB", len(payload), kind[0]) + payload


def info(key: str, value: bytes, value_type: str | None = None) -> bytes:
    """정보 메시지. `key` 는 "ver_hw" 같은 이름. `value_type` 을 주지 않으면 글자(char 배열)다."""
    declaration = f"{value_type or f'char[{len(value)}]'} {key}".encode()
    return message(b"I", bytes([len(declaration)]) + declaration + value)


def format_definition(text: str) -> bytes:
    """형식 정의. 예: "vehicle_status:uint64_t timestamp;uint8_t nav_state;"."""
    return message(b"F", text.encode())


def subscription(msg_id: int, name: str) -> bytes:
    return message(b"A", struct.pack("<BH", 0, msg_id) + name.encode())


def data(msg_id: int, payload: bytes) -> bytes:
    return message(b"D", struct.pack("<H", msg_id) + payload)


def logged(timestamp_us: int, text: bytes, level: int = 4) -> bytes:
    """기록된 문장. 수준 4는 WARNING, 6은 INFO."""
    return message(b"L", struct.pack("<BQ", ord("0") + level, timestamp_us) + text)


def ulog(*messages: bytes, start_us: int = 0) -> bytes:
    """머리와 플래그 메시지 뒤에 `messages` 를 이어 붙인 파일."""
    flags = message(b"B", bytes(40))
    return MAGIC + struct.pack("<Q", start_us) + flags + b"".join(messages)
