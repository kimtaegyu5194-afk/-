"""그룹웨어 로그인 확인.

그룹웨어(Skyed Groupware)는 NextAuth로 로그인을 처리한다. 브라우저가 보낸 세션 쿠키를 그룹웨어의
세션 확인 주소(`.../api/auth/session`)에 넘겨서, 사용자 정보가 돌아오면 로그인한 것으로 본다.
로그인하지 않았으면 그 주소는 `{}` 를 돌려준다. 그룹웨어의 비밀값을 이 서비스가 알 필요가 없다.

확인한 결과는 `CACHE_SECONDS` 동안 기억한다. 그룹웨어에서 로그아웃한 뒤에도 그 시간만큼은 통한다.
"""

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

# NextAuth 세션 쿠키 이름은 버전과 https 여부에 따라 다르다 (`next-auth.session-token`,
# `__Secure-next-auth.session-token`, `authjs.session-token`, 길면 `.0`, `.1` 로 나뉜다).
# 이름에 이 글자가 들어간 쿠키만 그룹웨어에 넘긴다.
SESSION_COOKIE_MARK = "session-token"
CACHE_SECONDS = 30
CACHE_MAX_ENTRIES = 1024
FETCH_TIMEOUT_SECONDS = 3
MAX_SESSION_BYTES = 64 * 1024
MAX_FIELD_CHARS = 200


class AuthUnavailable(Exception):
    """그룹웨어에 물어볼 수 없었다. 로그인 여부를 모르므로 요청을 받아 주지 않는다."""


@dataclass(frozen=True)
class User:
    name: str | None
    email: str | None


def session_cookies(cookie_header: str | None) -> str:
    """`Cookie` 헤더에서 세션 쿠키만 골라 다시 `Cookie` 헤더 값으로 만든다. 없으면 빈 문자열."""
    kept = []
    for pair in (cookie_header or "").split(";"):
        name = pair.split("=", 1)[0].strip()
        if "=" in pair and SESSION_COOKIE_MARK in name:
            kept.append(pair.strip())
    return "; ".join(kept)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # 다른 주소로 쿠키를 들고 따라가지 않는다. 3xx는 오류로 처리된다.


def fetch_session(session_url: str, cookies: str):
    """그룹웨어의 세션 확인 주소가 돌려준 JSON. 물어볼 수 없으면 `AuthUnavailable`."""
    request = urllib.request.Request(session_url, headers={"Cookie": cookies, "Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            body = response.read(MAX_SESSION_BYTES + 1)
    except (urllib.error.URLError, OSError) as error:
        raise AuthUnavailable(f"그룹웨어 세션 확인 주소에 닿지 못했다: {error}") from error
    if len(body) > MAX_SESSION_BYTES:
        raise AuthUnavailable("그룹웨어 세션 응답이 너무 크다")
    try:
        return json.loads(body)
    except ValueError as error:
        raise AuthUnavailable("그룹웨어 세션 응답이 JSON이 아니다") from error


def _user(session) -> User | None:
    """세션 응답에서 사용자를 꺼낸다. `{"user": {...}}` 꼴이 아니면 로그인하지 않은 것이다."""
    user = session.get("user") if isinstance(session, dict) else None
    if not isinstance(user, dict) or not user:
        return None

    def field(key: str) -> str | None:
        value = user.get(key)
        return value[:MAX_FIELD_CHARS] if isinstance(value, str) and value else None

    return User(name=field("name"), email=field("email"))


class GroupwareAuth:
    def __init__(self, session_url: str, clock=time.monotonic):
        self._session_url = session_url
        self._clock = clock
        self._cache: dict[str, tuple[float, User]] = {}
        self._lock = threading.Lock()

    def user_for(self, cookie_header: str | None) -> User | None:
        """요청의 `Cookie` 헤더로 로그인한 사용자를 찾는다. 로그인하지 않았으면 `None`."""
        cookies = session_cookies(cookie_header)
        if not cookies:
            return None
        key = hashlib.sha256(cookies.encode()).hexdigest()
        now = self._clock()
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]

        user = _user(fetch_session(self._session_url, cookies))
        with self._lock:
            if user is None:
                self._cache.pop(key, None)
            else:
                if len(self._cache) >= CACHE_MAX_ENTRIES:
                    self._cache.clear()
                self._cache[key] = (now + CACHE_SECONDS, user)
        return user
