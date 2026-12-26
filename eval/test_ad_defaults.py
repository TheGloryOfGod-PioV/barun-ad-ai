"""창의성·사실성 보완, 교체 범위, 근거 검증."""

import unittest
from unittest.mock import patch

from app.ad_defaults import _BY_RULE, _NEUTRAL, _TOPICS, basic_suggestions
from app.ad_suggestions import comparison_claim
from app.checker import apply_edits, build_units, default_edits
from app.config import settings
from app.schemas import Finding, LLMAdFix, Suggestion


def finding(quote, number, rule="E-2"):
    return Finding(
        quote=quote, rule_id=rule, rule_title="조항", type_code=rule[0], type_label="유형",
        reason="조건 불명", suggestion="조건을 적어 주세요", start=0, end=len(quote), group=number,
    )


def answer(span, number=1, **data):
    values = dict(number=number, fragment=span, creative="", factual="", numeric="", note="",
                  basis=dict(creative="", factual="", numeric=""))
    return LLMAdFix(**{**values, **data})


def check(text, quotes, fixes, *, facts="", rule="E-2", provide=True):
    rows = [finding(q, i, rule) for i, q in enumerate(quotes, 1)]
    spans = [(text.index(q), text.index(q) + len(q)) for q in quotes]
    return build_units(text, rows, spans, fixes, facts, provide_defaults=provide)


