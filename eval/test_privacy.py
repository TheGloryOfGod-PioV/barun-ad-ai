"""Offline release checks. Never use a provider's real credentials."""
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from app import ai_calls, api_keys, main, privacy
from app.config import settings
from app.helpdocs import help_index
from app.images import checked
from app.llm import embed_texts
from app.rag import index
from app.vectors import VectorIndex
from eval.offline import ORIGIN, TestClient, png


class PrivacyTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(
            privacy, _tabs={}, _key_times=privacy.deque(), _units=0, _calls=0, _day=date.today(),
        ))
        self.probe = stack.enter_context(patch.object(api_keys, "_probe", return_value=""))
        self.client = stack.enter_context(TestClient(main.app))
        self.a = {"X-Barun-Tab": "a"*64, "X-Key-Check": "1"}
        self.b = {"X-Barun-Tab": "b"*64, "X-Key-Check": "1"}

    def update(self, headers, disconnect=False):
        return self.client.post(api_keys.CHECK_PATH, headers=headers, json={
            "provider": "OpenAI", "api_key": None if disconnect else "offline-sample",
            "disconnect": disconnect,
        })

    def providers(self, headers):
        result = self.client.get("/api/health", headers=headers)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertNotIn("offline-sample", result.text)
        return result.json()["configured_providers"]

    def test_tab_scope_and_disconnect(self):
        self.assertEqual(self.update(self.a).status_code, 200)
        self.assertEqual(self.providers(self.a), ["OpenAI"])
        self.assertEqual(self.providers(self.b), [])
        self.assertEqual(self.providers({}), [])
        self.assertFalse(self.update(self.a, True).json()["connected"])
        self.assertEqual(self.providers(self.a), [])
        self.probe.assert_called_once()

    def test_idle_expiry(self):
        self.update(self.a)
        tab = privacy._tabs[self.a["X-Barun-Tab"]]
        tab.touched -= privacy.IDLE_SECONDS + 1
        privacy.purge()
        self.assertFalse(tab.openai_api_key)
        self.assertEqual(self.providers(self.a), [])

    def test_missing_tab_rejected_for_key(self):
        self.assertEqual(self.update({"X-Key-Check": "1"}).status_code, 403)
        self.probe.assert_not_called()

    def test_local_only(self):
        with TestClient(main.app, client=("192.0.2.1", 50001)) as client:
            for route in ("/", "/api/health", "/api/local-models"):
                self.assertEqual(client.get(route).status_code, 403)
        for headers in ({"Origin":"https://example.invalid"}, {"Host":"example.invalid"},
                        {"Sec-Fetch-Site":"cross-site"}, {"Forwarded":"for=example.invalid"}):
            response = self.client.post("/api/check", headers=headers, json={"text":"광고"})
            self.assertEqual(response.status_code, 403)

    def test_home_and_api_headers(self):
        page = self.client.get("/")
        self.assertEqual(page.headers["x-frame-options"], "DENY")
        self.assertEqual(page.headers["x-content-type-options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)

    def test_bounded_body(self):
        self.assertEqual(self.client.post("/api/check",content=b"plain").status_code,415)
        with patch.dict(privacy.LIMITS, {"/api/check":12}):
            r = self.client.post("/api/check",json={"text":"문구 점검"})
            self.assertEqual(r.status_code,413)
        self.probe.assert_not_called()

    def test_bounded_active_work(self):
        with patch.object(privacy,"_pending",6):
            self.assertEqual(self.client.post("/api/check",json={"text":"광고"}).status_code,429)

    def test_server_quota_all_attempts(self):
        with patch.object(settings, "cloud_daily_units", 24):
            privacy.reserve("ok", 8)
            privacy.reserve("ok", 8)
            with self.assertRaises(ai_calls.AIError):
                privacy.reserve("ok", 8)
            self.assertEqual(privacy._calls,2)

    def test_per_tab_quota(self):
        token = privacy.active_tab.set(privacy.Tab())
        try:
            with patch.object(settings,"cloud_tab_units",0):
                with self.assertRaises(ai_calls.AIError):
                    privacy.reserve("영화관", 1)
        finally:
            privacy.active_tab.reset(token)

    def test_real_file_header(self):
        self.assertTrue(checked("data:image/png;base64,"+png()))
        self.assertFalse(checked("data:image/jpeg;base64,"+png()))
        self.assertFalse(checked("data:image/png;base64,"+png(width=4097)))
        self.assertFalse(checked("data:image/png;base64,"+png(width=4000,height=4000)))

    def test_reference_search(self):
        with patch.object(settings,"llm_mode_setting","real"):
            self.assertEqual(settings.index_mode,"local")
            self.assertTrue(index.search("누구나 입장료 무료"))
            self.assertTrue(help_index.nearest(embed_texts(["파일로 저장"])[0],3))

    def test_vectors_order_and_filter(self):
        vector = VectorIndex(["A","B"],[[1.,0.],[0.,1.]],["name","body"])
        opts = dict(query_embeddings=[[0.,1.]],n_results=2)
        self.assertEqual(vector.query(**opts)["ids"],[["B","A"]])
        self.assertEqual(vector.query(**opts,where={"part":{"$in":["name"]}})["ids"],[["A"]])

    def test_builtin_batch_twenty(self):
        texts = (Path(__file__).parents[1]/"examples"/"batch20.txt").read_text(
            encoding="utf-8-sig").strip().split("\n\n")
        response = self.client.post("/api/batch",json={"model":"builtin","texts":texts})
        self.assertEqual(response.status_code,200)
        items = response.json()["items"]
        self.assertEqual(len(items),20)
        self.assertEqual(sum(i["finding_count"] for i in items),9)
        self.probe.assert_not_called()
