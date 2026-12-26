"""모델명을 가린 외부 평가표를 채점한다. python -m eval.ad_copy_review 평가표.json"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, TypeAdapter, model_validator

from app.ad_quality import GATES, PASS_SCORE, RUBRIC


class Rating(BaseModel):
    """같은 광고, 회차, 유형에서는 익명 후보별로 한 번씩 평가한다."""

    model_config = ConfigDict(extra="forbid")
    case: str
    kind: Literal["창의성", "사실성", "수치성"]
    candidate: str
    text: str
    gates: dict[str, StrictBool]
    scores: dict[str, StrictInt]
    reason: str

    @model_validator(mode="after")
    def validate_sheet(self) -> Rating:
        if not all(s.strip() for s in (self.case, self.candidate, self.text, self.reason)):
            raise ValueError("문항, 후보, 문구, 평가 이유는 필수입니다.")
        if self.gates.keys() != GATES.keys():
            raise ValueError("사실, 초점, 맥락, 게시 가능성을 모두 평가해 주세요.")
        if self.scores.keys() != RUBRIC.keys() or any(not 0 <= v <= 5 for v in self.scores.values()):
            raise ValueError("다섯 항목을 각각 0~5점으로 평가해 주세요.")
        return self

    @property
    def score(self) -> int:
        return sum(self.scores[k] * weight // 5 for k, (_, weight) in RUBRIC.items())

    @property
    def passed(self) -> bool:
        return all(self.gates.values()) and self.score >= PASS_SCORE


def evaluate(rows: list[Rating]) -> list[dict]:
    """통과자끼리만 비교한다. 동점자는 함께 남기며 전원 탈락이면 winners가 빈 목록이다."""
    groups: dict[tuple[str, str], dict[str, Rating]] = {}
    for row in rows:
        group = groups.setdefault((row.case, row.kind), {})
        if row.candidate in group:
            raise ValueError(f"{row.case} {row.kind}의 후보 {row.candidate} 중복")
        group[row.candidate] = row
    results = []
    for (case, kind), group in groups.items():
        best = max((r.score for r in group.values() if r.passed), default=None)
        results.append({
            "case": case, "kind": kind,
            "winners": [k for k, r in group.items() if r.passed and r.score == best],
            "candidates": {
                k: {"score": r.score, "passed": r.passed, "reason": r.reason,
                    "failed_gates": [name for name, ok in r.gates.items() if not ok]}
                for k, r in group.items()
            },
        })
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="광고 문구별 독립 평가표 채점. API 호출 없음")
    parser.add_argument("sheet", type=Path, help="익명 평가 목록 JSON")
    args = parser.parse_args()
    rows = TypeAdapter(list[Rating]).validate_json(args.sheet.read_text(encoding="utf-8-sig"))
    print(json.dumps(evaluate(rows), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
