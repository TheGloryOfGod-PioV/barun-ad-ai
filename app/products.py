"""법령·고시에 품목으로 적혀 있는 상품을 상품 이름에서 찾아 상품 종류를 정한다.

상품 종류는 짧은 AI 호출로 가려내지만, 문구에 "의료기기", "의약외품" 같은 분류 이름이 없으면
AI는 임신 테스트기, 생리대, 워셔액 같은 물건을 "일반 상품"으로 답하는 일이 많았다
(README의 "상품 종류 판별을 고친 뒤 새 문항으로 다시 잰 결과").
어떤 물건이 의약외품·의료기기·생활화학제품인지는 사람의 판단이 아니라 고시에 품목으로 적혀 있다.
그래서 그 목록을 자료(data/products/product_types.json)로 두고, AI가 읽어 낸 상품 이름에서 찾는다.
AI를 한 번 더 부르지 않으므로 비용과 시간은 늘지 않는다.

- 자료의 item은 고시에 적힌 품목 이름 그대로이고, 원문과 같은지는 eval/verify_products.py로 확인한다.
- names는 판매자가 그 품목을 부르는 이름이다. 고시를 읽고 손으로 붙인 것이고(자동으로 뽑은 것이 아님),
  법률 전문가의 검토를 받은 것은 아니다.
- 이름만으로는 가릴 수 없는 물건(안대, 마사지기, 필터 등)은 넣지 않았다. 표에 없으면 AI의 답을 그대로 쓴다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.config import settings

_WORD_CHAR = "0-9A-Za-z가-힣"
_NOT_WORD = re.compile(f"[^{_WORD_CHAR}]+")


@dataclass(frozen=True)
class ProductType:
    category: str
    source: str  # sources의 id
    cite: str
    item: str  # 고시에 적힌 품목 이름
    names: tuple[str, ...]
    whole: tuple[str, ...]
    unless: tuple[str, ...]
    needs: tuple[str, ...]
    also: tuple[str, ...]


@dataclass(frozen=True)
class ProductMatch:
    entry: ProductType
    name: str  # 상품 이름에서 찾은 말(자료의 names에 적힌 모양)
    source_short: str  # 그 품목이 적힌 고시의 이름

    @property
    def category(self) -> str:
        return self.entry.category

    def keeps(self, category: str) -> bool:
        """AI가 답한 상품 종류가 이 품목에서도 될 수 있는 종류인지."""
        return category == self.entry.category or category in self.entry.also

    @property
    def basis(self) -> str:
        """화면에 보여 줄 근거 한 줄."""
        return f"'{self.name}' → {self.source_short}의 '{self.entry.item}'"


def _clean(name: str) -> str:
    """따옴표·괄호 같은 문장부호를 띄어쓰기로 바꾸고 띄어쓰기를 하나로 줄인다."""
    return " ".join(_NOT_WORD.sub(" ", name).split())


def _squeeze(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _pattern(name: str, whole: bool) -> re.Pattern[str]:
    """이름을 찾는 정규식.

    - 띄어쓰기는 있어도 없어도 된다("임신 테스트기" = "임신테스트기").
    - 이름 뒤에 글자가 이어지면 다른 낱말이다("마스크" ≠ "마스크팩", "파스" ≠ "파스타").
    - 이름 앞에는 다른 말이 붙어도 된다("죽염치약", "무선 체온계"). whole이면 앞에도 붙을 수 없다.
    """
    letters = [re.escape(char) for char in _clean(name) if not char.isspace()]
    head = f"(?<![{_WORD_CHAR}])" if whole else ""
    return re.compile(head + r"\s?".join(letters) + f"(?![{_WORD_CHAR}])", re.IGNORECASE)


def _blocked(word: str, name: str) -> bool:
    """상품 이름에 이 말이 있는지. 한 글자짜리 말("손", "코")은 낱말의 첫머리에 있을 때만 본다.

    한 글자를 아무 데서나 찾으면 "신발 세정제"의 "발" 같은 것까지 걸린다.
    """
    word = word.strip()
    if len(word) == 1:
        return any(token.startswith(word) for token in name.split())
    return _squeeze(word) in _squeeze(name)


# 문구에 적힌 상품 이름의 앞뒤를 볼 때 여기서 끊는다: 문장부호와 숫자(가격·수량·용량).
_PHRASE_END = re.compile(r"[.!?,\n·/()\[\]~:;|0-9]")
_PHRASE_AFTER = 20  # 이름 뒤로 보는 글자 수
_WORDS_BEFORE = 2  # 이름 앞으로 보는 낱말 수
# 딸린 물건을 함께 준다는 말. 이 말이 있으면 그 품목을 파는 문구로 본다("체온계 보관 케이스 증정").
_GIVEN_WITH = ("증정", "포함", "사은품", "무료", "제공", "드립니다", "드려요")


def _phrase_around(text: str, start: int, end: int) -> tuple[str, str]:
    """문구에서 이름이 적힌 자리의 앞 두 낱말과 뒤 구절. 문장부호나 숫자를 만나면 거기서 끊는다."""
    before = _PHRASE_END.split(text[max(0, start - 30) : start])[-1]
    before = " ".join(before.split()[-_WORDS_BEFORE:])
    after = _PHRASE_END.split(text[end : end + _PHRASE_AFTER])[0]
    return before, " ".join(after.split())


class ProductTable:
    def __init__(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.checked_on: str = data["checked_on"]
        self.sources: dict[str, dict] = {item["id"]: item for item in data["sources"]}
        # 그 품목이 아니라는 말은 두 가지다.
        # - 딸린 물건(케이스, 파우치, 커버): 이름 뒤에 올 때만 본다. 우리말에서는 뒤에 오는 말이 그 물건이다
        #   ("생리대 파우치"는 파우치, "순면 커버 생리대"는 생리대).
        # - 장난감·모형·강의: 앞에 오든 뒤에 오든 그 품목이 아니다("병원놀이 청진기", "향초 만들기 클래스").
        self.accessory: tuple[str, ...] = tuple(data["not_the_product"]["after_the_name"])
        self.pretend: tuple[str, ...] = tuple(data["not_the_product"]["anywhere"])
        self.entries: list[ProductType] = []
        self._patterns: list[tuple[int, int, ProductType, str, re.Pattern[str]]] = []
        for order, item in enumerate(data["entries"]):
            assert item["source"] in self.sources, f"출처를 알 수 없는 품목: {item['item']}"
            entry = ProductType(
                category=item["category"],
                source=item["source"],
                cite=item["cite"],
                item=item["item"],
                names=tuple(item["names"]),
                whole=tuple(item.get("whole", [])),
                unless=tuple(item.get("unless", [])),
                needs=tuple(item.get("needs", [])),
                also=tuple(item.get("also", [])),
            )
            self.entries.append(entry)
            for name in entry.names:
                self._patterns.append((len(_squeeze(name)), order, entry, name, _pattern(name, False)))
            for name in entry.whole:
                self._patterns.append((len(_squeeze(name)), order, entry, name, _pattern(name, True)))
        # 긴 이름부터 본다("손 소독제"가 "소독제"보다, "콘택트렌즈"가 "렌즈"보다 먼저). 길이가 같으면 자료에 적은 순서.
        self._patterns.sort(key=lambda item: (-item[0], item[1]))

    def _other_thing_in_text(self, entry: ProductType, pattern: re.Pattern[str], text: str) -> bool:
        """문구에 적힌 모양을 보면 그 품목이 아닌 다른 물건인지.

        AI는 상품 이름을 줄여 읽기도 한다("체온계 모양 병원놀이 장난감 세트" → "체온계").
        그러면 이름만 봐서는 장난감인 줄 모른다. 그래서 문구에서 그 이름이 처음 나온 자리의
        앞 두 낱말과 뒤 구절에도, 상품 이름에 적용하는 것과 같은 규칙을 적용한다.
        딸린 물건을 함께 준다는 문구("케이스 증정")는 그 품목을 파는 것이므로 그대로 둔다.
        """
        found = pattern.search(text)
        if not found:
            return False
        before, after = _phrase_around(text, found.start(), found.end())
        if any(word in after for word in _GIVEN_WITH):
            return False
        if self._other_thing(before, after):
            return True
        return any(_blocked(word, f"{before} {after}") for word in entry.unless)

    def _other_thing(self, before: str, after: str) -> bool:
        """이름의 앞말·뒷말을 보면 그 품목에 딸린 물건이거나 장난감·강의인지."""
        if any(_blocked(word, after) for word in self.accessory):
            return True
        return any(_blocked(word, f"{before} {after}") for word in self.pretend)

    def find(self, product_name: str, text: str = "", context: bool = True) -> ProductMatch | None:
        """상품 이름에서 표의 품목을 찾는다. 없으면 None.

        product_name: AI가 문구에서 읽어 낸 상품 이름(한두 낱말)
        text: 문구와 상품 정보. 품목의 needs(문구에 있어야 하는 말)와, 문구에 적힌 이름의 앞뒤를 볼 때 쓴다.
        context: False면 문구에 적힌 이름의 앞뒤를 보지 않는다(그 규칙의 효과를 잴 때만 끈다).
        """
        name = _clean(product_name)
        if not name:
            return None
        for _, _, entry, shown, pattern in self._patterns:
            found = pattern.search(name)
            if not found:
                continue
            # 그 품목에 쓰는 딸린 물건(케이스, 거치대)이나 장난감·강의는 그 품목이 아니다.
            if self._other_thing(name[: found.start()], name[found.end() :]):
                continue
            if any(_blocked(word, name) for word in entry.unless):
                continue
            if entry.needs and not any(word in text for word in entry.needs):
                continue
            if context and self._other_thing_in_text(entry, pattern, text):
                continue
            return ProductMatch(
                entry=entry, name=shown, source_short=self.sources[entry.source]["short"]
            )
        return None

    def as_dict(self) -> dict:
        return {
            "checked_on": self.checked_on,
            "sources": list(self.sources.values()),
            "entries": len(self.entries),
        }


product_table = ProductTable(settings.products_path)
