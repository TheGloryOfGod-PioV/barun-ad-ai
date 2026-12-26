"""세 광고 유형에 공통으로 적용할 작성·평가 기준. 생성 모델의 점수는 서비스 결과에 쓰지 않는다."""

GATES = {
    "grounded": "본문과 고지가 근거에 맞고 중요한 조건이 남아 있는가",
    "focused": "원문이 전달하려던 핵심 장점을 살렸는가",
    "coherent": "행동과 맥락이 자연스럽고 무엇을 파는지 분명한가",
    "publishable": "사양 나열이나 설명문에 그치지 않고 그대로 광고에 쓸 수 있는가",
}
RUBRIC = {
    "attention": ("주목도", 25),
    "appeal": ("구매 매력", 25),
    "clarity": ("자연스러움과 가독성", 20),
    "originality": ("제품에 어울리는 독창성", 20),
    "finish": ("게시 완성도", 10),
}
PASS_SCORE = 80


def review_instruction() -> str:
    gates = " / ".join(GATES.values())
    weights = ", ".join(f"{label} {weight}점" for label, weight in RUBRIC.values())
    return (
        f"세 문구를 각각 점검한다. {gates}\n"
        f"하나라도 아니면 다시 쓴다. 모두 맞으면 {weights}을 기준으로 다듬는다. "
        f"{PASS_SCORE}점에 못 미치면 같은 답변 안에서 개선한다. "
        "점수가 낮아도 창의성과 사실성을 모두 비우지 않는다. 근거가 부족하면 원문에 있는 구매·사용 상황을 "
        "살려 수치나 효과를 약속하지 않는 초대 문구로 다시 쓴다. 점수와 검토 과정은 출력하지 않는다."
    )
