"""재검증: 요약 추출을 별도 프로세스(forkserver 워커)에서 돌리고 시간 제한을 두는 방식.

리눅스의 /proc 을 읽어 프로세스와 열린 파일을 센다 (서비스가 도는 환경과 같다).
"""

import gc
import http.client
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flightlog.app import create_app
from flightlog.config import Settings
from flightlog.summary import summarize

from .conftest import SAMPLE_NAMES, sample_bytes, sample_path, stored_files, upload
from .test_verify_upload import assert_nothing_kept, assert_stored_exactly_once, multipart, upload_in_parallel
from .verify_helpers import BARE_HEADER, appended_offsets, message_boundaries

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE = "FLIGHTLOG_SUMMARY_SECONDS_BASE"
PER_MB = "FLIGHTLOG_SUMMARY_SECONDS_PER_MB"
MB = 1024 * 1024


def slow_garbage(index: int = 0, megabytes: float = 3) -> bytes:
    """제한이 없으면 요약에 1 MB당 4초쯤 걸리는 입력. `index` 마다 내용이 다르다."""
    return BARE_HEADER + b"\xff" * (int(megabytes * 1_000_000) + index)


@pytest.fixture
def short_limit(monkeypatch) -> None:
    """요약 추출 시간 제한을 0.3초 남짓으로 줄인다 (온전한 샘플은 0.05초 안에 끝난다)."""
    monkeypatch.setenv(BASE, "0.3")
    monkeypatch.setenv(PER_MB, "0.01")


# --- /proc 로 프로세스와 열린 파일 세기 ---------------------------------------------------


def process_table() -> dict[int, tuple[int, str]]:
    """pid -> (부모 pid, 상태 글자). 상태 'Z' 는 좀비."""
    table = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path("/proc", entry, "stat").read_text()
        except OSError:
            continue  # 그 사이에 끝난 프로세스
        state, parent = stat.rsplit(")", 1)[1].split()[:2]
        table[int(entry)] = (int(parent), state)
    return table


def descendants(pid: int) -> dict[int, str]:
    """`pid` 의 자손 프로세스들: pid -> 상태 글자."""
    table = process_table()
    found: dict[int, str] = {}
    frontier = [pid]
    while frontier:
        parent = frontier.pop()
        for child, (child_parent, state) in table.items():
            if child_parent == parent and child not in found:
                found[child] = state
                frontier.append(child)
    return found


