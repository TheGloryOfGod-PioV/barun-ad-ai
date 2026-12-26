"""두 제공사 모두 외부로 요청을 보내지 않고 실제 SDK 처리와 오류 화면용 응답을 확인한다."""

import json
import unittest
from contextlib import ExitStack
from unittest.mock import call, patch

import httpx
from eval.offline import TestClient, png, offline_settings

from app import ai_calls, claude, llm
from app.config import settings
from app.main import app
from app.rag import index
from app.schemas import LLMAdRewrites, LLMCheckResult
from eval.test_model_profiles import CANDIDATE, FIX, INPUT, PRODUCT


class RequestPolicyTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(offline_settings(
            settings, llm_mode_setting="real", text_model="gpt-4o-mini",
            openai_api_key="offline-secret", anthropic_api_key="offline-secret",
        ))
        stack.enter_context(patch.object(settings.tab, "client", None))
        stack.enter_context(patch.object(index, "search", return_value=[(index.rules_by_id["A-1"], .9)]))
        stack.enter_context(patch("app.main.charge"))
        self.sleep = stack.enter_context(patch("app.ai_calls.time.sleep"))
        # SDK의 기본 전송 라이브러리가 달라도 두 제공사의 요청을 모두 메모리에서 검사한다.
        sdk = llm.OpenAI
        transport = httpx.MockTransport(self.respond)
        http = stack.enter_context(httpx.Client(transport=transport, timeout=ai_calls.TIMEOUT_SECONDS))
        stack.enter_context(patch.object(llm, "OpenAI", side_effect=lambda **kw: sdk(**{**kw, "http_client": http})))
        stack.enter_context(patch.object(claude, "client", return_value=http))
        self.client = TestClient(app)
        stack.callback(self.client.close)
        self.calls = []
        self.target = "LLMAdRewrites"
        self.errors = []

    def respond(self, request):
        self.assertEqual(set(request.extensions["timeout"].values()), {240.0})
        body = json.loads(request.content)
        anthropic = request.url.host == "api.anthropic.com"
        kind = (body["output_config"]["format"]["schema"]["title"] if anthropic
                else body["text"]["format"]["name"])
        self.calls.append(kind)
        if kind == self.target and self.errors:
            error = self.errors.pop(0)
            if isinstance(error, Exception):
                raise error
            return error
        text = json.dumps({
            "LLMAdRewrites": {"fixes": [FIX]},
            "LLMCheckResult": {"candidates": [CANDIDATE], "not_ad_copy": []},
            "LLMProduct": PRODUCT,
        }[kind])
        if anthropic:
            return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]})
        return httpx.Response(200, json={
            "id": "resp_test", "object": "response", "model": body["model"], "status": "completed",
            "created_at": 1, "output": [{
                "id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }],
        })

    def request(self, model, errors):
        self.calls.clear()
        self.sleep.reset_mock()
        self.errors = list(errors)
        response = self.client.post("/api/check/stream", json={**INPUT, "model": model})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("offline-secret", response.text)
        return [json.loads(item) for item in response.iter_lines()]

    def test_third_retry_recovers_only_failed_stage(self):
        for model in ("gpt-4o-mini", "gpt-6-luna", "gpt-6.2-sol", "claude-sonnet-5-6", "claude-opus-5-6"):
            with self.subTest(model=model):
                events = self.request(model, [
                    httpx.ReadTimeout("offline-secret"), httpx.ConnectError("offline-secret"),
                    httpx.Response(503, headers={"retry-after": "6"}),
                ])
                self.assertEqual(events[-1]["event"], "done")
                self.assertEqual(self.calls, ["LLMProduct", "LLMCheckResult"] + [self.target] * 4)
                self.assertEqual(self.sleep.call_args_list, [call(1), call(2), call(6)])
                self.assertFalse(events[-1]["data"]["groups"][0]["suggestions"][0]["basic"])

    def test_timeout_retains_findings_without_nested_retries(self):
        for model in ("gpt-6.2-sol", "claude-opus-5-6"):
            events = self.request(model, [httpx.ReadTimeout("offline-secret") for _ in range(4)])
            self.assertEqual([e["event"] for e in events], ["search", "findings", "suggestions_failed"])
            self.assertTrue(events[1]["data"]["groups"][0]["suggestions"][0]["basic"])
            self.assertEqual(self.calls.count(self.target), 4)
            for value in ("카피 작성 실패", "응답 대기 시간 초과", "4분", "총 4회", "재시도 3회"):
                self.assertIn(value, events[-1]["data"]["detail"])

    def test_permanent_errors_stop_immediately_and_hide_provider_text(self):
        for model in ("gpt-4o-mini", "claude-sonnet-5-6"):
            for status, code, reason in [
                (401, "invalid_api_key", "인증"), (403, "", "접근"), (404, "", "모델"),
                (429, "insufficient_quota", "잔액"), (400, "context_length_exceeded", "문맥"),
                (400, "unsupported_parameter", "설정값"), (422, "", "입력값"),
            ]:
                with self.subTest(model=model, status=status):
                    bad = httpx.Response(status, json={"error": {"code": code, "message": "offline-secret"}})
                    events = self.request(model, [bad])
                    self.assertEqual(events[-1]["event"], "suggestions_failed")
                    message = events[-1]["data"]["detail"]
                    self.assertIn(reason, message)
                    self.assertIn(f"HTTP {status}", message)
                    self.assertEqual(self.calls.count(self.target), 1)
                    self.sleep.assert_not_called()

    def test_rate_limit_and_service_failures(self):
        for status in (408, 409, 429, 500, 502, 503, 504, 529):
            events = self.request("claude-opus-5-6", [httpx.Response(status) for _ in range(4)])
            self.assertEqual(self.calls.count(self.target), 4)
            self.assertIn(f"HTTP {status}", events[-1]["data"]["detail"])

    def test_connection_is_distinct_from_timeout(self):
        self.target = "LLMCheckResult"
        events = self.request("gpt-6-luna", [httpx.ConnectError("offline-secret") for _ in range(4)])
        self.assertEqual(events[-1]["event"], "error")
        message = events[-1]["data"]["detail"]
        self.assertIn("문구 점검 실패", message)
        self.assertIn("연결", message)
        self.assertNotIn("시간 초과", message)
        self.assertNotIn("LLMAdRewrites", self.calls)

    def test_nonfatal_classification_failure_is_reported(self):
        self.target = "LLMProduct"
        events = self.request("claude-sonnet-5-6", [httpx.Response(401)])
        self.assertEqual(events[-1]["event"], "done")
        self.assertIn("상품 종류 판별 실패", events[-1]["data"]["category_error"])
        self.assertEqual(self.calls.count(self.target), 1)

    def test_validation_is_distinct_from_network_failure(self):
        cut = httpx.Response(200, json={"stop_reason": "max_tokens"})
        event = self.request("claude-sonnet-5-6", [cut])[-1]
        self.assertIn("출력 토큰 한도", event["data"]["detail"])
        self.assertIn("8,192", event["data"]["detail"])
        self.assertEqual(self.calls.count(self.target), 1)
        result = event["data"]["result"]
        self.assertEqual([s["kind"] for s in result["groups"][0]["suggestions"]], ["창의성", "사실성"])
        self.assertTrue(result["suggestions_ready"])
        broken = httpx.Response(200, content=b"offline-secret")
        event = self.request("gpt-4o-mini", [broken])[-1]
        self.assertIn("JSON", event["data"]["detail"])
        self.sleep.assert_not_called()

    def test_cutoff_returns_both_examples_on_nonstream_request(self):
        self.errors = [httpx.Response(200, json={
            "stop_reason": "max_tokens", "usage": {"output_tokens": 8188},
            "content": [{"type": "text", "text": "offline-secret"}],
        })]
        response = self.client.post("/api/check", json={**INPUT, "model": "claude-opus-5-6"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("offline-secret", response.text)
        result = response.json()
        self.assertIn("8,192", result["copy_error"])
        self.assertIn("8,188", result["copy_error"])
        self.assertEqual([s["kind"] for s in result["groups"][0]["suggestions"]], ["창의성", "사실성"])
        self.assertTrue(all(s["basic"] for s in result["groups"][0]["suggestions"]))

    def test_partial_retry_failure_preserves_initial_answers(self):
        text = "업계 최고 이어폰. 세계 최초 이어폰."
        rows = [CANDIDATE, {**CANDIDATE, "quote": "세계 최초"}]
        with (
            patch.object(llm, "check_copy", return_value=LLMCheckResult(candidates=rows, not_ad_copy=[])),
            patch.object(llm, "write_ads", side_effect=[
                LLMAdRewrites(fixes=[FIX]), ai_calls.AIError("출력 토큰 한도"),
            ]) as writer,
        ):
            response = self.client.post("/api/check/stream", json={**INPUT, "text": text, "model": "gpt-4o-mini"})
        self.assertEqual(writer.call_count, 2)
        events = [json.loads(line) for line in response.iter_lines()]
        self.assertEqual([entry["event"] for entry in events], ["search", "findings", "suggestions_failed"])
        first, second = events[-1]["data"]["result"]["groups"]
        self.assertFalse(first["suggestions"][0]["basic"])
        self.assertEqual(first["suggestions"][0]["text"], FIX["creative"])
        self.assertEqual([s["kind"] for s in second["suggestions"]], ["창의성", "사실성"])
        self.assertTrue(all(s["basic"] for s in second["suggestions"]))

    def test_request_policy_is_shared(self):
        self.assertEqual((ai_calls.TIMEOUT_SECONDS, ai_calls.MAX_RETRIES), (240, 3))
        self.assertEqual(llm.get_client().max_retries, 0)
        self.assertEqual(claude.client().timeout.read, 240)
