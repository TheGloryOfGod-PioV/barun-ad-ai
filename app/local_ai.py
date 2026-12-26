"""서버와 같은 PC에서 실행 중인 Ollama의 설치된 모델만 사용한다."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app import ai_calls
from app.ai_calls import AIError
from app.model_profiles import Profile

_URL = "http://127.0.0.1:11434"
# 프롬프트, 추론, JSON 답변이 함께 쓰는 공간이다. 출력 토큰 한도가 아니다.
_DEFAULT_CONTEXT = 16_384
_MAX_AUTO_CONTEXT = 65_536


def _context_sizes(details: dict) -> tuple[int, int]:
    info = details.get("model_info") or {}
    arch = info.get("general.architecture") or (details.get("details") or {}).get("family")
    limit = info.get(f"{arch}.context_length")
    if type(limit) is not int or limit <= 0:
        limit = 0
    # 모델에 더 큰 문맥을 직접 지정했다면 유지한다.
    parameter = re.search(r"(?m)^num_ctx[ \t]+([0-9]+)", details.get("parameters") or "")
    configured = int(parameter[1]) if parameter else 0
    limit = limit or max(configured, _MAX_AUTO_CONTEXT)
    initial = min(limit, max(configured, _DEFAULT_CONTEXT))
    return initial, min(limit, max(initial, _MAX_AUTO_CONTEXT))


_OFFLINE = "로컬 AI에 연결할 수 없습니다. 이 PC에서 Ollama를 실행한 뒤 설정에서 목록을 새로고침해 주세요."
_MISSING = "선택한 로컬 모델을 사용할 수 없습니다. 설정에서 모델 목록을 새로고침해 주세요."


def _context_needed(response: httpx.Response) -> int:
    """Ollama가 생성 전에 문맥 부족으로 거절한 경우에만 실제 입력 토큰 수를 읽는다."""
    if response.status_code != 400:
        return 0
    try:
        detail = response.json()
        # Ollama 버전에 따라 내부 엔진의 오류가 JSON 문자열로 한 번 더 감싸진다.
        for _ in range(2):
            if isinstance(detail, dict) and "error" in detail:
                detail = detail["error"]
            if isinstance(detail, str):
                detail = json.loads(detail)
    except ValueError:
        return 0
    if not isinstance(detail, dict) or detail.get("type") != "exceed_context_size_error":
        return 0
    tokens = detail.get("n_prompt_tokens")
    return tokens if type(tokens) is int and tokens > 0 else 0


def _send(client: httpx.Client, path: str, body: dict | None) -> httpx.Response:
    try:
        return client.get(path) if body is None else client.post(path, json=body)
    except httpx.TimeoutException:
        if path == "/api/chat":
            raise
        raise AIError("Ollama 모델 정보 조회 시간이 초과됐습니다. 목록을 새로고침해 주세요.", 504) from None
    except httpx.TransportError:
        raise AIError(_OFFLINE, 503, retry=path == "/api/chat") from None


def _request(
    client: httpx.Client, path: str, body: dict | None = None, *,
    context_limit: int = _MAX_AUTO_CONTEXT,
) -> dict:
    response = _send(client, path, body)
    if path == "/api/chat" and body:
        # 입력 거절(HTTP 400)과 생성 도중 중단(HTTP 200) 모두 한 번만 확장한다.
        needed = _context_needed(response)
        if not needed and response.is_success:
            data = _decode(response)
            if data.get("done_reason") != "length":
                return data
        if needed or response.is_success:
            options = body["options"]
            current = options.get("num_ctx", _DEFAULT_CONTEXT)
            target = max(2 * current, (1 << (2 * needed - 1).bit_length()) if needed else 0)
            size = min(target, context_limit)
            if size > max(current, needed):
                payload = {**body, "options": {**options, "num_ctx": size}}
                response = _send(client, path, payload)
            if _context_needed(response):
                raise AIError("로컬 모델의 문맥에 입력 전체가 들어가지 않습니다. 입력을 줄이거나 더 긴 문맥을 지원하는 모델을 선택해 주세요.", 400)
    return _decode(response)


def _decode(response: httpx.Response) -> dict:
    if response.status_code == 404:
        raise AIError(_MISSING, 400)
    if not response.is_success:
        # Ollama의 원본 오류에는 파일 경로나 입력이 포함될 수 있다.
        if "memory" in response.text.lower() or "out of vram" in response.text.lower():
            raise AIError("로컬 모델을 실행할 메모리가 부족합니다. 더 작은 모델을 선택해 주세요.", 503)
        raise AIError(f"Ollama가 요청을 처리하지 못했습니다. (HTTP {response.status_code})",
                      503, retry=response.status_code in (429, 502, 503, 504))
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("error"):
        raise AIError("Ollama의 응답 형식을 확인할 수 없습니다.")
    return data


def _eligible(name: str, info: dict) -> bool:
    return bool(
        isinstance(name, str) and 0 < len(name) <= 121
        and re.fullmatch(r"[a-zA-Z0-9._/-]+(?::[a-zA-Z0-9._-]+)?", name)
        and not name.startswith(("/", ".")) and ".." not in name
        and not re.search(r"(?:^|[-:/])cloud(?:$|[-:/])|ocr", name, re.I)
        and not info.get("remote_model") and not info.get("remote_host")
    )


def _profile(client: httpx.Client, name: str) -> tuple[Profile, dict]:
    if not _eligible(name, {}):
        raise AIError(_MISSING, 400)
    details = _request(client, "/api/show", {"model": name})
    capabilities = details.get("capabilities") or []
    if not _eligible(name, details) or "completion" not in capabilities:
        raise AIError(_MISSING, 400)
    levels = ()
    if "thinking" in capabilities:
        family = (details.get("details") or {}).get("family")
        levels = ("low", "medium", "high") if family == "gptoss" else ("none", "on")
    profile = Profile(id="ollama:" + name, name=name, vision="vision" in capabilities, effort_levels=levels)
    return profile, details


def profiles(only: set[str] | None = None) -> list[Profile]:
    """목록 조회에는 문구를 보내지 않는다. 실행할 때는 선택한 모델만 다시 확인한다."""
    result = []
    with httpx.Client(base_url=_URL, trust_env=False, follow_redirects=False, timeout=8) as client:
        entries = _request(client, "/api/tags").get("models")
        if not isinstance(entries, list):
            raise AIError("Ollama가 설치된 모델 목록을 반환하지 않았습니다.")
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name", "")
            if not _eligible(name, entry) or (only and "ollama:" + name not in only):
                continue
            try:
                profile, _ = _profile(client, name)
                result.append(profile)
            except AIError as exc:
                if only or exc.status != 400:
                    raise
    if only and only != {p.id for p in result}:
        raise AIError(_MISSING, 400)
    return sorted(result, key=lambda p: (p.name != "qwen3:8b", p.name.casefold()))


def copy_schema(form: Any, targets: dict[int, str], facts: str) -> dict:
    """작은 모델도 근거 칸에는 새 카피 대신 실제 자료의 구절만 고를 수 있도록 한다."""
    schema = form.model_json_schema()
    schema["properties"]["fixes"]["maxItems"] = len(targets)
    fields = schema["$defs"]["LLMAdFix"]["properties"]
    fields["number"]["enum"] = list(targets)
    pieces = [part.strip() for part in re.split(r"[\n]+|(?<=[.!?])\s+", facts) if part.strip()]
    if pieces:
        citations = list(dict.fromkeys([*pieces, ""]))
        for slot in schema["$defs"]["LLMAdBasis"]["properties"].values():
            slot["enum"] = citations
    return schema


def _generate(
    model: str, messages: list[dict], schema: dict | None = None, effort: str = "",
) -> str:
    name = model.removeprefix("ollama:")
    # 고정 루프백 주소만 사용한다. 프록시, 리디렉션과 외부 모델로의 대체를 허용하지 않는다.
    with httpx.Client(base_url=_URL, trust_env=False, follow_redirects=False, timeout=8) as client:
        profile, details = _profile(client, name)
        context, limit = _context_sizes(details)
        if any(m.get("images") for m in messages) and not profile.vision:
            raise AIError("이 로컬 모델은 이미지를 읽지 못합니다. 이미지 지원 모델을 선택해 주세요.", 400)
        payload = {
            "model": name, "messages": messages, "stream": False,
            # 출력 토큰 수를 제한하지 않는다. 입력이 길어도 앞부분을 몰래 생략하지 않는다.
            "truncate": False,
            "options": {"num_predict": -1, "num_ctx": context, "temperature": 0},
        }
        if profile.effort_levels and effort != "none":
            payload["options"].pop("temperature")
        if schema:
            payload["format"] = schema
        if effort:
            if effort not in profile.effort_levels:
                raise AIError("로컬 모델이 이 추론 수준을 지원하지 않습니다.", 400)
            payload["think"] = {"on": True, "none": False}.get(effort, effort)
        client.timeout = ai_calls.LOCAL_TIMEOUT_SECONDS
        data = _request(client, "/api/chat", payload, context_limit=limit)
    if data.get("done_reason") == "length":
        raise AIError("Ollama가 문맥 길이 한도에 도달해 응답을 중단했습니다. 입력을 줄이거나 더 긴 문맥을 지원하는 모델을 선택해 주세요.")
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise AIError("로컬 모델이 빈 답변을 반환했습니다.")
    return content.strip()


def parse(
    model: str, system: str, user: str, form: Any, history: list | None, effort: str, *,
    schema: dict | None = None, images: list[str] | None = None,
) -> Any:
    turn: dict[str, Any] = {"role": "user", "content": user}
    if images:
        turn["images"] = [url.split(",", 1)[1] for url in images]
    messages = [
        {"role": "system", "content": system},
        *(history or []),
        turn,
    ]
    text = _generate(model, messages, schema or form.model_json_schema(), effort)
    return form.model_validate_json(text)


def read_image(model: str, prompt: str, data_url: str) -> str:
    return _generate(model, [{"role": "user", "content": prompt, "images": [data_url.split(",", 1)[1]]}])
