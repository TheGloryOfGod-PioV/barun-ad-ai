"""반복 문구, 로컬 검색, 일괄 처리의 회귀 검사. 외부 모델과 통신하지 않는다."""

import base64
import json
import unittest
from math import sqrt
from unittest.mock import patch

from eval.offline import TestClient, png

from app import builtin, checker, local_search, main
from app.config import MAX_IMAGE_BYTES, MAX_TEXT_CHARS
from app.model_profiles import Models
from app.rag import index
from app.schemas import ImageIn


class PositionTests(unittest.TestCase):
    def test_many_repeats_keep_utf16_offsets(self):
        text = "🚴 최고! " * 300
        result = builtin.inspect_text(text)
        found, spans, _, dropped = checker.validate_result(text, result, index.rules_by_id)
        self.assertEqual(spans, [(6*i+2, 6*i+4) for i in range(300)])
        self.assertEqual([(f.start, f.end) for f in found], [(7*i+3, 7*i+5) for i in range(300)])
        self.assertFalse(dropped)

    def test_overlaps_and_nonsequential_claims(self):
        text = "무조건 반값. 최고의 할인. 무조건 반값. 최고!"
        locator = checker._QuoteLocator(text)
        self.assertEqual(locator.take("최고"), (8, 11))
        self.assertEqual(locator.take("무조건"), (0, 3))
        self.assertEqual(locator.take("무조건 반값"), (16, 22))
        self.assertIsNone(locator.take("최고의 할인"))
        self.assertEqual(locator.take("최고"), (24, 26))
        self.assertIsNone(locator.take("최고"))

    def test_empty_quotation_does_not_create_highlight(self):
        self.assertIsNone(checker.locate_quote("무조건 배송", "\n\t"))
        self.assertIsNone(checker.locate_quote("우산", "　"))

    def test_sentence_groups_keep_both_kinds(self):
        data = checker.run_check("무조건! 완벽한 상품.\n업계 최고! 무조건!", models=Models.select("builtin", ""))
        self.assertEqual(len(data.groups), 4)
        for group in data.groups:
            self.assertEqual({s.kind for s in group.suggestions}, {"창의성", "사실성"})


class LocalSearchTests(unittest.TestCase):
    def test_scores_include_unknown_grams_and_stable_ties(self):
        rows = [("first", ["가나", "가나다"]), ("second", ["가나다"]), ("none", ["!", "a"])]
        search = local_search._TextIndex(rows)
        for text in ("가나다🌷라", "나나", "", "가나", "가 나!", "abc가나가나"):
            query = local_search._grams(text)
            expected = []
            for key, words in rows:
                pieces = [local_search._grams(w) for w in words]
                best = max((len(query & p) / sqrt(len(query) * len(p))
                            for p in pieces if p and query), default=0.0)
                expected.append((key, round(best, 4)))
            expected.sort(key=lambda pair: pair[1], reverse=True)
            self.assertEqual(search.rank(text), expected)

    def test_each_distinct_sentence_is_ranked_only_once(self):
        subject = local_search._RULES
        with patch.object(subject, "rank", wraps=subject.rank) as rank:
            local_search.rules("무료 배송! " * 60)
        self.assertEqual(rank.call_count, 2)


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def test_overlong_rows_do_not_use_daily_quota(self):
        for url in ("/api/batch", "/api/batch/stream"):
            with patch("app.main.charge") as charge, patch("app.main._models") as models:
                models.return_value = Models.select("gpt-4o-mini", "")
                with patch("app.main.check_events", side_effect=main.ai_calls.AIError("모의 중단")):
                    self.client.post(url, json={"texts": ["정상", "여기", "가" * (MAX_TEXT_CHARS+1)]})
                charge.assert_called_once()
                self.assertEqual(charge.call_args.kwargs["cost"], 2)
                charge.reset_mock()
                self.client.post(url, json={"texts": ["가" * (MAX_TEXT_CHARS+1)]})
                charge.assert_not_called()

    def test_sync_and_stream_keep_successful_items_after_a_failure(self):
        original = main.check_events

        def check(text, **options):
            if text == "오류":
                raise main.ai_calls.AIError("토큰 한도 초과")
            yield from original(text, **options)

        payload = {"model": "builtin", "texts": ["무료 배송!", "오류", "연필입니다."]}
        with patch("app.main.check_events", check), self.assertLogs(main.logger, level="WARNING"):
            full = self.client.post("/api/batch", json=payload)
            stream = self.client.post("/api/batch/stream", json=payload)
        self.assertEqual(full.status_code, 200)
        events = [json.loads(line) for line in stream.iter_lines()]
        items = sorted((e["data"] for e in events if e["event"] == "item"), key=lambda i: i["index"])
        self.assertEqual(full.json(), dict(events[-1]["data"], items=items))
        self.assertIn("토큰 한도", items[1]["error"])
        self.assertEqual(full.json()["clean_count"], 1)
        self.assertGreater(full.json()["total_findings"], 0)

    def test_batch_skips_unused_single_copy_edits(self):
        models = Models.select("builtin", "")
        for text in ("무료 배송! 무조건 반값!", "국내 최고! 국내 최고!", "한 봉지입니다."):
            expected = checker.run_check(text, rewrite=False, models=models)
            with patch("app.checker.build_units", side_effect=AssertionError("unexpected edit work")):
                result = main._batch_item(1, text, models)
            self.assertEqual(result.findings, expected.findings)

    def test_image_size_counts_actual_bytes(self):
        for size in (MAX_IMAGE_BYTES-1, MAX_IMAGE_BYTES, MAX_IMAGE_BYTES+1):
            encoded = png(size)
            data = ImageIn(model="gpt-4o-mini", image_data_url="data:image/png;base64," + encoded)
            with (patch("app.main.charge"), patch("app.main._require_provider"),
                  patch("app.llm.read_image_text", return_value="정상") as read):
                if size <= MAX_IMAGE_BYTES:
                    self.assertEqual(main.extract_image(data, None).text, "정상")
                    read.assert_called_once()
                else:
                    with self.assertRaises(main.HTTPException) as error:
                        main.extract_image(data, None)
                    self.assertEqual(error.exception.status_code, 413)
                    read.assert_not_called()
