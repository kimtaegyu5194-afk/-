"""그룹웨어 로그인 확인.

그룹웨어(Skyed Groupware)는 NextAuth로 로그인을 처리한다. 브라우저가 보낸 세션 쿠키를 그룹웨어의
세션 확인 주소(`.../api/auth/session`)에 넘겨서, 사용자 정보가 돌아오면 로그인한 것으로 본다.
로그인하지 않았으면 그 주소는 `{}` 를 돌려준다. 그룹웨어의 비밀값을 이 서비스가 알 필요가 없다.

확인한 결과는 `CACHE_SECONDS` 동안 기억한다. 그룹웨어에서 로그아웃한 뒤에도 그 시간만큼은 통한다.
로그인하지 않은 쿠키도 `REJECT_SECONDS` 동안 기억해서, 가짜 쿠키를 되풀이해 보내도 그룹웨어를 다시 부르지 않는다.
"""

import hashlib
import http.client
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
REJECT_SECONDS = 10
CACHE_MAX_ENTRIES = 1024
# 그룹웨어에 동시에 물어보는 수. 넘으면 기다리지 않고 "물어볼 수 없다"로 답한다.
# 확인은 목록·상세 조회와 같은 스레드를 쓰므로, 느린 그룹웨어가 그 스레드를 다 붙잡지 못하게 한다.
MAX_CONCURRENT_FETCHES = 8
FETCH_TIMEOUT_SECONDS = 3
READ_CHUNK_BYTES = 8192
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
    # 프록시 환경 변수를 따르지 않는다. 세션 쿠키를 제3의 프록시에 보여 주지 않기 위해서다.
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + FETCH_TIMEOUT_SECONDS
    body = b""
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            # 소켓 제한 시간은 읽기 한 번마다 다시 센다. 조금씩 흘려보내는 응답을 전체 시간으로 끊는다.
            while chunk := response.read1(READ_CHUNK_BYTES):
                body += chunk
                if len(body) > MAX_SESSION_BYTES:
                    raise AuthUnavailable("그룹웨어 세션 응답이 너무 크다")
                if time.monotonic() > deadline:
                    raise AuthUnavailable("그룹웨어 세션 응답이 너무 느리다")
    except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
        raise AuthUnavailable(f"그룹웨어 세션 확인 주소에 닿지 못했다: {error}") from error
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
        # 쿠키의 해시 -> (잊는 시각, 사용자). 사용자가 None 이면 로그인하지 않은 쿠키다.
        self._cache: dict[str, tuple[float, User | None]] = {}
        self._lock = threading.Lock()
        self._fetch_slots = threading.BoundedSemaphore(MAX_CONCURRENT_FETCHES)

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

        if not self._fetch_slots.acquire(blocking=False):
            raise AuthUnavailable("그룹웨어에 물어보는 요청이 몰려 있다")
        try:
            user = _user(fetch_session(self._session_url, cookies))
        finally:
            self._fetch_slots.release()

        with self._lock:
            self._cache.pop(key, None)  # 다시 넣어 가장 새 항목으로 만든다
            if len(self._cache) >= CACHE_MAX_ENTRIES:
                for stale in [k for k, (expires, _) in self._cache.items() if expires <= now]:
                    del self._cache[stale]
            while len(self._cache) >= CACHE_MAX_ENTRIES:
                del self._cache[next(iter(self._cache))]  # 가장 오래전에 넣은 것부터
            self._cache[key] = (now + (CACHE_SECONDS if user else REJECT_SECONDS), user)
        return user