class DefaultTests(unittest.TestCase):
    def test_first_order_with_blank_response(self):
        text = "첫 주문은 무조건 반값!"
        units, dropped = check(text, ["무조건 반값"], [answer(text[:-1])])
        self.assertIn("비워", dropped[0].why)
        self.assertEqual([s.kind for s in units[0].suggestions], ["창의성", "사실성"])
        for option in units[0].suggestions:
            self.assertTrue(option.basic)
            self.assertFalse(option.note or option.basis)
            self.assertIn("첫 주문", option.text)
            self.assertNotRegex(option.text, r"무조건|반값|할인율|\d|쿠폰|○|확인하세요")
        self.assertEqual(apply_edits(text, default_edits(units)), "첫 주문 전, 내 할인 혜택부터 챙겨보세요!")

    def test_missing_number_bad_span_and_filtered_answers(self):
        text = "오늘도 반가워요. 첫 주문은 무조건 반값! 다음에 또 만나요."
        for fixes in ([], [answer("원문 밖")], [answer("첫 주문은 무조건 반값",
                creative="첫 주문은 반값", factual="전 상품 50% 할인", numeric="오늘만 50% 할인",
                basis=dict.fromkeys(["creative", "factual", "numeric"], "첫 주문"))]):
            with self.subTest(fixes=fixes):
                units, rejected = check(text, ["무조건 반값"], fixes)
                self.assertTrue(rejected)
                self.assertTrue(units[0].suggestions)
                self.assertTrue(all(s.basic for s in units[0].suggestions))
                self.assertEqual(apply_edits(text, default_edits(units)),
                                 "오늘도 반가워요. 첫 주문 전, 내 할인 혜택부터 챙겨보세요! 다음에 또 만나요.")

    def test_spelled_out_discount_needs_support_even_in_notes(self):
        original = "첫 주문은 무조건 반값"
        for facts in ("", "첫 주문 최대 50% 할인", "첫 주문 50% 적립"):
            for creative, note in [("첫 주문은 반값", ""), ("첫 주문을 시작해 보세요", "반값 할인")]:
                fix = answer(original, creative=creative, note=note,
                             basis=dict(creative=facts or "첫 주문", factual="", numeric=""))
                units, rejected = check(original, ["무조건 반값"], [fix], facts=facts)
                self.assertTrue(rejected)
                self.assertTrue(all(item.basic for item in units[0].suggestions))

    def test_approved_copy_survives(self):
        text = "첫 주문은 무조건 반값! 대한민국에서 가장 향긋한 커피."
        ok = answer("대한민국에서 가장 향긋한 커피", 2, creative="마시기 전, 향부터 한 모금",
                    basis=dict(creative="향긋한 커피", factual="", numeric=""))
        units, _ = check(text, ["무조건 반값", "대한민국에서 가장"], [ok])
        self.assertEqual(len(units), 2)
        self.assertTrue(units[0].suggestions[0].basic)
        self.assertEqual([s.kind for s in units[1].suggestions], ["창의성", "사실성"])
        self.assertTrue(units[1].suggestions[1].basic)
        self.assertIn("커피", units[1].suggestions[1].text)
        self.assertFalse(units[1].suggestions[0].basic)
        self.assertEqual(units[1].suggestions[0].text, ok.creative)

    @patch.object(settings, "llm_mode_setting", "real")
    def test_all_combinations_preserve_accepted_proposals(self):
        original = "업계 최고 이어폰"
        facts = "이어폰 완충 후 음악 8시간 연속 재생"
        values = ["귀에 쏙, 음악은 쭉", "이어폰을 완충해 음악을 연속으로 들어요", "좋아하는 음악을 8시간 연속으로"]
        keys = ("creative", "factual", "numeric")
        for mask in range(8):
            with self.subTest(mask=mask):
                chosen = {key: values[i] if mask & (1 << i) else "" for i, key in enumerate(keys)}
                model = answer(original, **chosen, note="완충 후", basis=dict.fromkeys(keys, facts))
                units, _ = check(original, ["업계 최고"], [model], facts=facts, rule="A-1")
                options = units[0].suggestions
                expected = ["창의성", "사실성"] + (["수치성"] if mask & 4 else [])
                self.assertEqual([s.kind for s in options], expected)
                self.assertEqual(len({s.text for s in options}), len(expected))
                for i, option in enumerate(options):
                    if mask & (1 << i):
                        self.assertEqual((option.text, option.basis, option.note, option.basic),
                                         (values[i], facts, "완충 후", False))
                    else:
                        self.assertEqual((option.basis, option.note, option.basic), ("", "", True))

    def test_rejections_are_per_kind_and_keep_the_span(self):
        original = "업계 최고 이어폰을 만나보세요."
        fix = answer("업계 최고", creative="완벽한 차단", factual="직접 고르는",
                     numeric="음악을 40시간 더", basis=dict.fromkeys(["creative", "factual", "numeric"], "이어폰"))
        units, rejected = check(original, ["업계 최고"], [fix], facts="이어폰", rule="A-1")
        self.assertEqual((units[0].start, units[0].end), (0, len("업계 최고")))
        self.assertEqual([s.kind for s in units[0].suggestions], ["창의성", "사실성"])
        self.assertEqual([s.basic for s in units[0].suggestions], [True, False])
        self.assertEqual({s.kind for s in rejected}, {"창의성", "수치성"})
        self.assertNotIn("40", apply_edits(original, default_edits(units)))

    def test_fallback_collision_preserves_both_kinds(self):
        for existing, copy in [
            ("창의성", "커피 한 잔의 향을 천천히 즐겨보세요"),
            ("사실성", "마시기 전, 커피 향부터 천천히"),
        ]:
            item = Suggestion(kind=existing, text=copy)
            added = basic_suggestions("업계 최고 커피", "A-1", ["업계 최고"], existing=(item,))
            self.assertEqual(len(added), 1)
            self.assertNotEqual(added[0].text, copy)
            self.assertNotEqual(added[0].kind, existing)
            self.assertTrue(added[0].basic)
        options = basic_suggestions("향긋한 커피", "A-1", ["커피"])
        self.assertEqual([s.kind for s in options], ["창의성", "사실성"])
        self.assertTrue(all("커피" not in s.text for s in options))

    def test_duplicate_model_output(self):
        original = "대한민국에서 가장 향긋한 커피"
        value = "마시기 전, 향부터 한 모금"
        fix = answer(original, creative=value, factual=value,
                     basis=dict.fromkeys(["creative", "factual", "numeric"], "향긋한 커피"))
        units, rejected = check(original, ["대한민국에서 가장"], [fix], rule="A-1")
        self.assertEqual([s.basic for s in units[0].suggestions], [False, True])
        self.assertNotEqual(units[0].suggestions[1].text, value)
        self.assertEqual(rejected[-1].kind, "사실성")

    def test_group_recovery_and_legacy(self):
        text = "첫 주문은 무조건 반값에 전국 무료배송!"
        quotes = ["무조건 반값", "전국 무료배송"]
        units, _ = check(text, quotes, [])
        self.assertEqual(units[0].members, [0, 1])
        self.assertTrue(units[0].suggestions)
        self.assertNotIn("무료배송", apply_edits(text, default_edits(units)))
        legacy, _ = check(text, quotes, None, provide=False)
        self.assertFalse(any(g.suggestions for g in legacy))

    def test_no_invented_flavor_or_numbers(self):
        text = "대한민국에서 가장 향긋한 커피."
        units, _ = check(text, ["대한민국에서 가장"], [], rule="A-1")
        for s in units[0].suggestions:
            self.assertIn("커피", s.text)
            self.assertNotRegex(s.text, r"자두|월요일|최고|가장|\d")
        self.assertTrue(units[0].suggestions)

    def test_default_library(self):
        pairs = [item[1:] for item in _TOPICS] + list(_BY_RULE.values()) + [_NEUTRAL]
        for pair in pairs:
            for copy, limit in zip(pair, (26, 42)):
                self.assertLessEqual(len(copy), limit, copy)
                self.assertFalse(comparison_claim(copy), copy)
                self.assertNotRegex(copy, r"\d|○|반값|보장|인증|무조건|완벽")
        for rule in ("A-1", "B-1", "C-2", "D-1", "E-1", "E-2", "E-3", "F-1", "F-3", "G-1"):
            self.assertTrue(basic_suggestions("최고", rule, ["최고"]))


if __name__ == "__main__":
    unittest.main()