def command_line(pid: int) -> str:
    try:
        return Path("/proc", str(pid), "cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="replace")
    except OSError:
        return ""


def extraction_workers() -> list[int]:
    """지금 살아 있는 요약 추출 워커: 이 프로세스가 띄운 forkserver 의 자식들."""
    table = process_table()
    forkservers = [
        pid
        for pid, (parent, _) in table.items()
        if parent == os.getpid() and "multiprocessing.forkserver" in command_line(pid)
    ]
    return [pid for pid, (parent, _) in table.items() if parent in forkservers]


def wait_until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def open_pipes() -> int:
    """이 프로세스가 쥐고 있는 파이프 끝의 수 (워커와 주고받는 통로, 워커 종료 감시용 통로)."""
    count = 0
    for entry in os.listdir("/proc/self/fd"):
        try:
            count += os.readlink(f"/proc/self/fd/{entry}").startswith("pipe:")
        except OSError:
            pass
    return count


# --- 결함 2의 경계: 덧붙인 데이터 위치와 파일 길이가 같을 때 -------------------------------


def test_log_cut_exactly_where_its_last_appended_data_starts_is_flagged_truncated(tmp_path):
    """파일 머리가 '469281 바이트 위치부터 덧붙인 데이터가 있다'고 알리는데 파일이 딱 거기서 끝난다.

    알린 위치에 데이터가 한 바이트도 없으므로 잘린 로그다. (그보다 1바이트라도 짧으면 지금도 잡힌다.)
    """
    content = sample_bytes("sample_appended_multiple.ulg")
    last_appended = appended_offsets(content)[-1]
    assert last_appended in message_boundaries(content) and last_appended < len(content)
    path = tmp_path / "cut-at-last-appended.ulg"

    path.write_bytes(content[: last_appended - 1])
    assert summarize(path)[1] is True  # 비교 기준: 1바이트 짧은 파일

    path.write_bytes(content[:last_appended])
    summary, truncated = summarize(path)

    assert summary["hardware"] == "PX4FMU_V4PRO"
    assert truncated is True


def test_every_cut_before_declared_appended_data_is_flagged_truncated(tmp_path):
    """덧붙인 데이터 위치 세 곳(434369, 451825, 469281)보다 앞의 메시지 경계 여러 곳에서 자른다."""
    content = sample_bytes("sample_appended_multiple.ulg")
    offsets = appended_offsets(content)
    boundaries = [b for b in message_boundaries(content) if 100_000 < b < offsets[-1]]
    cuts = boundaries[:: len(boundaries) // 25] + offsets[:-1]
    path = tmp_path / "cut.ulg"

    not_flagged = []
    for cut in cuts:
        path.write_bytes(content[:cut])
        if summarize(path)[1] is not True:
            not_flagged.append(cut)

    assert len(cuts) >= 25
    assert not_flagged == []


# --- 시간 제한 ---------------------------------------------------------------------------


def test_time_limited_upload_answers_at_the_limit_not_much_later(client, monkeypatch):
    """제한 = BASE + PER_MB x 크기(MB). 그 시간에 맞춰 201 로 답하고 요약은 전부 null 이다."""
    monkeypatch.setenv(BASE, "0.5")
    monkeypatch.setenv(PER_MB, "0.2")
    content = slow_garbage()
    limit = 0.5 + 0.2 * len(content) / MB

    started = time.monotonic()
    response = upload(client, content)
    elapsed = time.monotonic() - started

    assert response.status_code == 201, response.text
    assert response.json()["truncated"] is True
    assert set(response.json()["summary"].values()) == {None}
    assert limit <= elapsed <= limit + 2.0


def test_time_limited_extractions_leave_no_process_pipe_or_temp_file(
    make_settings, storage_dir, upload_tmp_dir, short_limit
):
    """제한에 걸리는 업로드를 연달아 6번, 동시에 8번 보낸 뒤: 워커도 좀비도 파이프도 임시 파일도 없다."""
    app = create_app(make_settings())
    client = TestClient(app)
    assert upload(client, sample_bytes("sample_log_small.ulg")).status_code == 201  # forkserver 를 미리 띄운다
    gc.collect()
    pipes_before = open_pipes()
    assert extraction_workers() == []

    sequential = [upload(client, slow_garbage(index)) for index in range(6)]
    concurrent = upload_in_parallel(app, [slow_garbage(index) for index in range(6, 14)])

    for response in sequential + concurrent:
        assert response.status_code == 201, response.text
        assert response.json()["truncated"] is True
        assert set(response.json()["summary"].values()) == {None}
    assert wait_until(lambda: extraction_workers() == []), extraction_workers()
    assert [pid for pid, state in descendants(os.getpid()).items() if state == "Z"] == []
    gc.collect()
    assert open_pipes() <= pipes_before
    assert list(upload_tmp_dir.iterdir()) == []
    assert len(stored_files(storage_dir)) == 15
    assert client.get("/api/logs").json()["total"] == 15


def test_same_slow_file_uploaded_at_once_is_stored_once(make_settings, storage_dir, upload_tmp_dir, short_limit):
    """동시 중복 업로드 규칙은 시간 제한에 걸리는 파일에도 그대로다."""
    app = create_app(make_settings())

    responses = upload_in_parallel(app, [slow_garbage()] * 6)

    assert_stored_exactly_once(responses, TestClient(app), storage_dir, upload_tmp_dir)
    assert wait_until(lambda: extraction_workers() == [])


def with_extra_message(name: str, text: str) -> bytes:
    """샘플 끝에 INFO 문자열 로그 하나를 붙인, 내용만 다른 온전한 로그."""
    payload = struct.pack("<BQ", ord("6"), 1) + text.encode()
    return sample_bytes(name) + struct.pack("<HB", len(payload), ord("L")) + payload


def test_many_intact_logs_uploaded_at_once_all_get_full_summaries(make_settings, storage_dir, upload_tmp_dir):
    """온전한 로그 18개(덧붙인 데이터가 없는 샘플 4종 x 변형)를 한꺼번에 올려도 기본 제한에 걸리지 않는다."""
    names = [name for name in SAMPLE_NAMES if "appended" not in name]
    expected_hardware = {name: summarize(sample_path(name))[0]["hardware"] for name in names}
    jobs = [(name, with_extra_message(name, f"copy {copy}")) for copy in range(5) for name in names][:18]
    app = create_app(make_settings())

    responses = upload_in_parallel(app, [content for _, content in jobs])

    for (name, _), response in zip(jobs, responses):
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["truncated"] is False, name
        assert body["summary"]["hardware"] == expected_hardware[name]
        assert body["summary"]["flight_modes"]
    assert len(stored_files(storage_dir)) == 18
    assert list(upload_tmp_dir.iterdir()) == []


def test_intact_log_that_hit_the_time_limit_once_gets_its_summary_when_uploaded_again(client, monkeypatch):
    """서버가 몹시 바빠 온전한 로그가 제한에 걸린 경우 (여기서는 제한을 1 ms 로 줄여 흉내 낸다).

    그 기록이 요약 없이 `truncated: true` 로 영영 남으면 안 된다. 같은 파일을 다시 올리면
    새로 저장하지는 않더라도(같은 log_id) 요약은 채워져야 한다.

    첫 응답에서 기체 UUID·하드웨어·펌웨어는 보지 않는다. 제한에 걸리기 전에 파일 머리를 읽었으면
    채워지고 아니면 null 이라서, 워커가 뜨는 데 걸린 시간에 따라 달라진다.
    """
    content = sample_bytes("sample.ulg")  # 온전한 4 MB 로그. 추출에 수십 ms 가 걸려 1 ms 안에는 끝나지 않는다.
    monkeypatch.setenv(BASE, "0.001")
    monkeypatch.setenv(PER_MB, "0.0001")
    first = upload(client, content)
    assert first.status_code == 201, first.text
    assert first.json()["summary_status"] == "timeout"
    assert first.json()["truncated"] is True
    assert first.json()["summary"]["hardware"] in (None, "AUAV_X21")
    assert first.json()["summary"]["flight_modes"] is None
    assert first.json()["summary"]["log_duration_s"] is None
    monkeypatch.delenv(BASE)
    monkeypatch.delenv(PER_MB)

    again = upload(client, content)

    assert again.status_code == 200, again.text
    assert again.json()["log_id"] == first.json()["log_id"]
    assert again.json()["summary_status"] == "ok"
    assert again.json()["summary"]["hardware"] == "AUAV_X21"
    assert again.json()["summary"]["flight_modes"] == {"Manual": pytest.approx(68.9, abs=0.1)}
    assert again.json()["truncated"] is False
    assert client.get(f"/api/logs/{first.json()['log_id']}").json() == again.json()


def test_uploading_again_never_erases_what_the_record_already_had(client, storage_dir, monkeypatch):
    """끝이 망가진 로그: 첫 업로드는 제한에 걸렸지만 파일 머리는 읽어서 기체 UUID·하드웨어·펌웨어가 채워졌다.

    같은 파일을 서버가 몹시 바쁠 때 다시 올려 이번에는 머리도 읽기 전에 제한에 걸리면
    (여기서는 제한을 1 µs 로 줄여 흉내 낸다) 이미 채워져 있던 항목이 지워지면 안 된다.
    지워지면 기체 UUID 로 찾는 목록에서 그 기록이 사라지고, 원본은 그 UUID 폴더에 남는다.
    """
    content = sample_bytes("sample_log_small.ulg") + b"\xff" * 3_000_000
    uuid = "000600000000383638393239510d0035002d"
    monkeypatch.setenv(BASE, "1.0")
    monkeypatch.setenv(PER_MB, "0.01")
    first = upload(client, content)
    assert first.status_code == 201, first.text
    assert first.json()["summary_status"] == "timeout"
    assert first.json()["vehicle_uuid"] == uuid
    assert first.json()["summary"]["hardware"] == "CUBEPILOT_CUBEORANGE"
    assert stored_files(storage_dir)[0].endswith(f"/{uuid}/{first.json()['log_id']}.ulg")
    monkeypatch.setenv(BASE, "0.000001")
    monkeypatch.setenv(PER_MB, "0.000001")

    again = upload(client, content)

    assert again.status_code == 200, again.text
    assert again.json()["log_id"] == first.json()["log_id"]
    assert again.json()["vehicle_uuid"] == uuid
    assert again.json()["summary"] == first.json()["summary"]
    found = client.get("/api/logs", params={"vehicle_uuid": uuid}).json()
    assert [item["log_id"] for item in found["items"]] == [first.json()["log_id"]]


@pytest.mark.parametrize("name", [BASE, PER_MB])
def test_time_limit_too_long_to_wait_for_is_refused_at_startup_or_works(client, tmp_path, monkeypatch, name):
    """1e7 초(넉 달)처럼 '사실상 제한 없음'으로 준 값. 시작할 때 거절하든가, 아니면 업로드가 돼야 한다."""
    env = {"FLIGHTLOG_AUTH": "none", "FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_LOCAL_DIR": str(tmp_path), name: "1e7"}
    try:
        Settings.from_env(env)
    except ValueError:
        return  # 시작할 때 거절: 좋다
    monkeypatch.setenv(name, "1e7")

    response = TestClient(client.app, raise_server_exceptions=False).post(
        "/api/logs", files={"file": ("log.ulg", sample_bytes("sample_log_small.ulg"))}
    )

    assert response.status_code == 201, response.text
    assert response.json()["truncated"] is False


# --- 워커가 죽을 때 ----------------------------------------------------------------------


def test_extraction_worker_killed_from_outside_gives_500_and_keeps_nothing(
    make_settings, storage_dir, upload_tmp_dir
):
    """추출 도중 워커가 죽는 경우 (메모리 부족으로 커널이 죽일 때처럼 SIGKILL).

    서버는 500 으로 답하고 저장소·DB·임시 폴더에 아무것도 남기지 않으며, 다음 업로드는 정상이다.
    """
    app = create_app(make_settings())
    client = TestClient(app, raise_server_exceptions=False)
    assert upload(client, sample_bytes("sample_log_small.ulg")).status_code == 201  # forkserver 를 미리 띄운다
    killed = []

    def kill_first_worker():
        if wait_until(lambda: extraction_workers() != [], seconds=10):
            for pid in extraction_workers():
                os.kill(pid, signal.SIGKILL)
                killed.append(pid)

    killer = threading.Thread(target=kill_first_worker)
    killer.start()
    response = upload(client, slow_garbage(megabytes=6))  # 기본 제한으로 2.6초 동안 워커가 돈다
    killer.join()

    assert len(killed) == 1
    assert response.status_code == 500
    assert len(stored_files(storage_dir)) == 1  # 처음 올린 샘플뿐
    assert client.get("/api/logs").json()["total"] == 1
    assert list(upload_tmp_dir.iterdir()) == []
    assert wait_until(lambda: extraction_workers() == [])

    after = upload(client, sample_bytes("sample_px4_events.ulg"))
    assert after.status_code == 201
    assert after.json()["truncated"] is False


def test_unreadable_upload_is_500_and_keeps_nothing(make_settings, storage_dir, upload_tmp_dir, monkeypatch):
    """워커가 예외로 끝나는 경우: 받은 임시 파일이 추출 직전에 사라졌다."""
    from flightlog import app as app_module

    real_summarize = app_module.summarize

    def summarize_after_losing_the_file(path):
        hidden = path.with_suffix(".hidden")
        os.rename(path, hidden)
        try:
            return real_summarize(path)
        finally:
            os.rename(hidden, path)

    monkeypatch.setattr(app_module, "summarize", summarize_after_losing_the_file)
    client = TestClient(create_app(make_settings()), raise_server_exceptions=False)

    response = upload(client, sample_bytes("sample_log_small.ulg"))

    assert response.status_code == 500
    assert_nothing_kept(client, storage_dir, upload_tmp_dir)


# --- 워커 안에서도 바깥 네트워크로 나가지 않는다 ------------------------------------------

GUARD = '''
"""테스트용: 이 폴더가 PYTHONPATH 에 있으면 그 파이썬 프로세스(와 거기서 갈라진 워커)의
유닉스 소켓이 아닌 연결 시도를 모두 기록하고 막는다."""
import os
import socket

_log = os.environ["FLIGHTLOG_TEST_CONNECT_LOG"]
_real_connect = socket.socket.connect


def _refuse(self, address):
    if self.family == socket.AF_UNIX:
        return _real_connect(self, address)
    with open(_log, "a") as log:
        log.write(f"{os.getpid()} {address!r}\\n")
    raise OSError("테스트가 네트워크 연결을 막았다")


socket.socket.connect = _refuse
socket.socket.connect_ex = _refuse
'''

PROBE = '''
import multiprocessing
import urllib.request


def fetch():
    try:
        urllib.request.urlopen("http://192.0.2.1:9/", timeout=2)
    except OSError:
        pass


if __name__ == "__main__":
    worker = multiprocessing.get_context("forkserver").Process(target=fetch)
    worker.start()
    worker.join()
'''

SUMMARIZE_ALL = '''
import json
import sys

from flightlog.summary import summarize

if __name__ == "__main__":
    print(json.dumps([summarize(path)[0]["hardware"] for path in sys.argv[1:]]))
'''


@pytest.fixture
def guarded_python(tmp_path):
    """네트워크 연결을 기록하고 막는 파이썬을 돌리는 함수. `(실행 결과, 기록된 연결 시도들)` 을 돌려준다.

    conftest 의 `no_network` 는 테스트 프로세스 안의 연결만 막는다. 요약 추출은 forkserver 에서
    갈라진 워커에서 돌기 때문에 거기에는 닿지 않는다. 그래서 워커까지 포함해 새로 뜨는 파이썬
    전부에 sitecustomize 로 같은 차단을 건다.
    """
    guard_dir = tmp_path / "guard"
    guard_dir.mkdir()
    (guard_dir / "sitecustomize.py").write_text(GUARD)
    (guard_dir / "probe.py").write_text(PROBE)
    (guard_dir / "summarize_all.py").write_text(SUMMARIZE_ALL)
    log = tmp_path / "connect.log"
    env = dict(os.environ, PYTHONPATH=f"{guard_dir}{os.pathsep}{REPO_ROOT}", FLIGHTLOG_TEST_CONNECT_LOG=str(log))

    def run(script: str, *args: str):
        result = subprocess.run(
            [sys.executable, str(guard_dir / script), *args],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return result, (log.read_text().splitlines() if log.exists() else [])

    return run


def test_guard_records_a_connection_attempted_inside_a_forkserver_worker(guarded_python):
    """차단 장치 자체의 점검: 워커 안에서 한 연결 시도가 실제로 기록되어야 아래 테스트가 의미가 있다."""
    result, attempts = guarded_python("probe.py")

    assert result.returncode == 0, result.stderr
    assert len(attempts) == 1 and "192.0.2.1" in attempts[0]


def test_summary_extraction_makes_no_network_connection_inside_its_worker(guarded_python):
    """샘플 6종의 요약을 실제 워커에서 뽑는 동안 유닉스 소켓 말고는 어떤 연결도 시도하지 않는다.

    `sample_logging_tagged_and_default_params.ulg` 는 이벤트 정의가 없는 로그라서, pyulog 기본
    동작대로면 정의를 인터넷에서 내려받으려 한다.
    """
    result, attempts = guarded_python("summarize_all.py", *(str(sample_path(name)) for name in SAMPLE_NAMES))

    assert attempts == []
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == [  # 워커가 찍은 줄이 앞에 섞일 수 있다
        "AUAV_X21",
        "PX4FMU_V4",
        "PX4FMU_V4PRO",
        "CUBEPILOT_CUBEORANGE",
        "PX4_SITL",
        "PX4_SITL",
    ]


# --- 실제 서버를 띄웠다 내린 뒤 ----------------------------------------------------------


class UnixHTTPConnection(http.client.HTTPConnection):
    """유닉스 소켓으로 붙는 HTTP 연결 (바깥 네트워크를 쓰지 않는다)."""

    def __init__(self, path: str):
        super().__init__("localhost", timeout=30)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(self._path)


def test_server_stopped_with_sigterm_leaves_no_process_and_no_temp_file():
    """uvicorn 으로 띄운 서버에 로그 하나를 올리고 SIGTERM 으로 내린다 (컨테이너가 멈출 때처럼).

    내려간 뒤 서버가 쓰던 임시 폴더(TMPDIR)는 비어 있어야 하고 forkserver 등 딸린 프로세스도 없어야 한다.
    """
    work = Path(tempfile.mkdtemp(prefix="flv-", dir="/tmp"))  # 유닉스 소켓 경로는 짧아야 한다
    server = None
    try:
        temp_dir = work / "tmp"
        temp_dir.mkdir()
        socket_path = work / "http.sock"
        env = dict(
            os.environ,
            FLIGHTLOG_AUTH="none",
            FLIGHTLOG_DATABASE_URL=f"sqlite:///{work / 'flightlog.db'}",
            FLIGHTLOG_LOCAL_DIR=str(work / "objects"),
            TMPDIR=str(temp_dir),
        )
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "flightlog.app:create_app", "--factory", "--uds", str(socket_path)],
            cwd=REPO_ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def accepting() -> bool:
            try:
                connection = UnixHTTPConnection(str(socket_path))
                connection.request("GET", "/api/logs")
                return connection.getresponse().status == 200
            except OSError:
                return False

        assert wait_until(accepting, seconds=20)
        body, content_type = multipart(sample_bytes("sample_log_small.ulg"))
        connection = UnixHTTPConnection(str(socket_path))
        connection.request("POST", "/api/logs", body=body, headers={"Content-Type": content_type})
        response = connection.getresponse()
        uploaded = json.loads(response.read())
        connection.close()
        assert response.status == 201
        assert uploaded["truncated"] is False and uploaded["summary"]["hardware"] == "CUBEPILOT_CUBEORANGE"
        children = descendants(server.pid)
        assert children  # forkserver 가 떠 있다

        server.send_signal(signal.SIGTERM)
        server.wait(timeout=20)

        assert wait_until(lambda: not any(pid in process_table() for pid in children), seconds=10)
        assert sorted(path.name for path in temp_dir.iterdir()) == []
    finally:
        if server is not None and server.poll() is None:
            server.kill()
            server.wait()
        shutil.rmtree(work, ignore_errors=True)
