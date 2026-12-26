"""설정을 한 곳에 모은다. 기본 모델과 한도는 서버에서, 실제 모델 선택은 요청별로 관리한다."""

from __future__ import annotations

import os
from pathlib import Path

from contextvars import ContextVar
from types import SimpleNamespace
from threading import RLock

# No credentials are loaded from disk or process environment.
active_tab = ContextVar("active_tab", default=None)

BASE_DIR = Path(__file__).resolve().parent.parent


DEFAULT_MODEL = "gpt-4o-mini"


def _configured_model(name: str) -> str:
    # 이전 설정에 남아 있는 모델과 그 날짜별 버전이 서버 지정 모델로 다시 노출되지 않게 한다.
    model = os.getenv(name, "").strip()
    if model.lower().startswith(("gpt-6.1-terra", "claude-haiku-5-5")):
        return ""
    return model


# 입력 크기 제한. 요청 모델(schemas.py)과 화면이 같은 값을 쓴다.
MAX_TEXT_CHARS = 2000
MAX_FACTS_CHARS = 1000
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_BATCH_ITEMS = 20
# 챗봇: 질문 하나의 길이, 한 번에 보내는 대화 길이(질문·답을 합친 수), 답 하나의 길이
MAX_QUESTION_CHARS = 500
MAX_CHAT_MESSAGES = 30
MAX_CHAT_ANSWER_CHARS = 6000


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _float_or_none(name: str) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


class Settings:
    def __init__(self) -> None:
        self._standalone = SimpleNamespace(openai_api_key="", anthropic_api_key="", client=None, client_lock=RLock())
        self.llm_mode_setting = os.getenv("LLM_MODE", "real").strip().lower()

        self.text_model = _configured_model("TEXT_MODEL") or DEFAULT_MODEL
        self.vision_model = _configured_model("VISION_MODEL")
        # small은 "무엇에 대한 글인지"는 잘 잡았지만 "어떤 식으로 과장했는지"를 못 가려,
        # 예시와 다른 말로 쓴 문구에서 정답 조항을 자주 놓쳤다. 그래서 large를 쓴다.
        # 단가는 small의 6.5배(1M 토큰당 0.13달러)지만 검색에 보내는 글이 짧아,
        # 서너 문장짜리 문구는 0.1원이 안 되고 2,000자를 다 채워도 1원이 안 된다.
        self.embedding_model = (
            os.getenv("EMBEDDING_MODEL", "").strip() or "text-embedding-3-large"
        )
        self.temperature = _float_or_none("TEMPERATURE")

        self.prompt_version = os.getenv("PROMPT_VERSION", "").strip() or "v7"
        # 상품 종류를 가려내는 프롬프트는 점검 프롬프트와 따로 버전을 매긴다.
        self.classify_prompt_version = os.getenv("CLASSIFY_PROMPT_VERSION", "").strip() or "v4"
        # 챗봇 프롬프트도 따로 버전을 매긴다.
        self.chat_prompt_version = os.getenv("CHAT_PROMPT_VERSION", "").strip() or "v5"
        # 상품 이름이 법령·고시의 품목 표에 있으면 그 종류로 정한다(app/products.py).
        # off로 두면 AI의 답만 쓴다. 표의 효과를 잴 때(eval.classify_check --no-table)만 끈다.
        self.product_table = os.getenv("PRODUCT_TABLE", "").strip().lower() != "off"
        # 품목 표에서 찾은 이름이 문구에는 어떻게 적혀 있는지(앞뒤 말)도 본다. AI가 이름을 줄여 읽어
        # 장난감·케이스가 그 품목으로 잡히는 것을 막는다. 효과를 잴 때(--no-context)만 끈다.
        self.product_context = os.getenv("PRODUCT_CONTEXT", "").strip().lower() != "off"
        self.top_k = _int("TOP_K", 8)
        self.daily_limit = _int("DAILY_LIMIT", 100)
        self.cloud_daily_units = _int("BARUN_CLOUD_DAILY_UNITS", 32_000_000)
        self.cloud_tab_units = _int("BARUN_CLOUD_TAB_UNITS", 16_000_000)

        self.guidelines_path = BASE_DIR / "data" / "guidelines" / "guidelines.md"
        self.laws_path = BASE_DIR / "data" / "laws" / "laws.json"
        self.products_path = BASE_DIR / "data" / "products" / "product_types.json"
        self.prompts_dir = BASE_DIR / "app" / "prompts"
        self.static_dir = BASE_DIR / "app" / "static"

    @property
    def tab(self):
        return active_tab.get() or self._standalone

    @property
    def openai_api_key(self):
        return self.tab.openai_api_key

    @openai_api_key.setter
    def openai_api_key(self, value):
        self.tab.openai_api_key = value

    @property
    def anthropic_api_key(self):
        return self.tab.anthropic_api_key

    @anthropic_api_key.setter
    def anthropic_api_key(self, value):
        self.tab.anthropic_api_key = value

    @property
    def mode(self) -> str:
        """real은 선택한 서비스의 API를 호출하며, mock은 비용 없이 화면만 확인한다."""
        if self.llm_mode_setting in ("mock", "real"):
            return self.llm_mode_setting
        return "real" if self.openai_api_key or self.anthropic_api_key else "mock"

    @property
    def index_mode(self) -> str:
        """로컬 검색과 외부 임베딩의 색인을 구분해 서로 덮어쓰지 않는다."""
        if self.mode == "mock":
            return "mock"
        return "real" if self.openai_api_key else "local"

    @property
    def configured_providers(self) -> list[str]:
        keys = {"OpenAI": self.openai_api_key, "Anthropic": self.anthropic_api_key}
        return [name for name, key in keys.items() if key]

    @property
    def tab(self):
        return active_tab.get() or self._standalone

    @property
    def openai_api_key(self):
        return self.tab.openai_api_key

    @openai_api_key.setter
    def openai_api_key(self, value):
        self.tab.openai_api_key = value

    @property
    def anthropic_api_key(self):
        return self.tab.anthropic_api_key

    @anthropic_api_key.setter
    def anthropic_api_key(self, value):
        self.tab.anthropic_api_key = value

    @property
    def model_label(self) -> str:
        """화면과 기록에 적는 모델 이름. 가짜 응답 모드의 결과가 실제 모델의 결과로 읽히지 않게 한다."""
        return self.text_model if self.mode == "real" else "가짜 응답"


settings = Settings()
