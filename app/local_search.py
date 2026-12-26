"""로컬 실행용 글자 검색. 고정 자료만 메모리에 두고 사용자 입력은 저장하지 않는다."""

from __future__ import annotations

import re
from collections.abc import Iterable
from math import sqrt
from typing import Generic, TypeVar

from app.config import settings
from app.helpdocs import HelpSection, help_index
from app.rag import Rule, index, split_sentences


def _grams(text: str) -> set[str]:
    value = re.sub(r"[\W_]+", "", text.casefold())
    return {value[i:i + 2] for i in range(len(value) - 1)}


_Doc = TypeVar("_Doc")


class _TextIndex(Generic[_Doc]):
    """고정 문서의 두 글자 조합마다 해당하는 조각 번호를 미리 모아 둔다."""

    def __init__(self, rows: Iterable[tuple[_Doc, Iterable[str]]]):
        self.docs: list[_Doc] = []
        self.pieces: list[tuple[int, int]] = []
        self.postings: dict[str, list[int]] = {}
        for doc_id, (doc, texts) in enumerate(rows):
            self.docs.append(doc)
            for text in texts:
                grams = _grams(text)
                if not grams:
                    continue
                part = len(self.pieces)
                self.pieces.append((doc_id, len(grams)))
                for gram in grams:
                    self.postings.setdefault(gram, []).append(part)

    def rank(self, text: str) -> list[tuple[_Doc, float]]:
        query = _grams(text)
        hits: dict[int, int] = {}
        for gram in query:
            for part in self.postings.get(gram, ()):
                hits[part] = hits.get(part, 0) + 1

        # 기존 코사인 점수와 문서별 최댓값, 반올림 후 원본 순서에 따른 동점을 유지한다.
        best = [0.0] * len(self.docs)
        for part, count in hits.items():
            doc_id, size = self.pieces[part]
            score = count / sqrt(len(query) * size)
            if score > best[doc_id]:
                best[doc_id] = score
        ranked = [(doc, round(score, 4)) for doc, score in zip(self.docs, best)]
        ranked.sort(key=lambda match: match[1], reverse=True)
        return ranked


_RULES = _TextIndex((rule, [s for _, s in rule.index_entries()]) for rule in index.rules)
_HELP = _TextIndex((section, [section.document, *section.pieces]) for section in help_index.sections)


def rules(text: str, limit: int | None = None) -> list[tuple[Rule, float]]:
    if limit is not None:
        return _RULES.rank(text)[:limit]
    # 긴 문구 뒤쪽에만 등장한 표현도 찾도록 각 문장의 상위 조항을 함께 보존한다.
    sentences = split_sentences(text)[:60]
    queries = [text] + (sentences if len(sentences) > 1 else [])
    scores: dict[str, float] = {}
    keep: set[str] = set()
    for query in dict.fromkeys(queries):
        ranked = _RULES.rank(query)
        keep.update(rule.rule_id for rule, score in ranked[:3] if score > 0)
        for rule, score in ranked:
            scores[rule.rule_id] = max(scores.get(rule.rule_id, 0.0), score)
    ordered = sorted(scores, key=scores.get, reverse=True)
    keep.update(ordered[:settings.top_k])
    return [(index.rules_by_id[rid], scores[rid]) for rid in ordered if rid in keep]


def help_sections(text: str, limit: int) -> list[tuple[HelpSection, float]]:
    return _HELP.rank(text)[:limit]
