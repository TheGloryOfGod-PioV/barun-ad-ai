"""지적이 확정된 뒤 창의성·사실성 중 비어 있는 종류에만 쓰는 고객용 예문.

원문은 주제를 고르는 데만 사용한다. 외부 입력을 초안에 끼워 넣거나 할인율, 효능,
인증이나 성능을 추측하지 않는다. 검증된 AI 제안과 구분하며 자동으로 적용하지 않는다.
"""

from __future__ import annotations

import re

from app.ad_suggestions import comparison_claim
from app.schemas import Suggestion

# 첫 문구는 광고의 리듬을 살리고 두 번째는 구매자가 할 수 있는 일을 분명히 쓴다.
# 혜택이 확정되지 않았을 때는 할인 자체보다 할인 여부를 살펴보는 행동을 권한다.
_TOPICS = (
    (r"^(?=.*첫(?:번째)?(?:주문|구매|결제))(?=.*(?:할인|반값|반액|쿠폰|특가))",
     "첫 주문 전, 내 할인 혜택부터 챙겨보세요", "첫 주문에 할인이 적용되는지 살펴보세요"),
    (r"배송비|무료배송|택배비",
     "주문 전, 우리 집 배송비부터", "받으실 주소로 배송비를 미리 알아보세요"),
    (r"도착|당일발송|당일배송|새벽배송",
     "기다리는 그날, 도착일을 미리 살펴봐요", "주문 전 예상 배송일을 살펴보세요"),
    (r"환불|반품|교환",
     "마음이 바뀔 때를 위해, 주문 전 한 번 더", "구매 전 교환과 반품 조건을 살펴보세요"),
    (r"할인|반값|반액|쿠폰|특가|세일",
     "결제는 잠깐, 내게 맞는 할인부터", "결제 전에 적용 가능한 할인과 최종 가격을 살펴보세요"),
    (r"커피|드립백|원두",
     "마시기 전, 커피 향부터 천천히", "커피 한 잔의 향을 천천히 즐겨보세요"),
    (r"이어폰|헤드폰|음악|재생시간|연속재생",
     "오늘의 첫 곡을 골라보세요", "듣고 싶었던 음악을 지금 재생해 보세요"),
    (r"포토북|사진첩|사진인화",
     "사진첩 속 그날을 한 장씩 넘겨보세요", "간직하고 싶은 사진을 골라 한 권에 담아보세요"),
    (r"사료|급식기",
     "외출 전, 우리 아이 밥부터 챙겨요", "우리 아이의 식사 시간에 맞춰 급식 방법을 골라보세요"),
    (r"캐리어|여행가방|기내반입",
     "떠날 곳을 정했다면, 이제 짐을 꾸릴 차례", "여행 일정과 짐에 맞는 가방을 골라보세요"),
    (r"피아노|연습실",
     "연주하고 싶은 그 곡, 오늘 연습해 봐요", "연습할 시간에 맞춰 이용 가능한 공간을 살펴보세요"),
    (r"보습|크림|스킨케어|피부",
     "내 피부를 위한 시간, 오늘부터", "피부에 맞는지 성분과 사용법을 살펴보세요"),
)
_BY_RULE = {
    "E-1": ("마음에 담아 뒀다면, 지금 살펴보세요", "원하는 상품을 천천히 골라보세요"),
    "E-2": ("주문 전, 마지막으로 가격 한 번 더", "결제 전에 최종 가격과 적용 조건을 살펴보세요"),
    "E-3": ("나에게 맞는 혜택을 찾아보세요", "내게 적용되는 혜택과 이용 조건을 살펴보세요"),
    "F-3": ("구매 후까지 생각한 선택", "주문 전에 교환과 환불 조건을 살펴보세요"),
    "G": ("내 취향에 딱 맞을지 직접 만나보세요", "직접 살펴보고 내게 맞는지 판단해 보세요"),
    "B": ("내 일상에 맞는 방법을 찾아보세요", "어떻게 사용하는지 먼저 살펴보세요"),
    "C": ("내가 찾던 조건, 하나씩 살펴보세요", "필요한 조건에 맞는지 상세 정보를 살펴보세요"),
}
_NEUTRAL = ("내게 맞는 선택, 지금 만나보세요", "어떤 점이 내게 맞을지 천천히 살펴보세요")


def basic_suggestions(
    fragment: str, rule_id: str, quotes: list[str], *, left: str = "", right: str = "",
    existing: tuple[Suggestion, ...] = (),
) -> list[Suggestion]:
    """검증된 제안은 그대로 두고, 빠진 종류만 교체 범위에 맞는 예문으로 채운다."""
    context = re.sub(r"\s+", "", left + fragment + right)
    backups = (
        ("직접 고르는 즐거움", "나에게 맞는지 상품 정보를 살펴보세요"),
        ("취향대로 골라보세요", "필요한 조건을 확인하고 골라보세요"),
        ("내 마음이 가는 쪽으로", "구매 전 상세 정보를 읽어보세요"),
    )
    if right.strip():
        # 예: ‘업계 최고’ 뒤의 ‘이어폰’과 이웃한 다른 지적은 바꾸지 않는다.
        if re.match(r"(?:을|를|이|가|은|는|의|에|로|으로|입니다|인\b)", right):
            choices = ("나만의 선택", "상품 정보")
            backups = (("내 취향", "상품 설명"), ("오늘의 선택", "상세 정보"), ("나만의 기준", "제품 정보"))
        elif re.match(r"(?:합니다|됩니다|하세요|하고|하는)", right):
            choices = ("선택", "확인")
            backups = (("발견", "확인 후 선택"), ("경험", "검토"), ("만끽", "선택"))
        else:
            choices = ("내 취향에 맞는", "직접 고르는")
            backups = (("나를 위한", "용도에 맞춰 고르는"), ("마음에 드는", "살펴보고 고르는"), ("내가 찾던", "내게 맞는"))
    elif left.strip():
        choices = ("직접 만나보세요", "자세히 살펴보세요")
        backups = (("지금 만나보세요", "정보를 확인해 보세요"), ("직접 골라봐요", "꼼꼼히 살펴보세요"), ("취향대로 골라요", "자세히 알아보세요"))
    else:
        choices = _BY_RULE.get(rule_id, _BY_RULE.get(rule_id[:1], _NEUTRAL))
        for pattern, creative, factual in _TOPICS:
            if re.search(pattern, context):
                choices = (creative, factual)
                break

    def key(value: str) -> str:
        return re.sub(r"[\W_]", "", value).casefold()

    used = {key(fragment), *(key(s.text) for s in existing)}
    flagged = [key(q) for q in quotes if key(q)]
    present = {s.kind for s in existing}
    result = []
    for index, kind in enumerate(("창의성", "사실성")):
        if kind in present:
            continue
        options = [pair[index] for pair in (choices, *backups)]
        candidates = [s for s in options if key(s) not in used and not comparison_claim(s)]
        # 지적된 말이 예문에도 있거나 다른 종류와 문구가 같으면 다음 예문을 쓴다.
        copy = next((s for s in candidates if not any(q in key(s) for q in flagged)), None)
        if copy is None:
            # 한 글자 조사 등으로 모든 예문이 걸려도 원문이나 다른 제안을 복제하지 않는다.
            copy = min(candidates, key=lambda s: sum(len(q) for q in flagged if q in key(s)))
        used.add(key(copy))
        result.append(Suggestion(kind=kind, text=copy, basic=True))
    return result
