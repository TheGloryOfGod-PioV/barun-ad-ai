"""점검 기준 문서를 조항 단위로 나눠 메모리 색인에 넣고 검색한다.

흐름: 기준 문서 읽기 → 조항 단위 분할 → 임베딩 → 저장 → 문장별 검색 → 상위 조항 선택
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

from app.vectors import VectorIndex

from app.config import settings
from app.laws import lawbook
from app.llm import embed_texts

_TYPE_HEADING = re.compile(r"^##\s+([A-Z])\.\s+(.+?)\s*$")
_RULE_HEADING = re.compile(r"^###\s+([A-Z]-\d+)\s+(.+?)\s*$")
_CRITERION_LINE = re.compile(r"^- 판단 기준:\s*(.+)$", re.MULTILINE)
_REWRITE_LINE = re.compile(r"^- 바꿔 쓰기 방향:\s*(.+)$", re.MULTILINE)
_EXAMPLES_LINE = re.compile(r"^- 문제 표현 예:\s*(.+)$", re.MULTILINE)
_EXCEPTION_LINE = re.compile(r"^- 지적하지 않는 경우:\s*(.+)$", re.MULTILINE)
_LAWS_LINE = re.compile(r"^- 관련 법령:\s*(.*)$")
# 검색에 쓰는 문장 수의 한도. 12였을 때는 긴 문구의 13번째 문장부터는 검색하지 않아
# 뒤쪽 문장에 맞는 조항이 빠졌다. 문구 길이 한도(2,000자)를 다 채워도 문장마다 검색하도록 넉넉히 둔다.
_MAX_QUERY_SENTENCES = 60
# 문장마다 이 순위 안에 든 조항은 top_k를 넘더라도 빼지 않는다.
# 2였을 때는 점검 기준의 예시와 다른 말로 쓴 문구에서 정답 조항이 자주 빠졌다
# (보지 않은 문항 h1: 정답 조항이 문장별 2위 안에 든 비율 60%).
# 임베딩 모델을 text-embedding-3-large로 바꾸고 3으로 올린 뒤 같은 문항에서 95%가 됐다
# (records/eval_holdout/retrieval_log.md).
_KEEP_PER_QUERY = 3


@dataclass(frozen=True)
class Rule:
    rule_id: str
    type_code: str
    type_label: str
    title: str
    body: str
    # 이 조항에 닿는 법령 조문의 id(data/laws/laws.json).
    # 검색 색인과 AI에게는 넘기지 않고, 서버가 결과에 붙인다.
    law_ids: tuple[str, ...] = ()

    @property
    def document(self) -> str:
        """AI에게 근거로 보여 주는 조항 전체 글."""
        return f"({self.rule_id}) {self.title}\n유형: {self.type_label}\n{self.body}"

    @property
    def criterion(self) -> str:
        match = _CRITERION_LINE.search(self.body)
        return match.group(1).strip() if match else ""

    @property
    def rewrite_hint(self) -> str:
        match = _REWRITE_LINE.search(self.body)
        return match.group(1).strip() if match else ""

    @property
    def examples(self) -> list[str]:
        match = _EXAMPLES_LINE.search(self.body)
        return re.findall(r'"([^"]+)"', match.group(1)) if match else []

    @property
    def exception(self) -> str:
        match = _EXCEPTION_LINE.search(self.body)
        return match.group(1).strip() if match else ""

    @property
    def summary(self) -> str:
        """검색에 들지 않은 조항을 AI에게 짧게 보여 줄 때 쓰는 글(판단 기준과 지적하지 않는 경우만).

        점검 프롬프트 v8에서만 쓴다. 검색이 정답 조항을 놓치면 AI가 넘겨받은 조항 가운데 가까운 것에
        끼워 맞추므로, 나머지 조항을 요약으로 함께 넘겨 맞는 조항을 고를 수 있게 해 본 것이다.
        시험해 보니 놓친 조항을 맞히는 만큼 문제 없는 문구를 지적하는 일도 늘어서
        쓰지 않기로 했다. 그 실행을 다시 해 볼 수 있게 남겨 둔다(--prompt v8).
        """
        lines = [f"({self.rule_id}) {self.title}", f"- 판단 기준: {self.criterion}"]
        if self.exception:
            lines.append(f"- 지적하지 않는 경우: {self.exception}")
        return "\n".join(lines)

    def index_entries(self) -> list[tuple[str, str]]:
        """검색용으로 벡터 DB에 넣는 글 조각들. (조각 id, 글)

        조항 전체를 벡터 하나로만 넣으면 판단 기준·예시·예외·바꿔 쓰기 방향이 섞여
        짧은 홍보 문장과 잘 맞지 않았다. 그래서 조항 전체, 판단 기준, 문제 표현 예
        하나하나를 따로 넣고, 어느 조각이 걸리든 그 조항 전체를 돌려준다.
        """
        entries = [(f"{self.rule_id}#doc", self.document)]
        if self.criterion:
            entries.append((f"{self.rule_id}#criterion", f"{self.title}: {self.criterion}"))
        entries.extend(
            (f"{self.rule_id}#ex{number}", phrase)
            for number, phrase in enumerate(self.examples, start=1)
        )
        return entries


def load_rules(path: Path) -> list[Rule]:
    """기준 문서를 '### 조항번호 제목' 단위로 나눈다."""
    rules: list[Rule] = []
    type_labels: dict[str, str] = {}
    current: tuple[str, str] | None = None
    body: list[str] = []
    law_ids: list[str] = []

    def flush() -> None:
        if current is None:
            return
        rule_id, title = current
        code = rule_id.split("-")[0]
        rules.append(
            Rule(
                rule_id=rule_id,
                type_code=code,
                type_label=type_labels.get(code, code),
                title=title,
                body="\n".join(line for line in body if line.strip()),
                law_ids=tuple(law_ids),
            )
        )

    for line in path.read_text(encoding="utf-8").splitlines():
        rule_match = _RULE_HEADING.match(line)
        type_match = _TYPE_HEADING.match(line)
        if rule_match:
            flush()
            current = (rule_match.group(1), rule_match.group(2))
            body, law_ids = [], []
        elif type_match:
            flush()
            current = None
            body, law_ids = [], []
            type_labels[type_match.group(1)] = type_match.group(2)
        elif current is not None:
            laws_match = _LAWS_LINE.match(line)
            if laws_match:
                law_ids = [part.strip() for part in laws_match.group(1).split(";") if part.strip()]
            else:
                body.append(line)
    flush()

    # 기준 문서가 법령 자료에 없는 조문을 가리키면 서버를 켜지 않는다(잘못된 근거를 보여 주지 않기 위해).
    for rule in rules:
        unknown = lawbook.unknown(list(rule.law_ids))
        if unknown:
            raise ValueError(f"{rule.rule_id}: 법령 자료에 없는 조문 {unknown}")
    return rules


def _part_kind(entry_id: str) -> str:
    """조각 id에서 종류를 뽑는다: doc(조항 전체) / criterion(판단 기준) / example(문제 표현 예)."""
    part = entry_id.split("#", 1)[1]
    return "example" if part.startswith("ex") else part


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip() for p in parts if len(p.strip()) >= 2]


class RuleIndex:
    def __init__(self) -> None:
        self.rules = load_rules(settings.guidelines_path)
        self.rules_by_id = {rule.rule_id: rule for rule in self.rules}
        # 색인에 넣는 조각들의 종류. 검색할 때마다 조각을 다시 만들지 않도록 한 번만 구해 둔다.
        self._entry_kinds = [
            _part_kind(entry_id) for rule in self.rules for entry_id, _ in rule.index_entries()
        ]
        self._collection = None
        self._collection_mode = None
        self._lock = threading.Lock()

    def _build(self):
        entries = [entry for rule in self.rules for entry in rule.index_entries()]
        return VectorIndex([key for key, _ in entries],
                           embed_texts([text for _, text in entries]), self._entry_kinds)

    def ensure_ready(self):
        # Share reference vectors only, never a key, a client or a user query.
        mode = settings.index_mode
        with self._lock:
            if self._collection is None or self._collection_mode != mode:
                self._collection = self._build()
                self._collection_mode = mode
            return self._collection

    def search(
        self, text: str, parts: list[str] | None = None
    ) -> list[tuple[Rule, float]]:
        """문장마다 가까운 조항을 찾아 합치고, 최소 top_k개가 되도록 골라 돌려준다.

        v1에서는 문장마다 3개씩만 찾아 합쳤기 때문에 한두 문장짜리 문구는 조항이
        3~4개만 AI에게 넘어갔다(첫 검증에서 놓친 5개 중 4개의 원인).
        지금은 문장마다 모든 조항의 순위를 매긴 뒤 순위가 높은 것부터 고른다.
        """
        ranked = self.rank_rules(text, parts)

        best_score: dict[str, float] = {}
        best_rank: dict[str, int] = {}
        for per_query in ranked:
            for rank, (rule_id, score) in enumerate(per_query):
                if score > best_score.get(rule_id, -1.0):
                    best_score[rule_id] = score
                if rank < best_rank.get(rule_id, len(self.rules)):
                    best_rank[rule_id] = rank

        # 어느 문장에서든 순위가 높았던 조항부터 고른다(같은 순위면 점수 순).
        # 문장이 많은 긴 문구는 문장별 상위 조항만으로 top_k를 넘을 수 있는데,
        # 그 조항들은 빼지 않는다. 그래서 긴 문구는 top_k보다 많이 넘어갈 수 있다.
        ordered = sorted(best_score, key=lambda rid: (best_rank[rid], -best_score[rid]))
        kept = sum(1 for rid in ordered if best_rank[rid] < _KEEP_PER_QUERY)
        chosen = ordered[: max(settings.top_k, kept)]
        chosen.sort(key=lambda rid: best_score[rid], reverse=True)
        return [(self.rules_by_id[rid], round(best_score[rid], 4)) for rid in chosen]

    def _query(self, asking: dict) -> dict:
        return self.ensure_ready().query(**asking)

    def nearest(self, vector: list[float], limit: int) -> list[tuple[Rule, float]]:
        """벡터 하나와 뜻이 가까운 조항을 가까운 순서로 돌려준다. 챗봇이 질문에 맞는 조항을 찾을 때 쓴다.

        점검(search)과 달리 문장으로 나누지 않는다. 질문은 한두 문장이고, 질문의 벡터는 사용법
        검색에도 같이 쓰려고 부르는 쪽에서 한 번만 만든다.
        """
        result = self._query(
            {
                "query_embeddings": [vector],
                "n_results": max(1, len(self._entry_kinds)),
                "include": ["distances"],
            }
        )
        best: dict[str, float] = {}
        for entry_id, distance in zip(result["ids"][0], result["distances"][0]):
            rule_id = entry_id.split("#", 1)[0]
            if rule_id in self.rules_by_id and rule_id not in best:
                best[rule_id] = 1.0 - float(distance) / 2.0
        return [(self.rules_by_id[rid], round(score, 4)) for rid, score in list(best.items())[:limit]]

    def others(self, retrieved: list[tuple[Rule, float]]) -> list[Rule]:
        """검색에 들지 않은 나머지 조항. 기준 문서에 적힌 순서대로 돌려준다."""
        found = {rule.rule_id for rule, _ in retrieved}
        return [rule for rule in self.rules if rule.rule_id not in found]

    def rank_rules(
        self, text: str, parts: list[str] | None = None
    ) -> list[list[tuple[str, float]]]:
        """문장마다(그리고 문구 전체로) 조항을 가까운 순서로 줄 세운다.

        parts를 주면 그 종류의 조각만 써서 찾는다(검색 방식 비교용).
        """
        queries = split_sentences(text)[:_MAX_QUERY_SENTENCES] or [text]
        if len(queries) > 1:
            queries.append(text[:1000])

        # 조각이 150개 안팎이라 전부 받아 와서 조항 단위로 묶는다.
        wanted = sum(1 for kind in self._entry_kinds if parts is None or kind in parts)
        asking = {
            "query_embeddings": embed_texts(queries),
            "n_results": max(1, wanted),
            "where": {"part": {"$in": parts}} if parts else None,
            "include": ["distances"],
        }
        result = self._query(asking)

        ranked: list[list[tuple[str, float]]] = []
        for ids, distances in zip(result["ids"], result["distances"]):
            per_rule: dict[str, float] = {}
            for entry_id, distance in zip(ids, distances):
                rule_id = entry_id.split("#", 1)[0]
                if rule_id in self.rules_by_id and rule_id not in per_rule:
                    # 길이 1인 벡터의 제곱 거리 d와 코사인 유사도 s의 관계: s = 1 - d/2
                    per_rule[rule_id] = 1.0 - float(distance) / 2.0
            ranked.append(list(per_rule.items()))
        return ranked


index = RuleIndex()
