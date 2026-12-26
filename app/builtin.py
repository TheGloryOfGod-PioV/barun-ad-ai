"""No AI 점검. 기준표의 문제 표현 예와 자주 쓰는 변형을 원문에서 찾는다."""

from __future__ import annotations

import re

from app.rag import index
from app.schemas import LLMCandidate, LLMCheckResult

# 범위·숫자·조사가 달라지는 표현을 보완한다. '면 100%' 같은 함량 자체는 잡지 않는다.
_VARIANTS = {
    "A-1": (
        r"(?:대한민국|국내|전국|세계|업계|시장)(?:에서|의)?\s*(?:가장|제일)\s*[가-힣]{1,12}",
        r"(?:대한민국|국내|전국|세계|업계|시장)(?:에서|의)?\s*(?:최고|최초|유일|최대|최소|(?:판매(?:량)?\s*)?1\s*위)",
        r"(?<![가-힣0-9])(?:최고의?|최초의?|유일한|판매(?:량)?\s*1\s*위|1\s*위|No\.\s*1)(?![0-9])",
        r"(?:가장|제일)\s*(?:향긋한|가벼운|뛰어난|저렴한|빠른|오래가는|좋은|강력한|효과적인)",
    ),
    "A-2": (
        r"완벽(?:히|하게|한|하[다죠]|합니다)|무조건|절대로?",
        r"100\s*%\s*(?:제거|보장|차단|해결|효과|안전|만족|완벽)",
        r"(?:오늘\s*(?:밤\s*)?주문해도\s*)?내일(?:이면|까지)?[^.!?\n]{0,12}도착(?:합니다|해요|보장)",
    ),
    "A-3": (r"(?:누구나|누구든지|모든\s*사람이?)\s*(?:효과|성공|합격|가능)",),
    "B-1": (r"(?:질병|감기|탈모|아토피|관절염|당뇨|암)(?:을|를)?\s*(?:완치|치료|예방)",),
    "B-3": (r"(?:바르는\s*)?즉시\s*주름이?\s*사라[지짐져집]", r"\d+\s*(?:주|일)\s*(?:만에|에)\s*\d+\s*kg\s*감량"),
    "B-4": (r"단\s*\d+\s*(?:초|분|시간)\s*만에", r"\d+\s*년이?\s*지나도\s*변색되지\s*않[는아습]"),
    "B-6": (r"주름\s*개선|미백\s*효과",),
    "C-1": (r"(?:만족도|재구매율|추천율)\s*\d+(?:\.\d+)?\s*%",),
    "D-1": (r"(?:경쟁사|타사|일반|기존|다른)\s*(?:제품|상품)?\s*(?:대비|보다)(?:\s*훨씬)?",),
    "E-1": (r"오늘만|마감\s*임박|품절\s*임박",),
    "E-2": (r"(?:첫\s*(?:구매|주문|결제)(?:은|는|시)?\s*)?(?:무조건\s*)?(?:반값|반액|최대\s*\d+\s*%\s*할인)",),
    "E-3": (r"(?:전국\s*어디(?:든|나)\s*)?(?:무료\s*배송|배송비(?:는|가)?\s*(?:무료|공짜|0\s*원))",),
    "F-1": (r"(?:결과|성공|합격|효과|수익|만족)\s*(?:100\s*%\s*)?보장",),
    "F-2": (r"(?:부작용|위험|자극)(?:이|은)?\s*(?:전혀\s*)?(?:없는|없이|없음|없습니다|제로)",),
    "F-3": (r"(?:무조건\s*|100\s*%\s*|전액\s*){1,3}(?:환불|보상)",),
}


def _patterns():
    for rule in index.rules:
        for example in rule.examples:
            yield rule, re.compile(r"\s*".join(map(re.escape, example.split())), re.I)
        for variant in _VARIANTS.get(rule.rule_id, ()):
            yield rule, re.compile(variant, re.I)


_PATTERNS = tuple(_patterns())


def inspect_text(text: str) -> LLMCheckResult:
    """겹치는 표현은 같은 자리에서 가장 구체적인 구절을 우선하고, 반복된 표현은 각각 돌려준다."""
    matches = [(m, rule) for rule, pattern in _PATTERNS for m in pattern.finditer(text)]
    matches.sort(key=lambda pair: (pair[0].start(), -pair[0].end()))
    candidates = []
    end = 0
    for match, rule in matches:
        if match.start() < end:
            continue
        end = match.end()
        candidates.append(LLMCandidate(
            quote=match.group(), rule_id=rule.rule_id, verdict="지적",
            evidence_in_text="", measurable_fact=False,
            reason=f"내장 기준의 ‘{rule.title}’에 해당할 수 있는 표현입니다. 문맥과 근거를 직접 확인해 주세요.",
            suggestion=rule.rewrite_hint or "표현을 뒷받침하는 자료와 적용 조건을 확인해 주세요.",
        ))
    return LLMCheckResult(candidates=candidates, not_ad_copy=[])
