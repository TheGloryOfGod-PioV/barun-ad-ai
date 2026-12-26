"""일괄 점검의 상한과 문구별 진행 상태를 외부 AI 호출 없이 확인한다."""

import json
import threading
import unittest
from unittest.mock import patch

from eval.offline import TestClient, png

from app import ai_calls, main
from eval import test_local as local
from eval import test_model_profiles as cloud


class BatchProgressTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def stream(self, texts, model="builtin", **options):
        response = self.client.post("/api/batch/stream", json=dict(model=model, texts=texts, **options))
        self.assertEqual(response.status_code, 200, response.text[:150])
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.headers["cache-control"], "no-store")
        events = [json.loads(line) for line in response.iter_lines()]
        self.assertEqual(events[0]["event"], "start")
        self.assertEqual(events[-1]["event"], "done")
        items = [event["data"] for event in events if event["event"] == "item"]
        self.assertEqual(events[0]["data"]["total"], len(items))
        self.assertEqual(sorted(i["index"] for i in items), list(range(1, len(items) + 1)))
        return events, items, events[-1]["data"]

    def test_limit_and_ordered_equivalence(self):
        self.assertEqual(self.client.get("/api/health").json()["max_batch_items"], 20)
        texts = ["첫 주문은 무조건 반값!", "연필을 종이 상자에 담았습니다."] * 10
        with patch("app.main.charge") as charge, patch("app.llm.write_ads") as write:
            events, items, summary = self.stream(texts)
            full = self.client.post("/api/batch", json=dict(model="builtin", texts=texts)).json()
            charge.assert_not_called()
            write.assert_not_called()
        self.assertEqual(dict(summary, items=sorted(items, key=lambda i: i["index"])), full)
        self.assertEqual(summary["clean_count"], 10)
        for index in range(1, 21):
            steps = [e["event"] for e in events if e["data"].get("index") == index]
            self.assertEqual(steps, ["search", "review", "item"])

    def test_21_and_invalid_limit_blocked_before_calls(self):
        with patch("app.main.charge") as charge, patch("app.main.check_events") as check:
            for route in ("/api/batch", "/api/batch/stream"):
                response = self.client.post(route, json=dict(texts=["문구"] * 21))
                self.assertEqual(response.status_code, 422)
                self.assertIn("20개", response.json()["detail"])
                self.assertEqual(self.client.post(route, json=dict(texts=["  "])).status_code, 400)
                invalid = dict(texts=["하나"], model="builtin", review_max_tokens=1024)
                self.assertEqual(self.client.post(route, json=invalid).status_code, 400)
            charge.assert_not_called()
            check.assert_not_called()

    def test_long_text_skipped_without_losing_other_results(self):
        events, items, summary = self.stream(["  ", "가" * 2001, "안녕하세요", "나" * 2000])
        self.assertEqual(len(items), 3)
        skipped = next(i for i in items if i["index"] == 1)
        self.assertIn("2000자", skipped["error"])
        self.assertNotIn(1, [e["data"]["index"] for e in events if e["event"] == "search"])
        self.assertEqual(summary["clean_count"], 2)

    def test_failure_isolated_and_unexpected_text_hidden(self):
        check = main.check_events

        def partial(text, **kw):
            if text == "실패":
                raise ai_calls.AIError("출력 토큰 한도에 도달했습니다.")
            if text == "내부 오류":
                raise RuntimeError("private-server-details")
            yield from check(text, **kw)

        with patch("app.main.check_events", partial), self.assertLogs(main.logger, level="WARNING"):
            events, items, summary = self.stream(["실패", "내부 오류", "연필입니다.", "첫 주문은 무조건 반값!"])
        self.assertNotIn("private-server-details", str(events))
        self.assertEqual(sum(bool(i["error"]) for i in items), 2)
        self.assertIn("출력 토큰 한도", next(i for i in items if i["index"] == 1)["error"])
        self.assertEqual(summary["clean_count"], 1)
        self.assertGreater(summary["total_findings"], 0)

    def test_cloud_uses_review_settings_once_per_item(self):
        case = cloud.ModelTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        with patch("app.main.charge") as charge:
            _, _, summary = self.stream([cloud.TEXT] * 5, "gpt-6-luna", review_effort="high", review_max_tokens=4096)
            charge.assert_called_once()
            self.assertEqual(charge.call_args.kwargs["cost"], 5)
        self.assertEqual(summary["total_findings"], 5)
        reviews = [req for task, req in case.calls if task == "LLMCheckResult"]
        self.assertEqual(len(reviews), 5)
        self.assertTrue(all(r["max_output_tokens"] == 4096 and r["reasoning"]["effort"] == "high" for r in reviews))
        self.assertNotIn("LLMAdRewrites", dict(case.calls))

    def test_local_runs_one_at_a_time(self):
        case = local.LocalTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        events, _, summary = self.stream([cloud.TEXT] * 3, local.TEXT, review_max_tokens=2048)
        self.assertEqual([e["event"] for e in events[1:-1]], ["search", "review", "item"] * 3)
        self.assertEqual(summary["meta"]["mode"], "local")
        self.assertEqual(summary["meta"]["review_max_tokens"], 0)
        self.assertEqual([r["options"]["num_predict"] for k, r in case.calls if k == "LLMCheckResult"], [-1] * 3)
        self.assertNotIn("LLMAdRewrites", dict(case.calls))

    def test_out_of_order_completion_has_stable_indices(self):
        original = main._batch_item
        next_started = threading.Event()

        def hold_first(number, text, models, report):
            if number == 1 and not next_started.wait(4):
                raise TimeoutError
            if number == 5:
                # 네 작업 중 하나가 완료되어야 다섯 번째 작업이 시작된다.
                next_started.set()
            return original(number, text, models, report)

        texts = [f"문구 {i}" for i in range(1, 6)]
        with patch("app.main._batch_item", hold_first):
            _, items, _ = self.stream(texts)
        self.assertNotEqual(items[0]["index"], 1)
        self.assertTrue(all(i["text"] == texts[i["index"] - 1] and not i["error"] for i in items))
