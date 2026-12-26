"""현재 탭에서 확인한 키를 해당 탭의 임시 메모리에만 보관한다."""
from __future__ import annotations

import re
import threading
import time
from typing import Literal

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr

from app import ai_calls, claude
from app.config import settings

CHECK_PATH = "/api/keys/check"
_NO_CACHE = {"Cache-Control": "no-store"}
_LOCAL = {"127.0.0.1", "::1"}
_CHECKING = threading.Lock()
_STATE = threading.Lock()
_active_jobs = 0


class KeyCheck(BaseModel):
    provider: Literal["OpenAI", "Anthropic"]
    disconnect: bool = False
    # null로 요청한 경우에만 서버에 이미 있는 키를 다시 확인한다.
    api_key: SecretStr | None = Field(repr=False)


class TrackJobs:
    """점검·일괄 점검 스트림이 끝나기 전에 키나 검색 방식이 바뀌지 않게 한다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _active_jobs
        if scope.get("method") != "POST" or scope["path"] == CHECK_PATH:
            return await self.app(scope, receive, send)
        with _STATE:
            _active_jobs += 1
        try:
            await self.app(scope, receive, send)
        finally:
            with _STATE:
                _active_jobs -= 1


def _error(detail: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=_NO_CACHE)


def _local_settings(request: Request) -> bool:
    headers = request.headers
    return bool(
        request.client and request.client.host in _LOCAL
        and request.url.hostname in _LOCAL | {"localhost"}
        and headers.get("origin") == str(request.base_url).rstrip("/")
        and headers.get("sec-fetch-site", "same-origin") == "same-origin"
        and headers.get("x-key-check") == "1"
        and headers.get("content-type", "").split(";")[0].lower() == "application/json"
    )


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(12, connect=5), follow_redirects=False, trust_env=False)


def _probe(provider: str, key: str) -> str:
    """실제 모델 목록만 읽는다. 키가 포함될 수 있는 원본 오류·응답·헤더는 반환하지 않는다."""
    if provider == "OpenAI":
        url = "https://api.openai.com/v1/models"
        headers = {"Authorization": f"Bearer {key}"}
    else:
        url = "https://api.anthropic.com/v1/models?limit=1"
        headers = {"x-api-key": key, "anthropic-version": claude.API_VERSION}
    try:
        with _client() as client:
            response = client.get(url, headers=headers)
    except httpx.ConnectTimeout:
        return "5초 안에 서비스에 연결하지 못했습니다. 인터넷 연결을 확인해 주세요."
    except httpx.TimeoutException:
        return "API 응답 대기 시간이 초과됐습니다. 잠시 후 다시 확인해 주세요."
    except httpx.ConnectError as exc:
        if "certificate" in str(exc).lower():
            return "서버 인증서를 확인하지 못했습니다. PC 시간과 네트워크 보안 설정을 확인해 주세요."
        return "서비스에 연결하지 못했습니다. 인터넷 연결과 방화벽 설정을 확인해 주세요."
    except httpx.HTTPError:
        return "통신 도중 오류가 발생했습니다. 네트워크를 확인하고 다시 시도해 주세요."

    status = response.status_code
    if status == 401:
        return "API 키 인증에 실패했습니다. 키가 정확한지, 만료·폐기됐는지 확인해 주세요. (HTTP 401)"
    if status == 403:
        return "모델 목록 접근이 거부됐습니다. 계정과 키의 모델 조회 권한을 확인해 주세요. (HTTP 403)"
    if status == 402:
        return "결제 상태와 사용 가능한 잔액을 확인해 주세요. (HTTP 402)"
    if 300 <= status < 400:
        return f"서비스가 다른 주소로 연결을 요청해 중단했습니다. (HTTP {status})"
    if status != 200:
        return str(ai_calls.status_error(response))
    try:
        body = response.json()
    except ValueError:
        body = None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or (data and not any(
        isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip() for item in data
    )):
        return "서비스의 응답에서 모델 목록을 읽지 못했습니다. 잠시 후 다시 확인해 주세요."
    if not data:
        return "인증은 됐지만 사용 가능한 모델이 없습니다. 프로젝트의 모델 권한을 확인해 주세요."
    return ""


def check(payload: KeyCheck, request: Request) -> JSONResponse:
    if not _local_settings(request):
        return _error("앱을 실행한 PC에서 127.0.0.1 또는 localhost로 접속해 확인해 주세요.", 403)
    if not _CHECKING.acquire(blocking=False):
        return _error("이미 다른 키를 확인 중입니다. 잠시 후 다시 시도해 주세요.", 409)
    try:
        field = "openai_api_key" if payload.provider == "OpenAI" else "anthropic_api_key"
        if payload.disconnect:
            with _STATE:
                if _active_jobs:
                    return _error("진행 중인 점검이 끝난 뒤 연결을 해제해 주세요.", 409)
                settings.tab.clear(payload.provider)
                return JSONResponse({
                    "provider": payload.provider, "connected": False,
                    "configured_providers": settings.configured_providers,
                    "mode": settings.mode, "search_mode": settings.index_mode,
                    "text_model": settings.model_label,
                }, headers=_NO_CACHE)
        current = getattr(settings, field)
        key = current if payload.api_key is None else payload.api_key.get_secret_value().strip()
        if not key:
            return _error("확인할 API 키를 입력해 주세요.")
        if not re.fullmatch(r"[!-~]{1,4096}", key):
            return _error("키에 공백이나 잘못된 문자가 있거나 너무 깁니다. API 키만 복사해 주세요.")
        if payload.provider == "OpenAI" and key.startswith("sk-ant-"):
            return _error("Claude 키입니다. Anthropic 입력란에서 확인해 주세요.")
        if payload.provider == "Anthropic" and key.startswith(("sk-proj-", "sk-svcacct-")):
            return _error("OpenAI 키입니다. OpenAI 입력란에서 확인해 주세요.")

        started = time.monotonic()
        error = _probe(payload.provider, key)
        if error:
            return _error(error, 502)
        # HTTPX의 구간별 제한과 별개로, 화면 대기가 끝난 뒤 늦게 도착한 키는 적용하지 않는다.
        if time.monotonic() - started >= 20:
            return _error("연결 확인 시간이 초과되어 키를 적용하지 않았습니다. 다시 확인해 주세요.", 504)
        with _STATE:
            if key != current and _active_jobs:
                return _error("인증은 됐지만 진행 중인 작업이 있어 적용하지 못했습니다. 작업이 끝나면 다시 확인해 주세요.", 409)
            if current != key:
                settings.tab.clear(payload.provider)
                setattr(settings, field, key)
            return JSONResponse({
                "provider": payload.provider, "connected": True,
                "configured_providers": settings.configured_providers,
                "mode": settings.mode, "search_mode": settings.index_mode,
                "text_model": settings.model_label,
            }, headers=_NO_CACHE)
    finally:
        _CHECKING.release()
