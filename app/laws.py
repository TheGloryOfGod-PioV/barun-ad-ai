"""법령 자료(data/laws/laws.json)를 읽고, 점검 기준 조항과 상품 종류에 맞는 조문을 골라 준다.

조문 번호와 조문 글은 AI가 쓰지 않는다. 국가법령정보센터 원문에서 옮겨 둔 자료를
서버가 그대로 붙인다(AI가 없는 조문을 지어내는 일을 막기 위해서다).
자료가 원문과 같은지는 eval/verify_laws.py로 확인한다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from app.config import settings

# 상품 종류를 알 수 없을 때 쓰는 값. 모든 상품에 적용되는 조문만 붙는다.
DEFAULT_CATEGORY = "general"
ALL = "all"


@dataclass(frozen=True)
class Provision:
    id: str
    law: str  # 법령 줄임 이름(laws의 id)
    cite: str  # 조문 위치. 예: 제3조제1항제1호
    title: str
    lead: str  # 호·목을 옮긴 경우 그 위의 본문
    text: str
    partial: bool
    categories: tuple[str, ...]
    url: str

    @property
    def specific(self) -> bool:
        """특정 상품 종류에만 적용되는 조문인지."""
        return ALL not in self.categories

    def applies_to(self, category: str) -> bool:
        return ALL in self.categories or category in self.categories


class LawBook:
    def __init__(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.checked_on: str = data["checked_on"]
        self.source: dict = data["source"]
        self.categories: list[dict] = data["categories"]
        self.laws: list[dict] = data["laws"]
        self.not_covered: list[dict] = data["not_covered"]
        self.provisions: dict[str, Provision] = {
            item["id"]: Provision(
                id=item["id"],
                law=item["law"],
                cite=item["cite"],
                title=item["title"],
                lead=item["lead"],
                text=item["text"],
                partial=item["partial"],
                categories=tuple(item["categories"]),
                url=item["url"],
            )
            for item in data["provisions"]
        }
        self._labels = {item["id"]: item["label"] for item in self.categories}
        self._raw = data["provisions"]

    def is_category(self, category: str) -> bool:
        return category in self._labels

    def category_id(self, label: str) -> str:
        """상품 종류의 한글 이름을 id로 바꾼다. 모르는 이름이면 일반 상품으로 본다."""
        for item in self.categories:
            if item["label"] == label:
                return item["id"]
        return DEFAULT_CATEGORY

    def category_label(self, category: str) -> str:
        return self._labels.get(category, self._labels[DEFAULT_CATEGORY])

    def unknown(self, ids: list[str]) -> list[str]:
        return [item for item in ids if item not in self.provisions]

    def pick(self, ids: list[str], category: str) -> list[str]:
        """조항에 연결된 조문 가운데 이 상품 종류에 적용되는 것만 고른다.

        그 상품에만 적용되는 조문을 앞에 둔다(더 직접적인 근거이기 때문이다).
        """
        chosen = [self.provisions[item] for item in ids if self.provisions[item].applies_to(category)]
        chosen.sort(key=lambda provision: not provision.specific)
        return [provision.id for provision in chosen]

    def as_dict(self) -> dict:
        """화면에 그대로 내려 주는 법령 자료."""
        return {
            "checked_on": self.checked_on,
            "source": self.source,
            "categories": self.categories,
            "laws": self.laws,
            "provisions": self._raw,
            "not_covered": self.not_covered,
        }


lawbook = LawBook(settings.laws_path)
