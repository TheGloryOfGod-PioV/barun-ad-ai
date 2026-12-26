"""추천 문구의 근거 인용, 수치·단위와 형식을 대조한다. 문맥과 설득력은 별도로 평가한다."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator

from app.schemas import LLMAdFix

KINDS = ("창의성", "사실성", "수치성")
_UNSUPPORTED = re.compile(
    r"경쟁사|경쟁\s*제품|타사|타\s*제품|다른\s*(?:제품|상품|브랜드|회사)|업계|동급|시중|자사\s*대비"
    r"|(?:제품|상품|일반형|기존|종전|모델|브랜드|[a-zA-Z]\d+)\s*(?:대비|보다)"
    r"|(?:국내|세계|시장|판매)\s*(?:최초|유일|최대|최소)|최고|최저가|최상급|[0-9]+\s*(?:위|등(?!급))"
    r"|무조건|완벽|절대로?|누구나|끝없이|100\s*%\s*(?:차단|보장|해결|제거)",
    re.IGNORECASE,
)
_VALUE = re.compile(
    r"(?P<max>최대|최소)?\s*(?P<number>\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?P<unit>만\s*원|천\s*원|원|시간|개월|년|주일|주|일|분|초|회|명|단|종|장|개|대|병|봉|팩|매|포|박스|세트|잔|배|인분|"
    r"킬로그램|그램|리터|밀리리터|센티미터|미터|퍼센트|도|°\s*c|%|h|k?wh|mah|kw|w|kg|mg|g|ml|l|mm|cm|km|m|gb|tb|db)?"
    r"\s*(?P<bound>이상|이하|이내|미만|초과)?"
)


def _quantities(text: str) -> list[tuple[str, str, str, str]]:
    value = unicodedata.normalize("NFKC", text).lower()
    return [
        (m["number"].replace(",", ""), (m["unit"] or "").replace(" ", ""), m["max"] or "", m["bound"] or "")
        for m in _VALUE.finditer(value)
    ]


def comparison_claim(text: str) -> bool:
    return bool(_UNSUPPORTED.search(unicodedata.normalize("NFKC", text)))


def _quantity_error(text: str, facts: str, *, numeric: bool) -> str:
    actual = _quantities(text)
    if numeric and not any(q[1] for q in actual):
        return "상품 정보로 확인한 숫자와 단위가 필요함"
    known = _quantities(facts)
    for number, unit, limit, bound in actual:
        matches = [q for q in known if q[:2] == (number, unit)]
        if not matches:
            return "상품 정보에 없는 수치 또는 단위"
        if not any(q[2:] == (limit, bound) for q in matches):
            return "상품 정보의 최대·최소 또는 범위 조건과 다름"
    return ""


# 대안이 문장 전체일 때만 적용한다. 앞뒤 원문이 이어지는 부분 교체는 짧은 구절도 가능하다.
_SPEC_WORDS = re.compile(
    r"충전\s*후|완충\s*(?:후|시)|음악|연속|재생|최대|최소|사용|가능|시간|지속|유지|포함|구성|기준"
    r"|용량|길이|무게|중량|포장|온도|수량|측정|결과|밝기|단계|보온|할인|합니다|입니다|(?:총|약|입)\b"
)
_REPORT = re.compile(r"(?:시험|실험|측정|조사|검증)\s*(?:결과|조건|기준)|(?:나타났|확인되었|측정되었)습니다")
_TIME_PROMISE = re.compile(r"하루\s*종일|온종일|밤새도록|언제까지나|아침부터\s*밤까지")
_WEEKDAY = re.compile(r"[월화수목금토일]요일")
# 구체적인 향·맛을 새로 붙인 경우만 좁게 본다. '은은한 향', '느껴지는 맛' 같은 수식은 제외한다.
_FLAVOR = re.compile(
    r"(?<!\w)([가-힣a-zA-Z]{2,12}?)[ \t]*(?:향|맛)(?=(?:이|을|은|과|만|에|도|의|으로|부터|까지)?(?:\W|$))"
)
_BASIS_FIELDS = dict(zip(KINDS, ("creative", "factual", "numeric")))


def basis_for(fix: LLMAdFix, kind: str) -> str:
    return " ".join(getattr(fix.basis, _BASIS_FIELDS[kind]).split())


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _spec_only(text: str, basis: str) -> bool:
    """숫자만 있거나 '단위 + 제품명/사양'만 남은 한 줄을 찾는다."""
    rest = _VALUE.sub(" ", _normalize(text))
    rest = _SPEC_WORDS.sub(" ", rest)
    words = re.findall(r"[가-힣a-z]+", rest)
    # 예: '드립백 7개입'은 구성표다. 사용 장면이나 고객에게 건네는 한마디가 있어야 한다.
    return not words or (len(words) <= 2 and " ".join(words) in _normalize(basis))


_HALF_PRICE = re.compile(r"반\s*값|반액|절반\s*(?:가격|할인)")


def _unsupported_half_price(text: str, source: str) -> bool:
    if not _HALF_PRICE.search(text):
        return False
    if _HALF_PRICE.search(source):
        return False
    # ‘최대 50%’나 ‘50% 적립’만으로 반값을 단정할 수 없다.
    return not re.search(r"50\s*%\s*할인", source) or bool(_quantity_error("50%", source, numeric=True))


def _copy_error(
    text: str, kind: str, basis: str, facts: str, fragment: str, *, flagged: str, standalone: bool,
) -> str:
    numeric = kind == "수치성"
    evidence = _normalize(basis)
    if not evidence or not any(char.isalnum() for char in evidence):
        return "추천 문구의 근거 인용이 없음"
    from_facts = evidence in _normalize(facts)
    if not from_facts and (
        evidence not in _normalize(fragment) or (flagged and _normalize(flagged) in evidence)
    ):
        return "상품 정보나 지적을 제외한 원문에서 근거 인용을 찾지 못함"

    # 한글로 쓴 할인율도 원문의 할인 약속만으로 뒷받침할 수 없다.
    if _unsupported_half_price(text, evidence if from_facts else "") or _unsupported_half_price(text, facts):
        return "상품 정보에서 반값 할인 근거를 찾지 못함"
    # 원문에 쓴 수치는 증빙이 아니다. 숫자가 있으면 세 유형 모두 같은 방식으로 검사한다.
    if numeric or any(c.isdigit() for c in _normalize(text)):
        if not from_facts:
            return "수치가 있는 추천 문구는 상품 정보의 근거가 필요함"
        if why := _quantity_error(text, facts, numeric=numeric):
            return why
        if _quantity_error(text, basis, numeric=numeric):
            return "인용한 근거에 해당 수치·단위·한정어가 없음"
        if standalone and _spec_only(text, basis):
            return "숫자와 사양만 나열해 고객에게 전할 쓰임이 빠짐"
    context = _normalize(facts + "\n" + fragment)
    for match in _FLAVOR.finditer(text):
        name = match.group(1)
        if name.endswith(("한", "는", "은", "운", "던", "진", "긴", "의", "할", "을", "된")):
            continue
        if _normalize(name) not in context:
            return "자료에 없는 구체적인 향이나 맛을 덧붙임"
    if _REPORT.search(text):
        return "광고 본문에 시험·측정 보고가 들어감"
    if any(m.group() not in fragment + "\n" + facts for m in _WEEKDAY.finditer(text)):
        return "근거와 원문에 없는 특정 요일이 들어감"
    for match in _TIME_PROMISE.finditer(text):
        if re.sub(r"\s", "", match.group()) not in re.sub(r"\s", "", facts):
            return "상품 정보에 없는 사용 시간을 약속함"
    return ""


def ad_proposals(
    fix: LLMAdFix, facts: str, *, flagged: str = "", standalone: bool = True,
) -> Iterator[tuple[str, str, str, str]]:
    """종류, 대안, 고지, 거절 사유. 공통 고지 오류와 개별 문구 오류를 분리한다."""
    note = " ".join(fix.note.split())
    note_error = _quantity_error(note, facts, numeric=False)
    if _unsupported_half_price(note, facts):
        note_error = "고지에 상품 정보로 확인되지 않는 반값 할인이 들어감"
    for kind, raw, limit in zip(KINDS, (fix.creative, fix.factual, fix.numeric), (26, 42, 32)):
        text = " ".join(raw.split()).strip("\"“”")
        if not text:
            continue
        why = note_error
        if len(text) > limit or len(note) > 180:
            why = "추천 문구 또는 고지의 길이 초과"
        elif "○" in text + note or comparison_claim(text) or comparison_claim(note):
            why = "비교·순위·절대 표현 또는 빈칸이 들어감"
        elif not why:
            why = _copy_error(
                text, kind, basis_for(fix, kind), facts, fix.fragment,
                flagged=flagged, standalone=standalone,
            )
        yield kind, text, note, why
