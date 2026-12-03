"""그룹웨어 로그인 확인 (`auth.py`) 과, 그것을 켠 서비스의 동작."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from flightlog import auth
from flightlog.app import create_app
from flightlog.auth import AuthUnavailable, GroupwareAuth, User, session_cookies
from flightlog.config import Settings

from .conftest import sample_bytes, upload

SESSION_URL = "https://groupware.test/groupware/api/auth/session"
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
        settings = make_settings(auth="groupware", auth_session_url=SESSION_URL, **overrides)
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


def test_not_logged_in_is_not_remembered(groupware):
    checker = GroupwareAuth(SESSION_URL)

    checker.user_for("next-auth.session-token=expired")
    checker.user_for("next-auth.session-token=expired")

    assert len(groupware) == 2


def test_different_cookies_are_checked_separately(groupware):
    checker = GroupwareAuth(SESSION_URL)

    assert checker.user_for(LOGGED_IN) is not None
    assert checker.user_for("__Secure-next-auth.session-token=other") is None


# 실제로 HTTP로 물어보는 부분


class _Groupware(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(self.headers.get("Cookie"))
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
    monkeypatch.setattr(auth.urllib.request, "getproxies", dict)
    server = HTTPServer(("127.0.0.1", 0), _Groupware)
    server.seen = []
    server.answers = {
        "/session": (200, {"Content-Type": "application/json"}, json.dumps(SESSION).encode()),
        "/empty": (200, {"Content-Type": "application/json"}, b"{}"),
        "/html": (200, {"Content-Type": "text/html"}, b"<html>login</html>"),
        "/error": (500, {}, b"oops"),
        "/moved": (302, {"Location": "/session"}, b""),
        "/huge": (200, {"Content-Type": "application/json"}, b'{"user": "' + b"x" * 70_000 + b'"}'),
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


@pytest.mark.parametrize("path", ["/html", "/error", "/moved", "/huge", "/missing"])
def test_unusable_answer_means_unavailable(groupware_server, path):
    groupware_server.answers.setdefault("/missing", (404, {}, b""))

    with pytest.raises(AuthUnavailable):
        auth.fetch_session(_url(groupware_server, path), LOGGED_IN)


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


@pytest.mark.parametrize("url", [None, "", "groupware/api/auth/session", "file:///etc/passwd"])
def test_groupware_auth_needs_a_session_url(url):
    env = {**REQUIRED, "FLIGHTLOG_AUTH": "groupware"}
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
    client = secured(allowed_origin="https://www.skyed.net")
    client.cookies.set("__Secure-next-auth.session-token", "good")
    content = sample_bytes("sample_log_small.ulg")

    def post(origin):
        headers = {"Origin": origin} if origin else {}
        return client.post("/api/logs", files={"file": ("log.ulg", content)}, headers=headers)

    assert post("https://evil.example").status_code == 403
    assert post("null").status_code == 403
    assert post("https://www.skyed.net").status_code == 201
    assert post(None).status_code == 200  # Origin 을 보내지 않는 도구(curl)는 쿠키로만 확인한다
    assert client.get("/api/logs", headers={"Origin": "https://evil.example"}).status_code == 200


# 로그인 확인을 끈 서비스 (사내 시험용)


def test_without_auth_everything_is_open(client, groupware):
    assert client.get("/api/logs").status_code == 200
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


@pytest.mark.parametrize("name", ["app.js", "app.css"])
def test_page_files_are_served(client, name):
    response = client.get(f"/static/{name}")

    assert response.status_code == 200
    assert "http://" not in response.text and "https://" not in response.text


def test_page_script_never_builds_html_from_server_text(client):
    script = client.get("/static/app.js").text

    for risky in ("innerHTML =", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert risky not in script
