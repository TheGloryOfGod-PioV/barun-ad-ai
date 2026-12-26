"""출력 한도 설정과 실제 전송 값을 외부 API 연결 없이 대조한다."""

import json
import unittest
from unittest.mock import patch

import httpx

from eval import test_ai_calls as failures
from eval import test_local as local
from eval import test_model_profiles as cloud


class OutputLimitTests(unittest.TestCase):
    def fixture(self, case_type=cloud.ModelTests):
        # 기존 테스트의 SDK 모의 전송과 색인 대역을 재사용한다.
        case = case_type()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_model_menu_and_same_model_independent_limits(self):
        case = self.fixture()
        profiles = case.client.get("/api/health").json()["model_options"]
        for p in profiles:
            with self.subTest(model=p["id"]):
                case.calls.clear()
                claude = p["provider"] == "Anthropic"
                key = "max_tokens" if claude else "max_output_tokens"
                last = 16384 if p["id"] == "gpt-4o-mini" else 128000
                self.assertEqual(p["token_limits"][-1], last)
                self.assertEqual(p["default_output_tokens"], 8192 if claude else 0)
                data = case.post("check", model=p["id"], review_max_tokens=2048,
                                 rewrite_max_tokens=last, **cloud.INPUT).json()
                calls = dict(case.calls)
                self.assertEqual(calls["LLMCheckResult"][key], 2048)
                self.assertEqual(calls["LLMAdRewrites"][key], last)
                self.assertEqual(calls["LLMProduct"].get(key), 8192 if claude else None)
                self.assertEqual(data["meta"]["review_max_tokens"], 2048)
                self.assertEqual(data["meta"]["rewrite_max_tokens"], last)

    def test_explicit_zero_or_missing_keeps_original_defaults(self):
        case = self.fixture()
        for model in ("gpt-4o-mini", "gpt-6-luna", "claude-opus-5-6"):
            case.calls.clear()
            data = case.post("check", model=model, review_max_tokens=0, **cloud.INPUT).json()
            for _, req in case.calls:
                self.assertNotIn("max_output_tokens", req)
                self.assertEqual(req.get("max_tokens"), 8192 if model.startswith("claude") else None)
            self.assertEqual(data["meta"]["rewrite_max_tokens"], 8192 if model.startswith("claude") else 0)

    def test_stream_retry_different_models_and_batch(self):
        case = self.fixture()
        case.omit_first = True
        response = case.post("check/stream", model="gpt-6-luna", rewrite_model="claude-sonnet-5-6",
                             review_effort="low", rewrite_effort="high",
                             review_max_tokens=4096, rewrite_max_tokens=16384, **cloud.INPUT)
        events = [json.loads(line) for line in response.iter_lines()]
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["meta"]["rewrite_max_tokens"], 16384)
        review = dict(case.calls)["LLMCheckResult"]
        self.assertEqual(review["max_output_tokens"], 4096)
        self.assertEqual(review["reasoning"]["effort"], "low")
        writers = [req for name, req in case.calls if name == "LLMAdRewrites"]
        self.assertEqual([req["max_tokens"] for req in writers], [16384, 16384])
        self.assertTrue(all(req["output_config"]["effort"] == "high" for req in writers))
        case.calls.clear()
        result = case.post("batch", model="claude-opus-5-6", texts=[cloud.TEXT] * 2, review_max_tokens=32768).json()
        self.assertEqual(result["meta"]["review_max_tokens"], 32768)
        self.assertEqual(result["meta"]["rewrite_max_tokens"], 0)
        self.assertEqual([req["max_tokens"] for name, req in case.calls if name == "LLMCheckResult"], [32768] * 2)
        self.assertNotIn("LLMAdRewrites", dict(case.calls))

    def test_invalid_choice_before_billing_or_generation(self):
        case = self.fixture()
        with patch("app.main.charge") as charge:
            for extra in (
                dict(review_max_tokens=32768), dict(model="builtin", review_max_tokens=8192),
                dict(model="claude-sonnet-5-6", rewrite_model="gpt-4o-mini", rewrite_max_tokens=65536),
                dict(rewrite_max_tokens=1234), dict(review_max_tokens=-1), dict(rewrite_max_tokens=True),
                dict(review_max_tokens="2048"), dict(rewrite_max_tokens=128001),
            ):
                with self.subTest(extra=extra):
                    result = case.client.post("/api/check", json={**cloud.INPUT, **extra})
                    self.assertIn(result.status_code, (400, 422))
            batch = case.client.post("/api/batch", json=dict(texts=[cloud.TEXT], review_max_tokens=999))
            self.assertEqual(batch.status_code, 400)
            charge.assert_not_called()
            self.assertFalse(case.calls)

    def test_local_models_ignore_saved_limits(self):
        case = self.fixture(local.LocalTests)
        profiles = case.client.get("/api/local-models").json()
        self.assertTrue(profiles)
        self.assertTrue(all(not p["token_limits"] and not p["default_output_tokens"] for p in profiles))
        for extra in ({}, dict(review_max_tokens=2048, rewrite_max_tokens=8192),
                      dict(review_max_tokens=65536, rewrite_max_tokens=128000)):
            with self.subTest(extra=extra):
                case.calls.clear()
                data = case.post("check", model=local.TEXT, rewrite_model=local.VISION, **extra, **cloud.INPUT).json()
                self.assertEqual(data["meta"]["review_max_tokens"], 0)
                self.assertEqual(data["meta"]["rewrite_max_tokens"], 0)
                self.assertEqual([k for k, req in case.calls], ["LLMProduct", "LLMCheckResult", "LLMAdRewrites"])
                for _, req in case.calls:
                    self.assertEqual(req["options"]["num_predict"], -1)
                    self.assertEqual(req["options"]["num_ctx"], 16_384)

    def test_truncated_json_reports_selected_limit_and_preserves_pair(self):
        case = self.fixture(failures.RequestPolicyTests)
        for model, body in [
            ("claude-sonnet-5-6", {"stop_reason": "max_tokens"}),
            ("gpt-4o-mini", {
                "id": "resp_offline", "model": "gpt-4o-mini", "object": "response",
                "created_at": 1, "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"id": "msg_test", "type": "message", "role": "assistant", "status": "incomplete",
                            "content": [{"type": "output_text", "text": '{"fixes":[', "annotations": []}]}],
            }),
        ]:
            with self.subTest(model=model):
                case.calls.clear()
                case.errors = [httpx.Response(200, json={**body, "usage": {"output_tokens": 4095}})]
                response = case.client.post("/api/check", json=dict(model=model, rewrite_max_tokens=4096, **cloud.INPUT))
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("4,096", data["copy_error"])
                self.assertIn("4,095", data["copy_error"])
                self.assertEqual(case.calls.count("LLMAdRewrites"), 1)
                self.assertEqual([s["kind"] for s in data["groups"][0]["suggestions"]], ["창의성", "사실성"])
