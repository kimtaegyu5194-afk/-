"""그룹웨어 로그인 확인 (`auth.py`) 과, 그것을 켠 서비스의 동작."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from flightlog import auth
from flightlog.app import create_app
from flightlog.auth import AuthUnavailable, GroupwareAuth, User, session_cookies
from flightlog.config import Settings

from .conftest import sample_bytes, upload

SESSION_URL = "https://groupware.test/groupware/api/auth/session"
ORIGIN = "https://www.skyed.net"
LOGGED_IN = "__Secure-next-auth.session-token=good"
SESSION = {"user": {"name": "홍길동", "email": "hong@example.com"}, "expires": "2099-01-01T00:00:00.000Z"}
REQUIRED = {"FLIGHTLOG_DATABASE_URL": "sqlite:///x.db", "FLIGHTLOG_LOCAL_DIR": "/tmp/x"}


@pytest.fixture
def groupware(monkeypatch):
    """그룹웨어의 세션 확인 주소를 흉내 낸다. `good` 쿠키만 로그인한 것으로 본다. 받은 호출을 기록한다."""
    calls = []

    def fake(session_url, cookies):
        calls.append((session_url, cookies))
        return SESSION if "session-token=good" in cookies else {}

    monkeypatch.setattr(auth, "fetch_session", fake)
    return calls


@pytest.fixture
def secured(make_settings, upload_tmp_dir, groupware):
    def make(**overrides) -> TestClient:
        values = {"auth": "groupware", "auth_session_url": SESSION_URL, "allowed_origin": ORIGIN, **overrides}
        settings = make_settings(**values)
        return TestClient(create_app(settings), follow_redirects=False)

    return make


# 세션 쿠키 고르기


def test_only_session_cookies_are_forwarded_to_the_groupware():
    header = "theme=dark; __Secure-next-auth.session-token=abc; __Host-next-auth.csrf-token=x; other=1"

    assert session_cookies(header) == "__Secure-next-auth.session-token=abc"


def test_chunked_and_other_versions_of_the_session_cookie_are_kept():
    header = "next-auth.session-token.0=a; next-auth.session-token.1=b; authjs.session-token=c"

    assert session_cookies(header) == header


@pytest.mark.parametrize("header", [None, "", "theme=dark", "session-token", "a=session-token"])
def test_no_session_cookie_means_empty(header):
    assert session_cookies(header) == ""


# GroupwareAuth


def test_request_without_session_cookie_is_not_asked_about(groupware):
    assert GroupwareAuth(SESSION_URL).user_for("theme=dark") is None
    assert groupware == []


def test_logged_in_user_is_returned(groupware):
    user = GroupwareAuth(SESSION_URL).user_for(f"theme=dark; {LOGGED_IN}")

    assert user == User(name="홍길동", email="hong@example.com")
    assert groupware == [(SESSION_URL, LOGGED_IN)]


@pytest.mark.parametrize("session", [{}, None, [], "user", {"user": None}, {"user": {}}, {"user": "홍길동"}])
def test_session_without_a_user_is_not_logged_in(monkeypatch, session):
    monkeypatch.setattr(auth, "fetch_session", lambda url, cookies: session)

    assert GroupwareAuth(SESSION_URL).user_for(LOGGED_IN) is None


def test_user_fields_that_are_not_text_are_dropped(monkeypatch):
    monkeypatch.setattr(auth, "fetch_session", lambda url, cookies: {"user": {"name": 7, "email": "x" * 500}})

    assert GroupwareAuth(SESSION_URL).user_for(LOGGED_IN) == User(name=None, email="x" * 200)


def test_result_is_remembered_for_thirty_seconds(groupware):
    now = [1000.0]
    checker = GroupwareAuth(SESSION_URL, clock=lambda: now[0])

    checker.user_for(LOGGED_IN)
    now[0] += 29
    checker.user_for(LOGGED_IN)
    assert len(groupware) == 1

    now[0] += 2
    checker.user_for(LOGGED_IN)
    assert len(groupware) == 2


def test_not_logged_in_is_remembered_for_ten_seconds(groupware):
    """가짜 쿠키를 되풀이해 보내도 그룹웨어를 그때마다 부르지 않는다."""
    now = [1000.0]
    checker = GroupwareAuth(SESSION_URL, clock=lambda: now[0])

    for _ in range(20):
        assert checker.user_for("next-auth.session-token=expired") is None
    assert len(groupware) == 1

    now[0] += 11
    checker.user_for("next-auth.session-token=expired")
    assert len(groupware) == 2


def test_full_cache_drops_old_entries_not_everything(groupware):
    """기억하는 수가 차면 오래된 것부터 버린다. 방금 확인한 사람까지 잊지 않는다."""
    checker = GroupwareAuth(SESSION_URL)
    for i in range(auth.CACHE_MAX_ENTRIES + 50):
        checker.user_for(f"z{i}-session-token=1")
    checker.user_for(LOGGED_IN)
    for i in range(50):
        checker.user_for(f"y{i}-session-token=1")
    groupware.clear()

    assert checker.user_for(LOGGED_IN) is not None
    assert groupware == []
    assert len(checker._cache) <= auth.CACHE_MAX_ENTRIES


def test_too_many_checks_at_once_are_refused_without_waiting(monkeypatch):
    """느린 그룹웨어가 조회용 스레드를 다 붙잡지 못하게, 동시 확인 수를 넘으면 바로 거절한다."""
    started = threading.Semaphore(0)
    release = threading.Event()

    def slow(url, cookies):
        started.release()
        release.wait(10)
        return {}

    monkeypatch.setattr(auth, "fetch_session", slow)
    checker = GroupwareAuth(SESSION_URL)
    threads = [
        threading.Thread(target=checker.user_for, args=(f"next-auth.session-token=t{i}",))
        for i in range(auth.MAX_CONCURRENT_FETCHES)
    ]
    for thread in threads:
        thread.start()
    for _ in threads:
        assert started.acquire(timeout=5)

    try:
        with pytest.raises(AuthUnavailable):
            checker.user_for("next-auth.session-token=one-too-many")
    finally:
        release.set()
        for thread in threads:
            thread.join()

    assert checker.user_for("next-auth.session-token=later") is None  # 자리가 나면 다시 물어본다


def test_different_cookies_are_checked_separately(groupware):
    checker = GroupwareAuth(SESSION_URL)

    assert checker.user_for(LOGGED_IN) is not None
    assert checker.user_for("__Secure-next-auth.session-token=other") is None


# 실제로 HTTP로 물어보는 부분


class _Groupware(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(self.headers.get("Cookie"))
        if self.path == "/broken":  # HTTP 응답이 아닌 것
            self.wfile.write(b"NOT-HTTP garbage\r\n\r\n")
            return
        if self.path == "/slow":  # 조금씩 끝없이 흘려보내는 응답
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            return
        status, headers, body = self.server.answers[self.path]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def groupware_server(monkeypatch):
    """127.0.0.1 에 띄운 작은 HTTP 서버. 이 테스트에서만 네트워크 차단을 푼다 (같은 기계 안에서만 통신한다)."""
    monkeypatch.undo()
    server = HTTPServer(("127.0.0.1", 0), _Groupware)
    server.seen = []
    server.answers = {
        "/session": (200, {"Content-Type": "application/json"}, json.dumps(SESSION).encode()),
        "/empty": (200, {"Content-Type": "application/json"}, b"{}"),
        "/html": (200, {"Content-Type": "text/html"}, b"<html>login</html>"),
        "/error": (500, {}, b"oops"),
        "/moved": (302, {"Location": "/session"}, b""),
        "/huge": (200, {"Content-Type": "application/json"}, b'{"user": "' + b"x" * 70_000 + b'"}'),
        "/broken": None,
        "/slow": None,
    }
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _url(server, path):
    return f"http://127.0.0.1:{server.server_port}{path}"


def test_session_is_fetched_with_the_cookie(groupware_server):
    assert auth.fetch_session(_url(groupware_server, "/session"), LOGGED_IN) == SESSION
    assert groupware_server.seen == [LOGGED_IN]
    assert auth.fetch_session(_url(groupware_server, "/empty"), LOGGED_IN) == {}


@pytest.mark.parametrize("path", ["/html", "/error", "/moved", "/huge", "/missing", "/broken"])
def test_unusable_answer_means_unavailable(groupware_server, path):
    groupware_server.answers.setdefault("/missing", (404, {}, b""))

    with pytest.raises(AuthUnavailable):
        auth.fetch_session(_url(groupware_server, path), LOGGED_IN)


def test_trickling_answer_is_cut_off_by_total_time(groupware_server, monkeypatch):
    monkeypatch.setattr(auth, "FETCH_TIMEOUT_SECONDS", 0.5)
    began = time.monotonic()

    with pytest.raises(AuthUnavailable):
        auth.fetch_session(_url(groupware_server, "/slow"), LOGGED_IN)

    assert time.monotonic() - began < 3


def test_proxy_environment_is_ignored(groupware_server, monkeypatch):
    """프록시 환경 변수가 있어도 세션 쿠키를 프록시로 보내지 않고 그룹웨어에 직접 묻는다."""
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)

    assert auth.fetch_session(_url(groupware_server, "/session"), LOGGED_IN) == SESSION


def test_redirect_is_not_followed_with_the_cookie(groupware_server):
    with pytest.raises(AuthUnavailable):
        auth.fetch_session(_url(groupware_server, "/moved"), LOGGED_IN)

    assert groupware_server.seen == [LOGGED_IN]  # /session 으로 따라가지 않았다


def test_unreachable_groupware_means_unavailable(groupware_server):
    port = groupware_server.server_port
    groupware_server.shutdown()
    groupware_server.server_close()

    with pytest.raises(AuthUnavailable):
        auth.fetch_session(f"http://127.0.0.1:{port}/session", LOGGED_IN)


# 설정


def test_auth_mode_has_no_default():
    with pytest.raises(ValueError, match="FLIGHTLOG_AUTH"):
        Settings.from_env(REQUIRED)


@pytest.mark.parametrize("value", ["", "off", "GROUPWARE", "nextauth"])
def test_unknown_auth_mode_is_rejected(value):
    with pytest.raises(ValueError, match="FLIGHTLOG_AUTH"):
        Settings.from_env({**REQUIRED, "FLIGHTLOG_AUTH": value})


def test_groupware_auth_needs_an_allowed_origin():
    """쿠키로 로그인을 확인할 때는 올리기 요청의 출처 확인을 끌 수 없다."""
    env = {**REQUIRED, "FLIGHTLOG_AUTH": "groupware", "FLIGHTLOG_AUTH_SESSION_URL": SESSION_URL}

    with pytest.raises(ValueError, match="FLIGHTLOG_ALLOWED_ORIGIN"):
        Settings.from_env(env)


def test_settings_built_directly_must_say_the_auth_mode(tmp_path):
    with pytest.raises(TypeError):
        Settings(database_url="sqlite:///x.db", storage="local", local_dir=tmp_path, s3_bucket=None)


@pytest.mark.parametrize("url", [None, "", "groupware/api/auth/session", "file:///etc/passwd"])
def test_groupware_auth_needs_a_session_url(url):
    env = {**REQUIRED, "FLIGHTLOG_AUTH": "groupware", "FLIGHTLOG_ALLOWED_ORIGIN": ORIGIN}
    if url is not None:
        env["FLIGHTLOG_AUTH_SESSION_URL"] = url

    with pytest.raises(ValueError, match="FLIGHTLOG_AUTH_SESSION_URL"):
        Settings.from_env(env)


def test_auth_settings_from_env():
    settings = Settings.from_env(
        {
            **REQUIRED,
            "FLIGHTLOG_AUTH": "groupware",
            "FLIGHTLOG_AUTH_SESSION_URL": SESSION_URL,
            "FLIGHTLOG_LOGIN_URL": "/groupware/login",
            "FLIGHTLOG_ALLOWED_ORIGIN": "https://www.skyed.net/",
        }
    )

    assert settings.auth == "groupware"
    assert settings.auth_session_url == SESSION_URL
    assert settings.login_url == "/groupware/login"
    assert settings.allowed_origin == "https://www.skyed.net"

    open_settings = Settings.from_env({**REQUIRED, "FLIGHTLOG_AUTH": "none"})
    assert (open_settings.auth, open_settings.login_url, open_settings.allowed_origin) == ("none", None, None)


# 로그인 확인을 켠 서비스


@pytest.mark.parametrize("path", ["/", "/api/me", "/api/logs", "/api/logs/" + "0" * 32, "/api/logs/" + "0" * 32 + "/file"])
def test_every_path_needs_login(secured, path):
    client = secured()

    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Cookie": "next-auth.session-token=expired"}).status_code == 401


def test_upload_without_login_is_refused_and_nothing_is_stored(secured, storage_dir, upload_tmp_dir):
    client = secured()

    response = upload(client, sample_bytes("sample_log_small.ulg"))

    assert response.status_code == 401
    assert not storage_dir.exists() or not any(storage_dir.rglob("*.ulg"))
    assert list(upload_tmp_dir.iterdir()) == []


def test_logged_in_user_can_upload_list_and_download(secured):
    client = secured()
    client.cookies.set("__Secure-next-auth.session-token", "good")
    content = sample_bytes("sample_log_small.ulg")

    created = upload(client, content)
    assert created.status_code == 201
    log_id = created.json()["log_id"]

    assert client.get("/api/logs").json()["total"] == 1
    assert client.get(f"/api/logs/{log_id}").status_code == 200
    assert client.get(f"/api/logs/{log_id}/file").content == content
    assert client.get("/api/me").json() == {"auth": "groupware", "name": "홍길동", "email": "hong@example.com"}
    assert created.json()["uploaded_by"] == "hong@example.com"
    assert client.get(f"/api/logs/{log_id}").json()["uploaded_by"] == "hong@example.com"


def test_page_sends_visitor_to_login_when_login_url_is_set(secured):
    client = secured(login_url="/groupware/login")

    page = client.get("/")
    assert (page.status_code, page.headers["location"]) == (303, "/groupware/login")
    assert client.get("/api/logs").status_code == 401  # API는 화면이 처리할 수 있게 401 그대로


def test_groupware_down_means_503_not_open(secured, monkeypatch):
    def down(url, cookies):
        raise AuthUnavailable("연결 거부")

    monkeypatch.setattr(auth, "fetch_session", down)
    client = secured()
    client.cookies.set("__Secure-next-auth.session-token", "good")

    assert client.get("/api/logs").status_code == 503
    assert upload(client, sample_bytes("sample_log_small.ulg")).status_code == 503


def test_upload_from_another_site_is_refused(secured):
    client = secured()
    client.cookies.set("__Secure-next-auth.session-token", "good")
    content = sample_bytes("sample_log_small.ulg")

    def post(origin, **headers):
        if origin:
            headers["Origin"] = origin
        return client.post("/api/logs", files={"file": ("log.ulg", content)}, headers=headers)

    assert post("https://evil.example").status_code == 403
    assert post("https://cloud.skyed.net").status_code == 403  # 같은 회사의 다른 사이트
    assert post("null").status_code == 403
    assert post(None, **{"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert post(None, **{"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert post("https://www.skyed.net").status_code == 201
    assert post(None, **{"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert post(None).status_code == 200  # Origin 을 보내지 않는 도구(curl)는 쿠키로만 확인한다
    assert client.get("/api/logs", headers={"Origin": "https://evil.example"}).status_code == 200


# 로그인 확인을 끈 서비스 (사내 시험용)


def test_without_auth_everything_is_open(client, groupware):
    assert client.get("/api/logs").status_code == 200
    assert upload(client, sample_bytes("sample_log_small.ulg")).json()["uploaded_by"] is None
    assert client.get("/api/me").json() == {"auth": "none", "name": None, "email": None}
    assert groupware == []


# 화면


def test_page_is_served_with_a_policy_that_blocks_outside_resources(client):
    page = client.get("/")

    assert page.status_code == 200
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert "비행기록" in page.text
    assert "http://" not in page.text and "https://" not in page.text  # 외부 주소를 불러오지 않는다


def test_record_responses_are_not_to_be_stored_by_browsers(client):
    log_id = upload(client, sample_bytes("sample_log_small.ulg")).json()["log_id"]

    for path in ("/api/logs", f"/api/logs/{log_id}", f"/api/logs/{log_id}/file", "/api/me", "/"):
        headers = client.get(path).headers
        assert headers["cache-control"] == "no-store", path
        assert headers["x-content-type-options"] == "nosniff", path
    static = client.get("/static/app.js").headers
    assert static["x-content-type-options"] == "nosniff"
    assert "no-store" not in static.get("cache-control", "")


@pytest.mark.parametrize("name", ["app.js", "app.css"])
def test_page_files_are_served(client, name):
    response = client.get(f"/static/{name}")

    assert response.status_code == 200
    assert "http://" not in response.text and "https://" not in response.text


def test_page_script_never_builds_html_from_server_text(client):
    script = client.get("/static/app.js").text

    for risky in ("innerHTML =", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert risky not in script
