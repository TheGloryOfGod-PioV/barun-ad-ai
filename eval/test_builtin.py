"""서버의 API 키 유무와 관계없이 내장 점검과 예문 선택은 AI를 호출하지 않는다."""

import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from eval.offline import TestClient, png, offline_settings

from app import ad_defaults, builtin
from app.config import settings
from app.main import app
from app.rag import index


class BuiltinTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(offline_settings(
            settings, llm_mode_setting="real", openai_api_key="offline", anthropic_api_key="offline",
            text_model="gpt-4o-mini", vision_model="gpt-4o-mini",
        ))
        for path in (
            "app.main.charge", "app.checker._CLASSIFY_POOL.submit", "app.rag.index.search",
            "app.local_search.rules", "app.llm.embed_texts", "app.llm.classify_product",
            "app.llm.write_ads", "app.llm.check_copy", "app.llm.read_image_text", "app.main.answer_chat",
            "app.llm.get_client", "app.claude.client", "app.local_ai.profiles", "app.local_ai._generate",
        ):
            blocked = stack.enter_context(patch(path, side_effect=AssertionError(path)))
            self.addCleanup(blocked.assert_not_called)
        self.client = TestClient(app)
        stack.callback(self.client.close)

    def post(self, path, **fields):
        response = self.client.post("/api/" + path, json={"model": "builtin", **fields})
        self.assertEqual(response.status_code, 200, response.text[:250])
        return response

    def check(self, text, **kw):
        data = self.post("check", text=text, **kw).json()
        self.assertEqual(data["meta"]["mode"], "builtin")
        self.assertFalse(data["meta"]["rewrite_model"])
        self.assertTrue(data["suggestions_ready"])
        self.assertFalse(data["rejected_fixes"])
        return data

    def test_topic_examples_match_the_stored_text(self):
        items = ("첫 주문 할인", "배송비", "당일배송", "환불", "쿠폰", "커피", "이어폰",
                 "포토북", "반려견 사료", "캐리어", "피아노 연습실", "보습 크림")
        self.assertEqual(len(items), len(ad_defaults._TOPICS))
        for subject, (_, creative, factual) in zip(items, ad_defaults._TOPICS):
            with self.subTest(subject=subject):
                data = self.check("업계 최고의 " + subject + ".", product_facts="정가 6500원")
                actual = data["groups"][0]["suggestions"]
                self.assertEqual([s["text"] for s in actual], [creative, factual])
                self.assertEqual([s["kind"] for s in actual], ["창의성", "사실성"])
                self.assertTrue(all(s["basic"] for s in actual))

    def test_seven_rule_groups_and_generic_fallback(self):
        for rule, text in {
            "E-1": "곧 품절", "E-2": "어디에도 없는 가격", "E-3": "추가 비용 전혀 없음",
            "F-3": "평생 무상 A/S", "G": "내돈내산", "B": "항암 효과", "C": "정부 공인",
            "generic": "국내 판매 1위 보온병",
        }.items():
            with self.subTest(text=text):
                data = self.check(text)
                suggestions = data["groups"][0]["suggestions"]
                self.assertEqual(tuple(s["text"] for s in suggestions),
                                 ad_defaults._BY_RULE.get(rule, ad_defaults._NEUTRAL))

    def test_stream_is_ready_without_keys_or_retry(self):
        with offline_settings(settings, llm_mode_setting="auto", openai_api_key="", anthropic_api_key=""):
            response = self.post("check/stream", text="대한민국에서 가장 향긋한 커피.")
        events = [json.loads(line) for line in response.iter_lines()]
        self.assertEqual([item["event"] for item in events], ["search", "findings"])
        result = events[-1]["data"]
        self.assertTrue(result["suggestions_ready"])
        self.assertEqual(result["findings"][0]["quote"], "대한민국에서 가장 향긋한")
        self.assertEqual(result["groups"][0]["suggestions"][0]["text"], "마시기 전, 커피 향부터 천천히")
        self.assertNotIn("가짜 응답", response.text)

    def test_batch_and_clean_text(self):
        clean = "국내산 햅쌀 100%로 지은 즉석밥입니다. 전자레인지에 2분만 데우면 됩니다."
        self.assertEqual(self.check(clean)["findings"], [])
        result = self.post("batch", texts=["첫 주문은 무조건 반값!", clean, "전국 어디든 배송비는 무료입니다."]).json()
        self.assertEqual(result["meta"]["mode"], "builtin")
        self.assertEqual([x["finding_count"] for x in result["items"]], [1, 0, 1])

    def test_repeated_expressions_and_manual_category(self):
        data = self.check("☕ 업계 최고 커피. 업계 최고 커피.", category="food")
        self.assertEqual([x["start"] for x in data["findings"]], [2, 12])
        self.assertEqual(data["category_source"], "직접 선택")
        self.assertEqual(data["category"], "food")
        self.assertEqual(len(data["groups"]), 2)
        self.assertEqual(len(self.check("바르는 즉시 주름이 사라집니다.")["findings"]), 1)

    def test_unavailable_operations_fail_before_any_model(self):
        for path, fields in (
            ("check", {"text": "예시", "rewrite_model": "gpt-4o-mini"}),
            ("check", {"text": "예시", "model": "gpt-4o-mini", "rewrite_model": "builtin"}),
            ("check", {"text": "예시", "rewrite_model": "ollama:qwen3:8b"}),
            ("check", {"text": "예시", "review_effort": "high"}),
            ("chat", {"messages": [{"role": "user", "content": "사용법"}]}),
            ("extract-image", {"image_data_url": "data:image/png;base64," + png()}),
        ):
            result = self.client.post("/api/" + path, json={"model": "builtin", **fields})
            self.assertEqual(result.status_code, 400)

    def test_guide_examples_are_loaded(self):
        for rule in index.rules:
            for phrase in rule.examples:
                self.assertTrue(builtin.inspect_text(phrase).candidates, phrase)
