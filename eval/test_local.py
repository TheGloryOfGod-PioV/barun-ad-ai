"""Ollama와 외부 API 없이 실행하는 로컬 모드 경계 및 전체 요청 테스트."""

import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import httpx
from eval.offline import TestClient, png, offline_settings

from app import ai_calls, local_ai, local_search
from app.config import settings
from app.main import app
from eval.test_model_profiles import CANDIDATE, FIX, INPUT, PRODUCT

TEXT = "ollama:qwen3:8b"
VISION = "ollama:gemma3:12b"


class LocalTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.calls = []
        self.offline = False
        self.redirect = False
        self.failures = 0
        self.remote = False
        self.client = TestClient(app)
        stack.callback(self.client.close)
        stack.enter_context(offline_settings(
            settings, llm_mode_setting="real", openai_api_key="offline", anthropic_api_key="offline",
            vision_model="gpt-4o-mini", text_model="gpt-4o-mini",
        ))
        for target in ("app.llm.get_client", "app.claude.client", "app.llm.embed_texts",
                       "app.rag.index.search", "app.helpdocs.help_index.nearest", "app.main.charge"):
            stack.enter_context(patch(target, side_effect=AssertionError("외부 경로 사용 " + target)))
        client = httpx.Client

        def transport(**kw):
            self.assertEqual(kw["base_url"], "http://127.0.0.1:11434")
            self.assertFalse(kw["trust_env"])
            self.assertFalse(kw["follow_redirects"])
            return client(transport=httpx.MockTransport(self.respond), **kw)
        stack.enter_context(patch.object(local_ai.httpx, "Client", side_effect=transport))

    def respond(self, request):
        self.assertEqual(request.url.host, "127.0.0.1")
        self.assertNotIn("authorization", request.headers)
        self.assertNotIn("x-api-key", request.headers)
        if self.offline:
            raise httpx.ConnectError("raw private text")
        if self.redirect:
            return httpx.Response(302, headers={"location": "https://example.invalid/"})
        if request.url.path in ("/api/tags", "/api/show"):
            self.assertEqual(request.extensions["timeout"]["read"], 8.0)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": name} for name in (
                    "qwen3:8b", "gemma3:12b", "alias", "test:cloud", "test:22b-cloud",
                    "glm-ocr:latest", "embed:8b", "https://example.invalid/",
                )
            ] + [{"name": "external", "remote_host": "https://example.invalid/"}]})
        body = json.loads(request.content)
        name = body["model"]
        if request.url.path == "/api/show":
            self.assertEqual(list(body), ["model"])
            if name == "alias" or self.remote:
                return httpx.Response(200, json={"capabilities": ["completion"], "remote_model": "external"})
            caps = {"qwen3:8b": ["completion", "thinking"], "gemma3:12b": ["completion", "vision"],
                    "embed:8b": ["embedding"]}[name]
            return httpx.Response(200, json={"capabilities": caps})
        self.assertEqual(request.url.path, "/api/chat")
        self.assertEqual(set(request.extensions["timeout"].values()), {480.0})
        self.assertEqual(body["options"]["num_predict"], -1)
        self.assertFalse(body["truncate"])
        self.assertFalse(body["stream"])
        form = body.get("format", {}).get("title", "image")
        self.calls.append((form, body))
        if self.failures > 0:
            self.failures -= 1
            raise httpx.ReadTimeout("raw private text")
        fix = dict(FIX, basis={kind: INPUT["product_facts"] for kind in FIX["basis"]})
        replies = {
            "LLMProduct": PRODUCT,
            "LLMCheckResult": dict(candidates=[CANDIDATE], not_ad_copy=[]),
            "LLMAdRewrites": dict(fixes=[fix]),
            "LLMChatAnswer": dict(help_ids=["help-quick"], rule_ids=[], topic="사용법", answer="로컬 AI 선택", rewrites=[]),
        }
        content = "보온병" if form == "image" else json.dumps(replies[form], ensure_ascii=False)
        return httpx.Response(200, json={"message": {"content": content}, "done_reason": "stop"})

    def post(self, path, **payload):
        response = self.client.post("/api/" + path, json=payload)
        self.assertEqual(response.status_code, 200, response.text[:180])
        return response

    def test_long_prompt_expands_only_this_request_and_keeps_output_uncapped(self):
        error = {"error": {"type": "exceed_context_size_error", "n_prompt_tokens": 4584}}
        client = unittest.mock.Mock()
        client.post.side_effect = [
            httpx.Response(400, json={"error": json.dumps(error)}),
            httpx.Response(200, json={"done_reason": "stop"}),
        ]
        body = {"options": {"num_predict": -1, "temperature": 0}, "truncate": False, "messages": [{"content": "예시"}]}
        result = local_ai._request(client, "/api/chat", body)
        self.assertEqual(result["done_reason"], "stop")
        self.assertNotIn("num_ctx", body["options"])
        expanded = client.post.call_args.kwargs["json"]
        self.assertGreater(expanded["options"]["num_ctx"], 4584)
        self.assertEqual(expanded["options"]["num_predict"], -1)
        self.assertEqual(expanded["messages"], body["messages"])
        self.assertFalse(expanded["truncate"])

    def test_context_failure_stops_after_one_resize(self):
        for error, calls in [
            ({"error": {"type": "exceed_context_size_error", "n_prompt_tokens": 24780}}, 2),
            ({"error": "unrelated private message"}, 1),
        ]:
            client = unittest.mock.Mock()
            client.post.return_value = httpx.Response(400, json=error)
            with self.assertRaises(ai_calls.AIError) as caught:
                local_ai._request(client, "/api/chat", {"options": {"num_predict": -1}})
            self.assertNotIn("private", str(caught.exception))
            self.assertEqual(client.post.call_count, calls)
            if calls == 2:
                self.assertGreater(client.post.call_args.kwargs["json"]["options"]["num_ctx"], 24780)

    def test_default_context_and_shorter_models(self):
        self.assertEqual(local_ai._context_sizes({}), (16_384, 65_536))
        for native, configured, expected in [
            (8192, 0, (8192, 8192)),
            (40960, 32768, (32768, 40960)),
            (262144, 0, (16384, 65536)),
            (131072, 98304, (98304, 98304)),
        ]:
            details = {"model_info": {"general.architecture": "q", "q.context_length": native},
                       "parameters": f"temperature 0.4\nnum_ctx    {configured}"}
            self.assertEqual(local_ai._context_sizes(details), expected)

    def test_partial_reply_retries_once_without_cutting_input(self):
        body = {"options": {"num_ctx": 16384, "num_predict": -1}, "truncate": False,
                "messages": [{"content": "광고"}], "format": {"title": "점검"}, "think": False}
        client = unittest.mock.Mock()
        client.post.side_effect = [
            httpx.Response(200, json={"done_reason": "length", "message": {"content": "{"}}),
            httpx.Response(200, json={"done_reason": "stop", "message": {"content": "정상"}}),
        ]
        data = local_ai._request(client, "/api/chat", body, context_limit=24576)
        self.assertEqual(data["message"]["content"], "정상")
        self.assertEqual(client.post.call_count, 2)
        self.assertEqual(body["options"]["num_ctx"], 16384)
        self.assertEqual(client.post.call_args.kwargs["json"],
                         {**body, "options": {"num_ctx": 24576, "num_predict": -1}})

    def test_still_truncated_or_native_limit_never_loops(self):
        for max_ctx, calls in [(16384, 1), (40000, 2)]:
            client = unittest.mock.Mock()
            client.post.return_value = httpx.Response(200, json={"done_reason": "length"})
            with patch.object(local_ai.httpx, "Client") as make, \
                 patch.object(local_ai, "_profile", return_value=(unittest.mock.Mock(), {})), \
                 patch.object(local_ai, "_context_sizes", return_value=(16384, max_ctx)):
                make.return_value.__enter__.return_value = client
                with self.assertRaisesRegex(ai_calls.AIError, "문맥"):
                    local_ai._generate(TEXT, [{"content": "광고"}])
            self.assertEqual(client.post.call_count, calls)

    def test_installed_completion_only(self):
        options = self.client.get("/api/local-models").json()
        self.assertEqual([p["id"] for p in options], [TEXT, VISION])
        self.assertEqual(options[0]["effort_levels"], ["none", "on"])
        self.assertTrue(options[1]["vision"])
        self.assertFalse(self.calls)

    def test_check_without_keys_and_separate_models(self):
        with offline_settings(settings, llm_mode_setting="auto", openai_api_key="", anthropic_api_key=""):
            result = self.post("check", **INPUT, model=TEXT, rewrite_model=VISION, review_effort="none").json()
        self.assertEqual(result["meta"]["mode"], "local")
        self.assertEqual([c[0] for c in self.calls], ["LLMProduct", "LLMCheckResult", "LLMAdRewrites"])
        product, review, copy = [c[1] for c in self.calls]
        self.assertNotIn("think", product)
        self.assertIs(review["think"], False)
        self.assertEqual(copy["model"], "gemma3:12b")
        self.assertNotIn("think", copy)
        basis = copy["format"]["$defs"]["LLMAdBasis"]["properties"]
        self.assertEqual(basis["numeric"]["enum"], [INPUT["product_facts"], ""])
        self.assertTrue(any(not item["basic"] for item in result["groups"][0]["suggestions"]))

    def test_local_instructions_do_not_change_defaults(self):
        edits = {"review": "지역 설정 하나", "creative": "지역 설정 둘", "common": "지역 설정 셋"}
        result = self.post("check", model=TEXT, rewrite_model=VISION, instructions=edits, **INPUT).json()
        self.assertTrue(result["meta"]["custom_instructions"])
        product, review, copy = [req["messages"][0]["content"] for _, req in self.calls]
        self.assertIn(edits["review"], review)
        self.assertNotIn(edits["review"], copy)
        for field in ("creative", "common"):
            self.assertIn(edits[field], copy)
            self.assertNotIn(edits[field], review)
        for value in edits.values():
            self.assertNotIn(value, product)
        self.calls.clear()
        self.post("check", model=TEXT, **INPUT)
        for value in edits.values():
            self.assertNotIn(value, str(self.calls))

    def test_stream_and_same_model_efforts(self):
        response = self.post("check/stream", **INPUT, model=TEXT, rewrite_effort="on")
        events = [json.loads(line)["event"] for line in response.iter_lines()]
        self.assertEqual(events, ["search", "findings", "done"])
        self.assertNotIn("think", self.calls[1][1])
        self.assertIs(self.calls[2][1]["think"], True)

    def test_batch_chat_and_image_keep_local(self):
        batch = self.post("batch", model=TEXT, texts=[INPUT["text"]]).json()
        self.assertEqual(batch["meta"]["mode"], "local")
        self.assertEqual(len(self.calls), 2)
        chat = self.post("chat", model=TEXT, messages=[{"role": "user", "content": "로컬 AI를 설정하는 방법"}]).json()
        self.assertEqual(chat["meta"]["mode"], "local")
        self.assertTrue(any(s["id"] == "help-quick" for s in chat["retrieved_help"]))
        url = "data:image/png;base64," + png()
        result = self.post("extract-image", model=VISION, image_data_url=url).json()
        self.assertEqual(result, {"model": VISION, "text": "보온병", "mock": False})
        self.assertEqual(self.calls[-1][1]["messages"][0]["images"], [png()])
        blocked = self.client.post("/api/extract-image", json={"model": TEXT, "image_data_url": url})
        self.assertEqual(blocked.status_code, 400)
        self.assertEqual(len(self.calls), 4)

    def test_mixed_missing_remote_and_incompatible_models_fail_closed(self):
        for choice in [
            dict(model=TEXT, rewrite_model="gpt-4o-mini"), dict(rewrite_model=TEXT),
            dict(model="ollama:test:cloud"), dict(model="ollama:alias"), dict(model="ollama:missing"),
            dict(model=VISION, review_effort="on"), dict(model=TEXT, rewrite_effort="high"),
        ]:
            self.assertEqual(self.client.post("/api/check", json={**INPUT, **choice}).status_code, 400)
        self.remote = True
        with self.assertRaises(ai_calls.AIError):
            local_ai.read_image(VISION, "내용", "data:image/png;base64," + png())
        self.assertFalse(self.calls)

    def test_no_proxy_redirect_or_cloud_fallback(self):
        self.redirect = True
        self.assertEqual(self.client.get("/api/local-models").status_code, 503)
        self.redirect = False
        self.offline = True
        result = self.client.post("/api/check", json={**INPUT, "model": TEXT})
        self.assertEqual(result.status_code, 503)
        self.assertIn("Ollama", result.text)
        self.assertNotIn("raw private text", result.text)
        self.assertFalse(self.calls)

    @patch("app.ai_calls.time.sleep")
    def test_retry_and_timeout(self, sleep):
        self.failures = 4
        result = self.client.post("/api/chat", json={"model": TEXT, "messages": [{"role": "user", "content": "사용법"}]})
        self.assertEqual(result.status_code, 504)
        self.assertIn("재시도 3회", result.text)
        self.assertIn("시도당 제한 8분", result.text)
        self.assertNotIn("제한 4분", result.text)
        self.assertNotIn("raw private text", result.text)
        self.assertEqual((len(self.calls), sleep.call_count), (4, 3))

    def test_timeout_message_tracks_provider_per_request(self):
        for provider, minutes in (("Ollama", 8), ("OpenAI", 4), ("Anthropic", 4), ("Ollama", 8)):
            with self.subTest(provider=provider):
                error = ai_calls.explain(httpx.ReadTimeout("private"), provider=provider)
                self.assertIn(f"응답 대기 시간 초과 · 시도당 제한 {minutes}분", str(error))
                self.assertEqual(error.status, 504)
                self.assertTrue(error.retry)

    def test_local_rule_retrieval(self):
        self.assertIn("A-1", {r.rule_id for r, _ in local_search.rules("국내 판매 1위")})
