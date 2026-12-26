"""홍보 문구 과장 표현 점검 도우미 - API 서버.

실행: uv run fastapi dev app/main.py
화면: http://127.0.0.1:8000  /  API 문서: http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import Callable
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date

import openai
from app import privacy
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app import ai_calls, api_keys, llm, local_ai
from app.chat import answer_chat, load_chat_prompt
from app.checker import (
    PromptNotFoundError,
    check_events,
    count_by_type,
    load_ads_prompt,
    load_classify_prompt,
    load_rewrite_prompt,
    load_system_prompt,
    make_meta,
    run_check,
)
from app.config import (
    MAX_BATCH_ITEMS,
    MAX_FACTS_CHARS,
    MAX_IMAGE_BYTES,
    MAX_QUESTION_CHARS,
    MAX_TEXT_CHARS,
    settings,
)
from app.laws import lawbook
from app.model_profiles import Models, Profile, PromptEdits, available_profiles, provider_for
from app.rag import index
from app.schemas import (
    BatchIn,
    BatchItem,
    BatchOut,
    MAX_CHAT_IMAGES,
    ChatIn,
    ChatMessage,
    ChatOut,
    CheckIn,
    CheckOut,
    HealthOut,
    ImageIn,
    ImageOut,
    RuleOut,
)

logger = logging.getLogger("ad-copy-checker")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 설정에 적힌 버전의 프롬프트 파일이 모두 있는지 먼저 본다. 없으면 서버를 켜지 않는다.
    # (상품 종류 판별의 버전 값이 없는 버전을 가리키면, 판별 호출의 오류는 "판별하지 못함"으로
    # 넘어가게 되어 있어 모든 문구가 일반 상품으로 정해지는데도 겉으로는 드러나지 않는다.)
    load_system_prompt()
    load_rewrite_prompt()
    load_ads_prompt()
    load_classify_prompt()
    load_chat_prompt()
    # 로컬만 사용할 때 외부 임베딩 호출이 없도록 문서 색인은 클라우드 검색 때 준비한다.
    task = asyncio.create_task(privacy.expire())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        privacy.purge(all_tabs=True)


app = FastAPI(
    docs_url=None, redoc_url=None, openapi_url=None,
    title="홍보 문구 과장 표현 점검 도우미",
    description="홍보 문구를 점검 기준과 관련 법령 조문에 비춰 보고, 문제 표현과 근거 조항·조문, 지적마다 넣을 수 있는 추천 문구를 돌려준다.",
    version="0.1.0",
    lifespan=lifespan,
)


app.add_middleware(api_keys.TrackJobs)
app.post(api_keys.CHECK_PATH, include_in_schema=False)(api_keys.check)


# ------------------------------------------------------------ 오류 문구 정책
# 화면에는 직접 작성한 사유만 전달한다. API가 돌려준 본문이나 인증 정보는 기록하지 않는다.


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    if request.url.path == api_keys.CHECK_PATH:
        return JSONResponse(status_code=422, content={"detail": "API 서비스와 키 입력 형식을 확인해 주세요."},
                            headers={"Cache-Control": "no-store"})
    detail = "입력 형식이 올바르지 않습니다. 글자 수 제한과 필수 항목을 확인해 주세요."
    if any("images" in err["loc"] for err in exc.errors()):
        detail = f"사진은 한 번에 {MAX_CHAT_IMAGES}장까지, 한 장에 4MB까지 보낼 수 있습니다."
    if any("instructions" in err["loc"] for err in exc.errors()):
        detail = "적용 지침은 항목마다 1,000자까지 입력할 수 있습니다. 입력 형식도 확인해 주세요."
    if any(err["type"] == "too_long" and err["loc"] == ("body", "texts") for err in exc.errors()):
        detail = f"한 번에 {MAX_BATCH_ITEMS}개까지 점검할 수 있습니다."
    return JSONResponse(status_code=422, content={"detail": detail})


def to_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PromptNotFoundError):
        return HTTPException(503, "서버에서 필요한 프롬프트 파일을 찾지 못했습니다.")
    error = ai_calls.explain(exc)
    logger.warning("AI 호출 실패 (%s) %s", error.status, str(error).replace("\n", " · "))
    return HTTPException(error.status, str(error))


_AI_ERRORS = (ai_calls.AIError, PromptNotFoundError, openai.OpenAIError)


# ------------------------------------------------------------ 사용량 제한
# 실제 호출 모드에서는 요청마다 비용이 들기 때문에 접속 주소별 하루 횟수를 제한한다.
# 서버를 다시 켜면 초기화되는 단순한 방식이다.

_usage: dict[str, tuple[str, int]] = {}
_usage_lock = threading.Lock()


def charge(request: Request, cost: int = 1) -> None:
    if settings.mode != "real":
        return
    address = request.client.host if request.client else "unknown"
    today = date.today().isoformat()
    with _usage_lock:
        day, used = _usage.get(address, (today, 0))
        if day != today:
            used = 0
        if used + cost > settings.daily_limit:
            raise HTTPException(
                429, "오늘 사용할 수 있는 횟수를 모두 썼습니다. 내일 다시 이용해 주세요."
            )
        _usage[address] = (today, used + cost)


# ------------------------------------------------------------ 엔드포인트


def _require_provider(model_id: str) -> None:
    provider = provider_for(model_id)
    if settings.mode == "real" and provider not in settings.configured_providers:
        raise HTTPException(503, f"설정의 클라우드 API에서 {provider} 키를 입력하고 연결을 확인해 주세요.")


def _models(
    model: str, rewrite_model: str = "", *, review_effort: str = "",
    rewrite_effort: str = "", review_max_tokens: int = 0, rewrite_max_tokens: int = 0,
    image: bool = False, instructions: PromptEdits = PromptEdits(),
) -> Models:
    chosen = {model or settings.text_model, rewrite_model or model or settings.text_model}
    local = {name for name in chosen if provider_for(name) == "Ollama"}
    if local and chosen != local:
        raise HTTPException(400, "로컬 모델과 클라우드 모델을 함께 사용할 수 없습니다.")
    try:
        models = Models.select(
            model, rewrite_model, review_effort=review_effort, rewrite_effort=rewrite_effort,
            review_max_tokens=review_max_tokens, rewrite_max_tokens=rewrite_max_tokens,
            profiles=local_ai.profiles(local) if local else None, instructions=instructions,
        )
    except ai_calls.AIError as exc:
        raise to_http_error(exc) from exc
    except KeyError:
        raise HTTPException(400, "설정에 있는 모델 중에서 다시 선택해 주세요.") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if models.builtin:
        if image:
            raise HTTPException(400, "No AI에서는 이미지를 읽을 수 없습니다. 문구를 직접 입력해 주세요.")
        return models
    if models.local:
        if image and not models.review.vision:
            raise HTTPException(400, "이 로컬 모델은 이미지를 읽지 못합니다. 설정에서 이미지 지원 모델을 선택해 주세요.")
        return models
    if image:
        _require_provider(settings.vision_model or models.review.id)
    else:
        _require_provider(models.review.id)
        if rewrite_model:
            _require_provider(models.writer.id)
    return models


@app.get("/api/local-models", response_model=list[Profile])
def local_models():
    try:
        return local_ai.profiles()
    except ai_calls.AIError as exc:
        raise to_http_error(exc) from exc


@app.get("/api/health", response_model=HealthOut)
def health():
    return HealthOut(
        status="ok",
        default_model=settings.text_model,
        configured_providers=settings.configured_providers,
        search_mode=settings.index_mode,
        model_options=list(available_profiles()),
        fixed_vision_model=settings.vision_model,
        mode=settings.mode,
        text_model=settings.model_label,
        prompt_version=settings.prompt_version,
        rule_count=len(index.rules),
        law_count=len(lawbook.laws),
        provision_count=len(lawbook.provisions),
        laws_checked_on=lawbook.checked_on,
        max_text_chars=MAX_TEXT_CHARS,
        max_facts_chars=MAX_FACTS_CHARS,
        max_batch_items=MAX_BATCH_ITEMS,
        max_question_chars=MAX_QUESTION_CHARS,
    )


@app.get("/api/guidelines", response_model=list[RuleOut])
def guidelines():
    return [
        RuleOut(
            rule_id=rule.rule_id,
            type_code=rule.type_code,
            type_label=rule.type_label,
            title=rule.title,
            body=rule.body,
            laws=list(rule.law_ids),
        )
        for rule in index.rules
    ]


@app.get("/api/laws")
def laws():
    """법령 자료 전체. 조문은 국가법령정보센터 원문을 옮긴 것이며, 화면이 지적 카드와 기준 보기에 쓴다."""
    return lawbook.as_dict()


def _check_models(payload: CheckIn) -> Models:
    return _models(
        payload.model, payload.rewrite_model, instructions=payload.instructions,
        review_effort=payload.review_effort, rewrite_effort=payload.rewrite_effort,
        review_max_tokens=payload.review_max_tokens, rewrite_max_tokens=payload.rewrite_max_tokens,
    )


def _category(payload: CheckIn) -> str:
    category = payload.category.strip()
    if category and not lawbook.is_category(category):
        raise HTTPException(400, "상품 종류를 다시 골라 주세요.")
    return category


@app.post("/api/check", response_model=CheckOut)
def check(payload: CheckIn, request: Request):
    text = payload.text.strip()
    if not text:
        raise HTTPException(400, "점검할 홍보 문구를 입력해 주세요.")
    category = _category(payload)
    models = _check_models(payload)
    if models.cloud:
        charge(request)
    try:
        return run_check(text, payload.product_facts, category=category, models=models)
    except _AI_ERRORS as exc:
        raise to_http_error(exc) from exc


def _line(event: str, data: object) -> str:
    return json.dumps({"event": event, "data": data}, ensure_ascii=False) + "\n"


@app.post("/api/check/stream")
def check_stream(payload: CheckIn, request: Request):
    """점검을 하면서 단계가 끝날 때마다 한 줄씩(JSON) 보낸다.

    화면이 진행 단계를 실제 처리에 맞춰 보여 주고, 추천 문구를 기다리는 동안에도
    지적 내용을 먼저 보여 줄 수 있게 한다. 줄의 순서: search → findings → done.
    중간에 AI 호출이 실패하면 error(지적도 못 보냄) 또는 suggestions_failed(지적은 보냄)를 보낸다.
    """
    text = payload.text.strip()
    if not text:
        raise HTTPException(400, "점검할 홍보 문구를 입력해 주세요.")
    category = _category(payload)
    models = _check_models(payload)
    if models.cloud:
        charge(request)

    def lines():
        sent_findings = False
        try:
            for name, data in check_events(text, payload.product_facts, category=category, models=models):
                if name == "search":
                    yield _line(name, data)
                elif name == "done" and data.copy_error:
                    # 실패 사유와 함께 이전 요청에서 이미 받은 제안도 유지한다.
                    yield _line("suggestions_failed", {"detail": data.copy_error, "result": data.model_dump()})
                else:
                    sent_findings = True
                    yield _line(name, data.model_dump())
        except _AI_ERRORS as exc:
            detail = to_http_error(exc).detail
            yield _line("suggestions_failed" if sent_findings else "error", {"detail": detail})

    return StreamingResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


_DATA_URL = re.compile(r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}$")


def _checked_image(value: str) -> str:
    data_url = value.strip()
    if not _DATA_URL.match(data_url):
        raise HTTPException(400, "PNG, JPG, WEBP 이미지만 읽을 수 있습니다.")
    # 인코딩 끝의 패딩은 파일 바이트 수에 포함하지 않는다. 본문 복사도 피한다.
    encoded_length = len(data_url) - data_url.index(",") - 1
    padding = 2 if data_url.endswith("==") else int(data_url.endswith("="))
    if encoded_length % 4:
        raise HTTPException(400, "이미지 데이터 형식을 확인해 주세요.")
    if encoded_length // 4 * 3 - padding > MAX_IMAGE_BYTES:
        raise HTTPException(413, "이미지가 너무 큽니다. 4MB 이하 이미지를 올려 주세요.")
    from app.images import checked
    if not checked(data_url):
        raise HTTPException(400, "이미지의 실제 형식이나 해상도를 확인해 주세요. 최대 4,096px, 1,200만 화소입니다.")
    return data_url


@app.post("/api/extract-image", response_model=ImageOut)
def extract_image(payload: ImageIn, request: Request):
    data_url = _checked_image(payload.image_data_url)
    models = _models(payload.model, image=True)
    model = models.review.id
    if not models.local:
        model = settings.vision_model or model
        charge(request)
    try:
        text = llm.read_image_text(data_url, model=model)
    except _AI_ERRORS as exc:
        raise to_http_error(exc) from exc
    if text.strip() == "글자 없음":
        raise HTTPException(400, "이미지에서 글자를 찾지 못했습니다.")
    return ImageOut(text=text[:MAX_TEXT_CHARS], mock=not models.local and settings.mode == "mock", model=model)


# 일괄 점검에서 한 번에 겹쳐 점검하는 문구 수. 늘리면 빨라지지만 AI 서비스의 분당 한도에 걸리기 쉽다.
_BATCH_WORKERS = 4


def _batch_inputs(payload: BatchIn, request: Request) -> tuple[list[str], Models]:
    texts = [text for raw in payload.texts if (text := raw.strip())]
    if not texts:
        raise HTTPException(400, "점검할 홍보 문구를 한 개 이상 입력해 주세요.")
    models = _models(
        payload.model, review_effort=payload.review_effort, review_max_tokens=payload.review_max_tokens,
        instructions=PromptEdits(review=payload.instructions.review),
    )
    if models.cloud:
        count = sum(len(text) <= MAX_TEXT_CHARS for text in texts)
        if count:
            charge(request, cost=count)
    return texts, models


def _batch_error(number: int, text: str, detail: str) -> BatchItem:
    return BatchItem(
        index=number, text=text[:MAX_TEXT_CHARS], finding_count=0, type_labels=[], findings=[], error=detail,
    )


def _batch_item(
    number: int, text: str, models: Models, report: Callable[[str, dict], None] | None = None,
) -> BatchItem:
    if len(text) > MAX_TEXT_CHARS:
        return _batch_error(number, text, f"{MAX_TEXT_CHARS}자를 넘어 점검하지 않았습니다.")
    if report:
        report("search", {"index": number})
    # 단건과 같은 검색 및 검증을 거치되 추천 문구 요청은 생략한다.
    for event, data in check_events(text, rewrite=False, models=models, batch_index=number):
        if event == "search" and report:
            report("review", {"index": number, "rule_count": len(data["retrieved"])})
        elif event == "item":
            return data
    raise RuntimeError("문구 점검 결과가 없습니다.")


def _safe_batch_item(
    number: int, text: str, models: Models, report: Callable[[str, dict], None] | None = None,
) -> BatchItem:
    """일반 응답과 스트림 모두 실패한 문구만 미점검으로 돌려준다."""
    try:
        return _batch_item(number, text, models, report)
    except _AI_ERRORS as exc:
        return _batch_error(number, text, to_http_error(exc).detail)
    except Exception as exc:
        # 외부 응답 본문과 입력은 오류 메시지에 남기지 않는다.
        logger.error("일괄 점검 %s번 오류 (%s)", number, type(exc).__name__)
        return _batch_error(number, text, "이 문구를 점검하는 중 서버 오류가 발생했습니다.")


def _batch_result(items: list[BatchItem], models: Models) -> BatchOut:
    all_findings = [f for item in items for f in item.findings]
    return BatchOut(
        items=items,
        by_type=count_by_type(all_findings),
        total_findings=len(all_findings),
        clean_count=sum(1 for i in items if i.finding_count == 0 and not i.error),
        meta=make_meta(models),
    )


@app.post("/api/batch", response_model=BatchOut)
def batch(payload: BatchIn, request: Request):
    texts, models = _batch_inputs(payload, request)
    if models.local or models.builtin or len(texts) == 1:
        items = [_safe_batch_item(i, text, models) for i, text in enumerate(texts, 1)]
    else:
        with ThreadPoolExecutor(max_workers=_BATCH_WORKERS) as pool:
            jobs = [pool.submit(copy_context().run, _safe_batch_item, i, text, models)
                    for i, text in enumerate(texts, 1)]
            items = [job.result() for job in jobs]
    return _batch_result(items, models)


@app.post("/api/batch/stream")
def batch_stream(payload: BatchIn, request: Request):
    """문구마다 검색 시작, 검색 결과 수, 검증한 결과를 보낸 뒤 전체 집계를 보낸다."""
    texts, models = _batch_inputs(payload, request)
    parallel = min(len(texts), 1 if models.local else _BATCH_WORKERS)

    async def lines():
        loop = asyncio.get_running_loop()
        events = asyncio.Queue()
        pending = enumerate(texts, 1)

        def report(event: str, data: dict) -> None:
            loop.call_soon_threadsafe(events.put_nowait, (event, data))

        async def worker():
            # 다음 문구는 현재 문구 처리가 끝난 뒤 가져온다. 연결 중단 시 대기분은 시작하지 않는다.
            for number, text in pending:
                item = await asyncio.to_thread(_safe_batch_item, number, text, models, report)
                events.put_nowait(("item", item))

        yield _line("start", {"total": len(texts), "meta": make_meta(models).model_dump()})
        workers = [asyncio.create_task(worker()) for _ in range(parallel)]
        completed: dict[int, BatchItem] = {}
        try:
            while len(completed) < len(texts):
                event, data = await events.get()
                if event == "item":
                    completed[data.index] = data
                    data = data.model_dump()
                yield _line(event, data)
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        result = _batch_result([completed[i] for i in range(1, len(texts) + 1)], models)
        yield _line("done", result.model_dump(exclude={"items"}))

    return StreamingResponse(
        lines(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/chat", response_model=ChatOut)
def chat(payload: ChatIn, request: Request):
    """챗봇. 사용법, 점검 결과의 지적, 고쳐 쓰는 방법에 답한다. 대화는 저장하지 않는다."""
    images = [_checked_image(image) for image in payload.images]
    messages = payload.messages
    question = messages[-1]
    if question.role == "user" and images and not question.content.strip():
        question = ChatMessage(role="user", content="사진 속 문구를 읽고 오해할 만한 표현과 고치는 방법을 알려 주세요.")
        messages = [*messages[:-1], question]
    if question.role != "user" or not question.content.strip():
        raise HTTPException(400, "질문을 입력해 주세요.")
    if len(question.content.strip()) > MAX_QUESTION_CHARS:
        raise HTTPException(400, f"질문이 너무 깁니다. {MAX_QUESTION_CHARS}자 이하로 줄여 주세요.")
    if payload.check and payload.check.category and not lawbook.is_category(payload.check.category):
        raise HTTPException(400, "상품 종류를 다시 골라 주세요.")
    models = _models(payload.model, instructions=payload.instructions)
    if models.builtin:
        raise HTTPException(400, "No AI에서는 챗봇을 사용할 수 없습니다. 사용법 검색을 이용해 주세요.")
    if images and models.local and not models.review.vision:
        raise HTTPException(400, "사진을 보려면 설정에서 이미지를 지원하는 로컬 점검 모델을 선택해 주세요.")
    if models.cloud:
        charge(request)
    try:
        return answer_chat(messages, payload.check, models=models, images=images)
    except _AI_ERRORS as exc:
        raise to_http_error(exc) from exc


# ------------------------------------------------------------ 화면

# 화면 파일을 고치면 바로 보이도록, 브라우저가 올 때마다 바뀌었는지 묻게 한다.
# 바뀌지 않았으면 내용 없이 304만 돌려주므로 부담은 거의 없다.
_FRESH = {"Cache-Control": "no-cache"}
# 글꼴 파일(두 개 합쳐 1.8MB)은 바뀌지 않으므로 브라우저가 30일 동안 묻지 않고 쓰게 한다.
_KEEP = {"Cache-Control": "public, max-age=2592000"}
_FONTS = "/static/fonts/"
_STREAMS = {"/api/check/stream", "/api/batch/stream"}


class FreshStatic(StaticFiles):
    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        response.headers.update(_KEEP if str(full_path).endswith(".woff2") else _FRESH)
        return response


class Compress:
    """글로 된 응답(화면 파일, 법령·기준 자료, 점검 결과)을 gzip으로 줄여 보낸다.

    두 가지는 그대로 보낸다.
    - 단계별로 흘려보내는 점검 응답: 줄여 보내면 줄이 모였다가 한꺼번에 나가 진행 단계가 늦게 보인다.
    - 글꼴(woff2): 이미 줄여져 있어 다시 줄여도 크기는 그대로이고 시간만 든다.
    """

    def __init__(self, app, minimum_size: int = 1024) -> None:
        self.plain = app
        self.gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        as_is = scope["type"] != "http" or path in _STREAMS or path.startswith(_FONTS)
        await (self.plain if as_is else self.gzip)(scope, receive, send)


app.add_middleware(Compress)
app.add_middleware(privacy.LocalOnly)


app.mount("/static", FreshStatic(directory=settings.static_dir), name="static")


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(settings.static_dir / "index.html", headers=_FRESH)
