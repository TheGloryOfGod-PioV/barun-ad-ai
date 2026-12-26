"""클라우드와 로컬 AI의 요청별 대기 한도, 재시도, 외부에 공개할 오류 설명."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from typing import TypeVar

import httpx
import openai
from pydantic import ValidationError

TIMEOUT_SECONDS = 240.0
LOCAL_TIMEOUT_SECONDS = 480.0
MAX_RETRIES = 3
T = TypeVar("T")


class AIError(Exception):
    """앱이 작성한 문구만 담는다. API 원문, 입력, 키와 헤더는 포함하지 않는다."""

    def __init__(self, message: str, status: int = 502, *, retry: bool = False, delay: float = 0):
        super().__init__(message)
        self.status = status
        self.retry = retry
        self.delay = delay


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("retry-after", "")
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    return max(0, seconds)


def status_error(response: httpx.Response) -> AIError:
    """서비스의 오류 코드를 우선 사용한다. 모르는 응답은 HTTP 상태까지만 설명한다."""
    code = response.status_code
    try:
        body = response.json()
    except (ValueError, httpx.ResponseNotRead):
        body = {}
    error = body.get("error", body) if isinstance(body, dict) else {}
    if not isinstance(error, dict):
        error = {}
    tags = {str(error.get(key, "")) for key in ("code", "type")}
    msg = str(error.get("message", "")).lower()
    transient = False
    if tags & {"insufficient_quota", "billing_hard_limit_reached", "credit_balance_too_low",
               "insufficient_credits", "billing_error"} or "credit balance is too low" in msg:
        reason = "API 사용 한도 또는 잔액이 부족합니다. 결제 상태와 사용 한도를 확인해 주세요."
    elif code == 401 or "invalid_api_key" in tags:
        reason = "API 인증에 실패했습니다. 서버에 등록한 API 키를 확인해 주세요."
    elif code == 403:
        reason = "서비스가 접근을 거부했습니다. 계정과 모델 사용 권한을 확인해 주세요."
    elif code == 404 or "model_not_found" in tags:
        reason = "요청한 모델이나 API 경로에 접근할 수 없습니다. 모델 이름과 권한을 확인해 주세요."
    elif "context_length_exceeded" in tags:
        reason = "모델이 처리할 수 있는 문맥 길이를 초과했습니다. 입력을 줄여 주세요."
    elif tags & {"unsupported_parameter", "unsupported_value", "invalid_parameter"}:
        reason = "모델이 요청한 설정값을 지원하지 않습니다. 모델과 추론 설정을 확인해 주세요."
    elif tags & {"content_filter", "content_policy_violation", "safety_violation"}:
        reason = "서비스가 콘텐츠 정책에 따라 요청을 차단했습니다."
    elif code == 413:
        reason = "서비스가 허용한 요청 크기를 초과했습니다."
    elif code in (400, 422):
        reason = "서비스가 요청 형식이나 입력값을 거부했습니다."
    elif code in (408, 409, 429, 500, 502, 503, 504, 529):
        transient = True
        reason = {
            408: "서비스에서 요청 시간이 초과됐습니다.",
            409: "서비스에서 요청 처리 중 충돌이 발생했습니다.",
            429: "요청 빈도 또는 토큰 처리 한도에 도달했습니다.",
            500: "서비스 내부 오류가 발생했습니다.",
            502: "중계 서버가 올바른 응답을 받지 못했습니다.",
            503: "서비스를 일시적으로 사용할 수 없습니다.",
            504: "중계 서버에서 응답 대기 시간이 초과됐습니다.",
            529: "서비스에 요청이 몰려 처리하지 못했습니다.",
        }[code]
    else:
        reason = "서비스가 오류를 반환했습니다. 세부 원인은 확인되지 않았습니다."
        transient = 500 <= code < 600 and code not in (501, 505)
    delay = _retry_after(response) if transient else 0
    retry = transient and response.headers.get("x-should-retry") != "false" and delay <= TIMEOUT_SECONDS
    if delay > TIMEOUT_SECONDS:
        reason += " 서비스가 4분보다 긴 대기를 요청했습니다."
    return AIError(f"{reason} (HTTP {code})", 504 if code in (408, 504) else 503, retry=retry, delay=delay)


def explain(exc: Exception, *, provider: str = "") -> AIError:
    if isinstance(exc, AIError):
        return exc
    if isinstance(exc, (openai.APIStatusError, httpx.HTTPStatusError)):
        return status_error(exc.response)
    cause = exc.__cause__ if isinstance(exc, openai.APIConnectionError) else exc
    # SDK 버전에 따라 HTTPX 또는 HTTPX2 예외가 원인으로 연결된다.
    transport = type(cause).__name__
    if isinstance(exc, openai.APITimeoutError) or isinstance(cause, httpx.TimeoutException):
        phase = "응답 대기"
        if transport == "ConnectTimeout":
            phase = "연결"
        elif transport == "WriteTimeout":
            phase = "요청 전송"
        elif transport == "PoolTimeout":
            phase = "연결 확보"
        limit = LOCAL_TIMEOUT_SECONDS if provider == "Ollama" else TIMEOUT_SECONDS
        return AIError(f"{phase} 시간 초과 · 시도당 제한 {limit / 60:g}분", 504, retry=True)
    if transport in {"ReadError", "RemoteProtocolError", "WriteError"}:
        return AIError("서비스와 데이터를 주고받던 중 연결이 끊겼습니다.", 503, retry=True)
    if isinstance(exc, (httpx.TransportError, openai.APIConnectionError)):
        return AIError("AI 서비스에 연결하지 못했습니다. 네트워크 상태를 확인해 주세요.", 503, retry=True)
    if isinstance(exc, json.JSONDecodeError):
        return AIError("응답을 JSON 형식으로 읽지 못했습니다.")
    if isinstance(exc, (ValidationError, openai.APIResponseValidationError)):
        return AIError("응답이 요청한 데이터 형식과 일치하지 않습니다.")
    if isinstance(exc, UnicodeError):
        return AIError("요청 또는 응답의 문자 인코딩이 올바르지 않습니다.")
    return AIError("서비스 응답을 처리하지 못했습니다. 세부 원인은 확인되지 않았습니다.")


def run(stage: str, provider: str, send: Callable[[], T]) -> T:
    """하나의 API 요청만 재시도한다. 이미 끝난 점검 단계는 다시 실행하지 않는다."""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return send()
        except (AIError, openai.OpenAIError, httpx.HTTPError, ValidationError, json.JSONDecodeError, UnicodeError) as exc:
            error = explain(exc, provider=provider)
        if not error.retry or attempt == MAX_RETRIES:
            count = f"총 {attempt + 1}회 시도 · 재시도 {attempt}회" if attempt else "1회 시도"
            raise AIError(f"{stage} 실패 · {provider}\n{error}\n{count}", error.status) from None
        time.sleep(max(2 ** attempt, error.delay))
    raise AssertionError("재시도 횟수 확인")
