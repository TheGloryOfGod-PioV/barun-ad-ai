"""추천 카피의 근거, 현실성, 독립 평가를 가상 자료로 검사한다."""

from __future__ import annotations

import unittest

from pydantic import ValidationError

from app.ad_quality import GATES, RUBRIC, review_instruction
from app.ad_suggestions import ad_proposals
from app.checker import load_ads_prompt
from app.model_profiles import available_profiles
from app.schemas import LLMAdFix
from eval.ad_copy_review import Rating, evaluate

COFFEE = "향긋한 드립백 커피 한 상자에 7개입. 드립백을 컵에 걸고 물을 부어 내린다."
LINES = {
    "creative": "한 모금 마시려다, 향을 한 번 더",
    "factual": "향긋한 커피를 드립백으로 간편하게 즐겨요",
    "numeric": "한 봉씩 꺼내 즐기는 커피 향, 드립백 7개입",
}
BASES = {
    "creative": "향긋한 드립백 커피",
    "factual": "드립백을 컵에 걸고 물을 부어 내린다",
    "numeric": "향긋한 드립백 커피 한 상자에 7개입",
}


def decisions(facts=COFFEE, *, support=None, standalone=True, **lines):
    fix = LLMAdFix.model_validate({
        "number": 1, "fragment": "대한민국에서 가장 향긋한 커피", "note": "",
        "basis": {**BASES, **(support or {})}, **LINES, **lines,
    })
    return {
        k: why for k, _, _, why in ad_proposals(
            fix, facts, flagged="대한민국에서 가장", standalone=standalone,
        )
    }


class AdQualityTests(unittest.TestCase):
    def test_shared_rules_and_model_instructions(self):
        base = load_ads_prompt()
        profiles = available_profiles()
        for p in profiles:
            prompt = p.copy_prompt(base)
            self.assertIn("원문이 팔고 있는 매력", prompt)
            self.assertIn("80점", prompt)
            for q in GATES.values():
                self.assertIn(q, prompt)
            for name, weight in RUBRIC.values():
                self.assertIn(f"{name} {weight}점", prompt)
            for line in (p.creative, p.factual, p.numeric):
                self.assertIn(line, prompt)
            expected = base.rstrip()
            if p.id == "gpt-4o-mini":
                expected += (
                    f"\n\n# 문구별 작성 요령\ncreative — {p.creative}\n"
                    f"factual — {p.factual}\nnumeric — {p.numeric}"
                )
            self.assertEqual(prompt, expected + "\n\n# 최종 검토\n" + review_instruction())

    def test_facts_and_missing_evidence(self):
        self.assertEqual(decisions(), {"창의성": "", "사실성": "", "수치성": ""})
        errors = decisions(support={"creative": "자두 향이 나는 원두"})
        self.assertTrue(errors["창의성"])
        self.assertFalse(errors["수치성"])
        self.assertTrue(decisions(support={"factual": ""})["사실성"])
        self.assertTrue(decisions(support={"creative": "대한민국에서 가장"})["창의성"])
        self.assertFalse(decisions("", support={"creative": "향긋한 커피"})["창의성"])
        self.assertTrue(decisions("")["수치성"])
        self.assertNotIn("수치성", decisions(numeric=""))

    def test_shared_number_and_time_checks(self):
        for field, kind in zip(LINES, ("창의성", "사실성", "수치성")):
            with self.subTest(kind=kind):
                basis = {field: COFFEE}
                self.assertFalse(decisions(support=basis, **{field: "향긋한 아침을 여는 드립백 7개입"})[kind])
                for invalid in ("드립백 17개로 여는 아침", "커피 향 가득, 최대 7개입", "7시간 이어지는 커피 향",
                                "하루 종일 향긋한 드립백 7개", "시중 제품보다 향긋한 커피 7개"):
                    self.assertTrue(decisions(support=basis, **{field: invalid})[kind])
        self.assertTrue(decisions(creative="월요일이라 커피 생각이 나요")["창의성"])
        self.assertTrue(decisions(numeric="드립백 7개입")["수치성"])
        self.assertTrue(decisions(numeric="7개")["수치성"])
        self.assertFalse(decisions(standalone=False, numeric="7개")["수치성"])
        self.assertTrue(decisions(factual="시험 결과 향긋한 드립백입니다")["사실성"])
        self.assertTrue(decisions(numeric="드립백 7개와 향긋한 아침", support={"numeric": "드립백"})["수치성"])
        self.assertTrue(all(decisions(note="10개 주문 시").values()))

    def test_claims_and_context_remain_grounded(self):
        self.assertTrue(decisions(creative="커피 한 잔에 자두 향을 담아")["창의성"])
        self.assertFalse(decisions(COFFEE + " 원두에 자두 향이 있다.", creative="커피 한 잔에 자두 향을 담아")["창의성"])
        self.assertFalse(decisions(creative="잔을 채우는 향부터 천천히")["창의성"])
        facts = "이어폰만 완충 후 음악 8시간 연속 재생"
        for spec in ("음악 연속 재생 8시간", "8시간 연속 재생 가능합니다"):
            self.assertTrue(decisions(facts, numeric=spec, support={"numeric": facts})["수치성"])
        self.assertFalse(decisions(
            facts, numeric="내가 고른 음악을 8시간 연속으로", support={"numeric": facts},
        )["수치성"])

    def test_evaluation_all_can_fail_and_ties_are_allowed(self):
        def rate(letter, value, fail="", kind="창의성"):
            return Rating(
                case="커피-1", candidate=letter, kind=kind, text=LINES["creative"],
                gates={k: k != fail for k in GATES}, scores=dict.fromkeys(RUBRIC, value),
                reason="모의 채점",
            )
        self.assertEqual(rate("A", 4).score, 80)
        for gate in GATES:
            bad = rate("A", 5, gate)
            self.assertFalse(bad.passed)
            self.assertEqual(evaluate([bad, rate("B", 3)])[0]["winners"], [])
        results = evaluate([rate("A", 4), rate("B", 4), rate("A", 5, "focused", "수치성")])
        self.assertEqual([r["winners"] for r in results], [["A", "B"], []])
        with self.assertRaises(ValidationError):
            rate("A", 6)
        with self.assertRaises(ValueError):
            evaluate([rate("A", 4), rate("A", 5)])


if __name__ == "__main__":
    unittest.main()
