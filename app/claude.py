"""Claude Messages API. 모델이 생성한 JSON은 GPT와 같은 Pydantic 모델로 다시 검증한다."""

from __future__ import annotations

from functools import lru_cache
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app import ai_calls
from app.privacy import reserve
from app.config import settings
from app.model_profiles import CLAUDE_DEFAULT_TOKENS

T = TypeVar("T", bound=BaseModel)
_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"


class ClaudeError(ai_calls.AIError):
    """사용자에게 공개할 수 있는 Claude 응답 오류."""


@lru_cache(maxsize=1)
def client() -> httpx.Client:
    return httpx.Client(timeout=ai_calls.TIMEOUT_SECONDS, follow_redirects=False, trust_env=False)


@lru_cache(maxsize=16)
def _schema(form: type[BaseModel]) -> dict[str, Any]:
    schema = form.model_json_schema()

    def close_objects(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                node["additionalProperties"] = False
            for child in node.values():
                close_objects(child)
        elif isinstance(node, list):
            for child in node:
                close_objects(child)

    close_objects(schema)
    return schema


def _message(**payload: Any) -> str:
    if not settings.anthropic_api_key:
        raise ClaudeError("설정에서 Claude API 키를 입력하고 연결을 확인해 주세요.", 503)
    reserve(payload, payload.get("max_tokens", 128000))
    response = client().post(
        _URL,
        headers={"x-api-key": settings.anthropic_api_key, "anthropic-version": API_VERSION},
        json=payload,
    )
    if response.status_code != 200:
        raise ai_calls.status_error(response)
    try:
        body = response.json()
    except ValueError:
        raise ClaudeError("Claude가 읽을 수 없는 응답을 보냈습니다.") from None
    stop = body.get("stop_reason") if isinstance(body, dict) else None
    if stop == "max_tokens":
        limit = payload["max_tokens"]
        usage = body.get("usage")
        output = usage.get("output_tokens") if isinstance(usage, dict) else None
        used = f" · API가 보고한 출력 {output:,}토큰" if type(output) is int and output >= 0 else ""
        raise ClaudeError(f"출력 토큰 한도에 도달해 답변이 잘렸습니다. (요청 한도 {limit:,}토큰{used})")
    if stop == "refusal":
        raise ClaudeError("모델이 답변을 거절했습니다.")
    if stop == "model_context_window_exceeded":
        raise ClaudeError("모델의 문맥 길이 한도에 도달해 답변이 중단됐습니다.")
    if stop != "end_turn":
        raise ClaudeError("Claude가 답변 작성을 완료하지 못했습니다.")
    blocks = body.get("content")
    if isinstance(blocks, list):
        texts = [
            block["text"] for block in blocks
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        if text := "\n".join(texts).strip():
            return text
    raise ClaudeError("Claude가 답변을 반환하지 않았습니다.")


def parse(
    model: str, system: str, user: str, form: type[T], history: list[dict[str, str]] | None = None,
    *, effort: str = "", max_tokens: int = 0, images: list[str] | None = None,
) -> T:
    # Claude는 첫 발화가 사용자여야 한다. 최근 대화만 자른 경우 맨 앞의 고립된 답을 뺀다.
    content = [*map(_image_block, images), {"type": "text", "text": user}] if images else user
    messages = [*(history or []), {"role": "user", "content": content}]
    while messages[0]["role"] == "assistant":
        messages.pop(0)
    output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": _schema(form)}}
    if effort:
        output_config["effort"] = effort
    text = _message(
        model=model,
        system=system,
        messages=messages,
        max_tokens=max_tokens or CLAUDE_DEFAULT_TOKENS,
        output_config=output_config,
    )
    try:
        return form.model_validate_json(text)
    except ValidationError:
        raise ClaudeError("Claude 응답이 지정한 형식과 일치하지 않습니다.") from None


def _image_block(data_url: str) -> dict[str, Any]:
    header, data = data_url.split(",", 1)
    media_type = header.removeprefix("data:").removesuffix(";base64")
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def read_image(model: str, prompt: str, data_url: str) -> str:
    return _message(
        model=model,
        max_tokens=4096,
        messages=[{"role": "user", "content": [
            _image_block(data_url),
            {"type": "text", "text": prompt},
        ]}],
    )
