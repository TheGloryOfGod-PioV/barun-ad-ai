"""Local browser boundary. No cookies, keys on disk, or cross-tab credentials."""
import asyncio
import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from app.config import active_tab, settings

LOOPBACK = {"127.0.0.1", "::1"}
HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?")
TAB = re.compile(r"[a-f0-9]{64}")
IDLE_SECONDS = 1800
MAX_TABS = 32
LIMITS = {"/api/keys/check": 8192, "/api/check": 96_000,
          "/api/check/stream": 96_000, "/api/extract-image": 5_700_000,
          "/api/batch": 512_000, "/api/batch/stream": 512_000,
          "/api/chat": 25_000_000}
_lock = threading.RLock()
_tabs = {}
_key_times = deque()
_pending = 0
_day = None
_units = 0
_calls = 0


@dataclass(repr=False)
class Tab:
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    client: object = None
    touched: float = field(default_factory=time.monotonic)
    active: int = 0
    units: int = 0
    day: object = None
    client_lock: object = field(default_factory=threading.RLock)

    def clear(self, provider=None):
        with self.client_lock:
            if provider in (None, "OpenAI"):
                self.openai_api_key = ""
                if self.client is not None:
                    self.client.close()
                    self.client = None
            if provider in (None, "Anthropic"):
                self.anthropic_api_key = ""


def purge(all_tabs=False):
    with _lock:
        for name, tab in list(_tabs.items()):
            if not tab.active and (all_tabs or time.monotonic() - tab.touched >= IDLE_SECONDS):
                tab.clear()
                del _tabs[name]


async def expire():
    while True:
        await asyncio.sleep(30)
        purge()


def reserve(payload, output=0):
    """Per attempt, before cloud transport. Conservative workload units, not money."""
    from app.ai_calls import AIError
    global _day, _units, _calls
    tab = active_tab.get()
    # This counter is independent of the per-IP document allowance.
    weight = len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) + output
    with _lock:
        today = date.today()
        if _day != today:
            _day, _units, _calls = today, 0, 0
        if tab is not None and tab.day != today:
            tab.day, tab.units = today, 0
        if (_calls >= 400 or _units + weight > settings.cloud_daily_units or
                (tab is not None and tab.units + weight > settings.cloud_tab_units)):
            raise AIError("오늘의 클라우드 처리 한도에 도달했습니다. 로컬 AI 또는 No AI를 이용해 주세요.", 429)
        _calls += 1
        _units += weight
        if tab is not None:
            tab.units += weight


def deny(status, text):
    return JSONResponse({"detail": text}, status_code=status, headers={"Cache-Control": "no-store"})


async def bounded(receive, cap):
    body = bytearray()
    async with asyncio.timeout(20):
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return None
            part = msg.get("body", b"")
            if len(body) + len(part) > cap:
                raise OverflowError
            body.extend(part)
            if not msg.get("more_body", False):
                return bytes(body)


class LocalOnly:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _pending
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        hdr = Headers(scope=scope)
        host = hdr.get("host", "").lower()
        origin = hdr.get("origin")
        method, path = scope["method"], scope["path"].rstrip("/") or "/"
        post = method == "POST"
        key_req = path == "/api/keys/check"
        session = hdr.get("x-barun-tab", "")
        expected = scope["scheme"] + "://" + host

        async def safe_send(msg):
            if msg["type"] == "http.response.start":
                h = MutableHeaders(scope=msg)
                h["X-Content-Type-Options"] = "nosniff"
                h["X-Frame-Options"] = "DENY"
                h["Referrer-Policy"] = "no-referrer"
                h["Cross-Origin-Resource-Policy"] = "same-origin"
                h["Cross-Origin-Opener-Policy"] = "same-origin"
                h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
                h["Content-Security-Policy"] = (
                    "default-src 'self'; base-uri 'none'; object-src 'none'; "
                    "script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "font-src 'self'; img-src 'self' data: blob:; connect-src 'self'; "
                    "frame-ancestors 'none'; form-action 'none'")
                if path.startswith("/api/") or path == "/":
                    h["Cache-Control"] = "no-store"
            await send(msg)

        async def reject(code, msg):
            await deny(code, msg)(scope, receive, safe_send)

        if (not scope.get("client") or scope["client"][0] not in LOOPBACK
                or not HOST.fullmatch(host) or len(hdr.getlist("host")) != 1
                or (origin is not None and origin != expected)
                or len(hdr.getlist("origin")) > 1
                or (path.startswith("/api/") and hdr.get("sec-fetch-site", "same-origin") != "same-origin")
                or (post and origin != expected)
                or (key_req and not session)
                or (session and not TAB.fullmatch(session))
                or any(k in hdr for k in ("forwarded","x-forwarded-for","x-forwarded-host","x-forwarded-proto"))):
            return await reject(403, "이 PC의 앱 화면에서만 사용할 수 있습니다.")
        if method not in ("GET", "HEAD", "POST") or (post and path not in LIMITS):
            return await reject(405, "지원하지 않는 요청입니다.")
        if post:
            if hdr.get("content-type", "").split(";")[0].strip().lower() != "application/json" or "content-encoding" in hdr:
                return await reject(415, "JSON 요청만 사용할 수 있습니다.")
            size = hdr.get("content-length", "0")
            if not size.isdecimal() or len(size) > 10 or int(size) > LIMITS[path]:
                return await reject(413, "요청 용량이 너무 큽니다.")
        limited = post or path == "/api/local-models"
        if not limited and not path.startswith("/api/"):
            return await self.app(scope, receive, safe_send)
        error = None
        tab = None
        with _lock:
            purge()
            now = time.monotonic()
            while _key_times and _key_times[0] <= now - 60:
                _key_times.popleft()
            if limited and _pending >= 6:
                error = "동시에 처리할 수 있는 작업 수를 초과했습니다."
            elif key_req and len(_key_times) >= 30:
                error = "키 확인 요청이 많습니다. 잠시 후 다시 시도해 주세요."
            elif key_req and session not in _tabs and len(_tabs) >= MAX_TABS:
                error = "연결된 창이 많습니다. 사용하지 않는 창의 연결을 해제해 주세요."
            else:
                if key_req:
                    _key_times.append(now)
                    tab = _tabs.setdefault(session, Tab())
                else:
                    tab = _tabs.get(session) if session else None
                if tab:
                    tab.active += 1
                    tab.touched = now
                if limited:
                    _pending += 1
        if error:
            return await reject(429, error)
        token = active_tab.set(tab)
        try:
            if not post:
                return await self.app(scope, receive, safe_send)
            try:
                data = await bounded(receive, LIMITS[path])
            except OverflowError:
                return await reject(413, "요청 용량이 너무 큽니다.")
            except TimeoutError:
                return await reject(408, "입력 수신 시간이 초과됐습니다.")
            if data is None:
                return

            async def replay():
                nonlocal data
                if data is None:
                    return await receive()
                body, data = data, None
                return {"type": "http.request", "body": body, "more_body": False}
            await self.app(scope, replay, safe_send)
        finally:
            active_tab.reset(token)
            with _lock:
                if limited:
                    _pending -= 1
                if tab:
                    tab.active -= 1
                    tab.touched = time.monotonic()
                    if not tab.active and not (tab.openai_api_key or tab.anthropic_api_key):
                        _tabs.pop(session, None)
