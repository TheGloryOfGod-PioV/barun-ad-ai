"""화면의 "사용법" 창에 적힌 글을 대목별로 읽어 검색할 수 있게 한다. 챗봇이 사용법을 답할 때 쓴다.

사용법을 따로 한 벌 더 적어 두지 않는다. 화면 파일(app/static/index.html)의 사용법 창이
유일한 원본이고, 서버를 켤 때 그 글을 그대로 읽어 온다. 화면의 사용법을 고치면 챗봇의 답도 따라 바뀐다.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from html.parser import HTMLParser

from app.vectors import VectorIndex

from app.config import MAX_BATCH_ITEMS, MAX_QUESTION_CHARS, MAX_TEXT_CHARS, settings
from app.llm import embed_texts

# 화면이 서버 값으로 바꿔 넣는 숫자 자리(data-limit). 글을 읽어 올 때 같은 값으로 채운다.
_LIMITS = {
    "chars": str(MAX_TEXT_CHARS),
    "batch": str(MAX_BATCH_ITEMS),
    "question": str(MAX_QUESTION_CHARS),
}
_BLOCKS = {"p", "li", "dt", "dd"}
_SPACES = re.compile(r"\s+")


@dataclass
class HelpSection:
    id: str  # 화면의 대목 id. 예: help-input
    title: str = ""
    lines: list[str] = field(default_factory=list)
    # 검색용 조각: "작은 제목: 그 설명"처럼 한 가지 내용만 담은 글
    pieces: list[str] = field(default_factory=list)

    @property
    def document(self) -> str:
        """AI에게 근거로 보여 주는 대목 전체 글."""
        return f"({self.id}) {self.title}\n" + "\n".join(self.lines)


class _HelpReader(HTMLParser):
    """사용법 창의 <section id="help-…"> 들을 글로 바꾼다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[HelpSection] = []
        self._section: HelpSection | None = None
        self._stack: list[tuple[str, list[str]]] = []  # 열려 있는 글 덩어리(태그, 모인 글)
        self._in_title = False
        self._skip = 0  # 서버 값으로 바꿔 넣은 자리의 원래 글은 건너뛴다
        self._term = ""  # 지금 읽고 있는 작은 제목(dt)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if tag == "section" and (found.get("id") or "").startswith("help-"):
            self._section = HelpSection(id=found["id"] or "")
            return
        if self._section is None:
            return
        if self._skip:
            self._skip += 1
            return
        if tag == "h3":
            self._in_title = True
        elif tag in _BLOCKS:
            self._stack.append((tag, []))
        elif tag == "span" and found.get("data-limit") in _LIMITS:
            self._text(_LIMITS[found["data-limit"] or ""])
            self._skip = 1

    def handle_endtag(self, tag: str) -> None:
        if self._section is None:
            return
        if self._skip:
            self._skip -= 1
            return
        if tag == "section":
            self.sections.append(self._section)
            self._section = None
            self._term = ""
        elif tag == "h3":
            self._in_title = False
        elif tag in _BLOCKS and self._stack and self._stack[-1][0] == tag:
            _, parts = self._stack.pop()
            self._close(tag, _SPACES.sub(" ", "".join(parts)).strip())

    def handle_data(self, data: str) -> None:
        if self._section is None or self._skip:
            return
        if self._in_title:
            self._section.title += data.strip()
        else:
            self._text(data)

    def _text(self, text: str) -> None:
        if self._stack:
            self._stack[-1][1].append(text)

    def _close(self, tag: str, text: str) -> None:
        section = self._section
        if section is None or not text:
            return
        if tag == "dt":
            self._term = text
            section.lines.append(f"■ {text}")
            return
        # 목록(li)을 품은 설명(dd)은 목록 줄이 이미 들어갔으므로, 남은 머리말만 넣는다.
        section.lines.append(f"- {text}")
        lead = f"{self._term}: " if self._term and tag in {"dd", "li"} else ""
        section.pieces.append(f"{section.title} - {lead}{text}")


def load_help() -> list[HelpSection]:
    reader = _HelpReader()
    reader.feed((settings.static_dir / "index.html").read_text(encoding="utf-8"))
    return reader.sections


class HelpIndex:
    def __init__(self) -> None:
        self.sections = load_help()
        self.by_id = {section.id: section for section in self.sections}
        self._entries = [
            (f"{section.id}#{number}", text, section.id)
            for section in self.sections
            for number, text in enumerate([section.document, *section.pieces])
        ]
        self._collection = None
        self._collection_mode = None
        self._lock = threading.Lock()

    def _build(self):
        return VectorIndex([key for key, _, _ in self._entries],
                           embed_texts([text for _, text, _ in self._entries]))

    def ensure_ready(self):
        # Share reference vectors only, never a key, a client or a user query.
        mode = settings.index_mode
        with self._lock:
            if self._collection is None or self._collection_mode != mode:
                self._collection = self._build()
                self._collection_mode = mode
            return self._collection

    def nearest(self, vector: list[float], limit: int) -> list[tuple[HelpSection, float]]:
        """벡터와 뜻이 가까운 대목을 가까운 순서로 돌려준다. 어느 조각이 걸리든 그 대목 전체를 준다."""
        asking = {
            "query_embeddings": [vector],
            "n_results": len(self._entries),
            "include": ["distances"],
        }
        result = self.ensure_ready().query(**asking)
        best: dict[str, float] = {}
        for entry_id, distance in zip(result["ids"][0], result["distances"][0]):
            section_id = entry_id.split("#", 1)[0]
            if section_id in self.by_id and section_id not in best:
                best[section_id] = 1.0 - float(distance) / 2.0
        return [(self.by_id[sid], round(score, 4)) for sid, score in list(best.items())[:limit]]


help_index = HelpIndex()
