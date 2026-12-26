"""연결 확인 전용 테스트. 서버 키와 서비스 응답은 모두 이 파일에서 만든다."""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest.mock import patch

import httpx
from eval.offline import TestClient, png

from app import api_keys, claude, llm, main
from app.config import settings
from app.helpdocs import help_index
from app.rag import index

_ORIGIN = "http://127.0.0.1:8000"
from app import privacy
from app.config import active_tab

_TAB = "1" * 64
_HEADERS = {"Origin": _ORIGIN, "X-Key-Check": "1", "X-Barun-Tab": _TAB}


class ApiKeyTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tab = privacy.Tab()
        ctx = active_tab.set(tab)
        stack.callback(active_tab.reset, ctx)
        stack.enter_context(patch.dict(privacy._tabs, {_TAB: tab}, clear=True))
        stack.enter_context(patch.object(privacy, "_key_times", privacy.deque()))
        for name, value in [("openai_api_key", ""), ("anthropic_api_key", ""), ("llm_mode_setting", "auto")]:
            stack.enter_context(patch.object(tab if name.endswith("_api_key") else settings, name, value))
        self.app = stack.enter_context(TestClient(
            main.app, base_url=_ORIGIN, client=("127.0.0.1", 50000), headers=_HEADERS,
        ))
        self.sent = []
        self.reply = httpx.Response(200, json={"data": [{"id": "test-model"}]})

        def respond(request):
            self.sent.append(request)
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

        def client():
            return httpx.Client(transport=httpx.MockTransport(respond))

        stack.enter_context(patch.object(api_keys, "_client", client))

    def submit(self, provider="OpenAI", key="test-input", **kwargs):
        result = self.app.post(api_keys.CHECK_PATH, json={"provider": provider, "api_key": key}, **kwargs)
        self.assertEqual(result.headers.get("cache-control"), "no-store")
        for secret in ("test-input", "test-old", "test-claude", "test-private"):
            self.assertNotIn(secret, result.text)
        return result

    def test_openai_verified_key_replaces_cached_client(self):
        settings.openai_api_key = "test-old"
        with patch.object(settings.tab, "client", None):
            old = llm.get_client()
            self.addCleanup(old.close)
            response = self.submit(key=" test-input ")
            self.assertTrue(response.json()["connected"])
            new = llm.get_client()
            self.addCleanup(new.close)
            self.assertIsNot(new, old)
            self.assertEqual(new.api_key, "test-input")
            self.assertIs(new, llm.get_client())
        self.assertEqual(len(self.sent), 1)
        req = self.sent[0]
        self.assertEqual((req.method, str(req.url), req.content), ("GET", "https://api.openai.com/v1/models", b""))
        self.assertEqual(req.headers["authorization"], "Bearer test-input")
        self.assertNotIn("x-api-key", req.headers)
        self.assertNotIn("test-input", self.app.get("/api/health").text)

    def test_claude_then_openai_search_mode_and_recheck(self):
        with ExitStack() as stack:
            builds = []
            for source in (index, help_index):
                stack.enter_context(patch.object(source, "_collection", None))
                stack.enter_context(patch.object(source, "_collection_mode", None))
                builds.append(stack.enter_context(patch.object(source, "_build", side_effect=object)))
                source.ensure_ready()
            response = self.submit("Anthropic", "test-claude").json()
            self.assertEqual((response["mode"], response["search_mode"]), ("real", "local"))
            req = self.sent[0]
            self.assertEqual((req.method, str(req.url)), ("GET", "https://api.anthropic.com/v1/models?limit=1"))
            self.assertEqual(req.headers["x-api-key"], "test-claude")
            self.assertEqual(req.headers["anthropic-version"], claude.API_VERSION)
            self.assertNotIn("authorization", req.headers)
            self.assertEqual(self.submit("Anthropic", None).status_code, 200)
            self.assertEqual(self.sent[-1].headers["x-api-key"], "test-claude")
            with patch.object(claude, "client") as messages:
                messages.return_value.post.return_value = httpx.Response(200, json={
                    "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}],
                })
                self.assertEqual(claude._message(model="test"), "ok")
                self.assertEqual(messages.return_value.post.call_args.kwargs["headers"]["x-api-key"], "test-claude")
            for source in (index, help_index):
                source.ensure_ready()
            response = self.submit().json()
            self.assertEqual(response["configured_providers"], ["OpenAI", "Anthropic"])
            self.assertEqual(response["search_mode"], "real")
            for source in (index, help_index):
                source.ensure_ready()
                source.ensure_ready()
            self.assertEqual([m.call_count for m in builds], [3, 3])

    def test_safe_errors_leave_previous_key_intact(self):
        settings.openai_api_key = "test-old"
        for code, tag, part in [
            (401, "", "인증"), (403, "", "조회 권한"), (402, "", "잔액"),
            (429, "insufficient_quota", "잔액"), (429, "", "요청 빈도"),
            (503, "", "일시적"), (529, "", "몰려"), (307, "", "다른 주소"),
        ]:
            with self.subTest(code=code, tag=tag):
                self.reply = httpx.Response(code, json={"error": {"message": "test-private test-input", "code": tag}})
                detail = self.submit().json()["detail"]
                self.assertIn(part, detail)
                self.assertIn(f"HTTP {code}", detail)
                self.assertEqual(settings.openai_api_key, "test-old")
        self.assertEqual(len(self.sent), 8)

    def test_network_and_malformed_responses(self):
        for self.reply, part in [
            (httpx.ReadTimeout("test-private"), "시간"), (httpx.ConnectTimeout("test-private"), "5초"),
            (httpx.ConnectError("test-private"), "방화벽"), (httpx.ConnectError("certificate"), "인증서"),
            (httpx.Response(200, text="test-private"), "읽지"), (httpx.Response(200, json={"data": [{}]}), "읽지"),
            (httpx.Response(200, json={"data": []}), "모델이 없습니다"),
        ]:
            with self.subTest(part=part):
                self.assertIn(part, self.submit("Anthropic").json()["detail"])
                self.assertFalse(settings.configured_providers)

    def test_invalid_inputs_and_foreign_origins_do_not_call_service(self):
        for provider, key in [("OpenAI", None), ("OpenAI", "  "), ("OpenAI", "test-input\nextra"),
                              ("OpenAI", "sk-ant-test"), ("Anthropic", "sk-proj-test"),
                              ("Other", "test-input"), ("Anthropic", {"test-input": 1})]:
            self.assertIn(self.submit(provider, key).status_code, (400, 422))
        for headers in [{"Origin": "http://example.invalid"}, {"X-Key-Check": ""},
                        {"Sec-Fetch-Site": "cross-site"}, {"Host": "example.invalid", "Origin": "http://example.invalid"}]:
            self.assertEqual(self.submit(headers=headers).status_code, 403)
        remote = TestClient(main.app, base_url=_ORIGIN, client=("192.0.2.1", 50000), headers=_HEADERS)
        with remote:
            result = remote.post(api_keys.CHECK_PATH, json={"provider": "OpenAI", "api_key": "test-input"})
            self.assertEqual(result.status_code, 403)
        self.assertFalse(self.sent)
        self.assertFalse(settings.configured_providers)

    def test_active_jobs_and_simultaneous_checks(self):
        settings.openai_api_key = "test-old"
        with api_keys._CHECKING:
            self.assertEqual(self.submit().status_code, 409)
            self.assertFalse(self.sent)
        with patch.object(api_keys, "_active_jobs", 1):
            self.assertEqual(self.submit().status_code, 409)
            self.assertEqual(settings.openai_api_key, "test-old")
            self.assertEqual(self.submit(key=None).status_code, 200)

    def test_late_success_does_not_activate(self):
        settings.openai_api_key = "test-old"
        with patch.object(api_keys, "time") as clock:
            clock.monotonic.side_effect = [0, 21]
            self.assertEqual(self.submit().status_code, 504)
            self.assertEqual(settings.openai_api_key, "test-old")

    def test_explicit_mock_mode_stays_mock(self):
        settings.llm_mode_setting = "mock"
        response = self.submit().json()
        self.assertEqual((response["mode"], response["search_mode"]), ("mock", "mock"))


if __name__ == "__main__":
    unittest.main()
