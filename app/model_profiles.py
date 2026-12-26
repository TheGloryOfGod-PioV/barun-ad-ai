"""서버가 허용한 모델, 지시문, 추론 수준과 출력 토큰 한도."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, computed_field

from app.ad_quality import review_instruction
from app.config import DEFAULT_MODEL, settings


BUILTIN_ID = "builtin"


def provider_for(model: str) -> str:
    if model == BUILTIN_ID:
        return "Builtin"
    if model.startswith("ollama:"):
        return "Ollama"
    return "Anthropic" if model.startswith("claude-") else "OpenAI"


_REVIEW_DEFAULT = "상품 정보는 대조 자료다. 상품 정보에만 있는 조건을 광고에 표시했다고 보지 않는다."
_COPY_DEFAULTS = {
    "creative": "확인된 장점이 기억에 남게 한다. 실제 사용자의 행동이나 감각으로 보여 주되 기능과 효과는 자료의 범위 안에 둔다.",
    "factual": "사는 사람에게 말을 걸듯, 확인된 특징이 내게 왜 좋은지 한 문장으로 전한다.",
    "numeric": "관련 숫자를 고객이 누릴 수 있는 장면이나 이점과 한 호흡에 잇는다. 수치·단위만 나열하지 않는다.",
}

# 설정에서 실제로 바꾼 부분만 받는다. 프로필과 프롬프트 파일은 요청 간 공유하므로 변경하지 않는다.
InstructionText = Annotated[str, StringConstraints(
    strip_whitespace=True, max_length=1000, pattern=r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]*$",
)]


class PromptEdits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    review: InstructionText = ""
    creative: InstructionText = ""
    factual: InstructionText = ""
    numeric: InstructionText = ""
    common: InstructionText = ""

    @property
    def changed(self) -> bool:
        return any((self.review, self.creative, self.factual, self.numeric, self.common))


# 빈 선택은 제공사의 기본값이다. 기본값은 각 API의 요청에서 필드를 생략한다.
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_DEFAULT_TOKENS = 8192
_TOKEN_CHOICES = (1024, 2048, 4096, 8192, 16384, 32768, 65536, 128000)
_OUTPUT_LIMITS = {
    "gpt-4o-mini": 16384, "gpt-6-luna": 128000, "gpt-6.2-sol": 128000,
    "claude-sonnet-5-6": 128000, "claude-opus-5-6": 128000,
}


class Profile(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    effort_levels: tuple[str, ...] = ()
    vision: bool | None = None
    review: str = _REVIEW_DEFAULT
    creative: str = _COPY_DEFAULTS["creative"]
    factual: str = _COPY_DEFAULTS["factual"]
    numeric: str = _COPY_DEFAULTS["numeric"]
    common: str = (
        "세 문구 모두 확인된 장점을 살린 광고입니다. 강조하는 부분만 다릅니다. "
        "비교와 순위 표현은 빼고, 근거가 없는 숫자는 쓰지 않습니다."
    )

    @property
    def dedicated(self) -> bool:
        return self.id == "gpt-4o-mini"

    @computed_field
    @property
    def tag(self) -> str:
        return "전용 지침" if self.dedicated else "공통 지침"

    @computed_field
    @property
    def provider(self) -> str:
        return provider_for(self.id)

    @computed_field
    @property
    def token_limits(self) -> tuple[int, ...]:
        if self.id == BUILTIN_ID or self.provider == "Ollama":
            return ()
        maximum = _OUTPUT_LIMITS.get(self.id, 8192)
        return tuple(limit for limit in _TOKEN_CHOICES if limit <= maximum)

    @computed_field
    @property
    def default_output_tokens(self) -> int:
        # 0은 앱에서 출력 상한을 지정하지 않는다는 의미다. Claude는 max_tokens가 필수다.
        return CLAUDE_DEFAULT_TOKENS if self.provider == "Anthropic" else 0

    def review_prompt(self, base: str, edits: PromptEdits = PromptEdits()) -> str:
        point = edits.review or self.review
        extra = point + "\n" if self.dedicated else ""
        comparison = _REVIEW_DEFAULT if self.dedicated else point
        return (
            f"{base.rstrip()}\n\n# 점검할 때 유의할 점\n{extra}"
            f"조항의 판단 기준과 예외를 지킨다. {comparison} "
            "비교·순위 표현을 점검하되 고치는 방법으로 다른 상품과의 비교를 권하지 않는다."
        )

    def copy_prompt(self, base: str, edits: PromptEdits = PromptEdits()) -> str:
        prompt = base.rstrip()
        replacements = {}
        extra = []
        for name, original in _COPY_DEFAULTS.items():
            value = getattr(edits, name)
            if value and original in prompt:
                replacements[original] = value
            elif value or self.dedicated:
                extra.append(f"{name} — {value or getattr(self, name)}")
        if replacements:
            # 본문에서 발췌한 부분만 한 번에 치환한다. 사용자가 쓴 내용은 다시 치환하지 않는다.
            pattern = "|".join(re.escape(key) for key in replacements)
            prompt = re.sub(pattern, lambda match: replacements[match[0]], prompt)
        if extra:
            prompt += "\n\n# 문구별 작성 요령\n" + "\n".join(extra)
        if edits.common:
            prompt += "\n\n# 카피 공통 지침\n" + edits.common
        return f"{prompt}\n\n# 최종 검토\n{review_instruction()}"


_BUILTIN = Profile(id=BUILTIN_ID, name="No AI")


_PROFILES = (
    Profile(
        id=DEFAULT_MODEL, name="GPT-4o mini",
        review="광고에 실제로 쓴 주장만 본다. 단위 환산과 누적·단독 기준을 확인하고 문제 구절은 광고에서만 그대로 옮긴다.",
        creative="무슨 제품인지, 어떤 점이 좋은지 먼저 잡고 고객이 해 보고 싶은 행동을 짧게 쓴다.",
        factual="확인된 특징 하나를 골라 고객이 어떻게 누리는지 쉬운 한 문장으로 전한다.",
        numeric="숫자와 단위를 옮긴 뒤 그 값이 반가운 이유를 짧게 잇는다. 관련 수치가 없으면 비운다.",
    ),
    Profile(
        id="gpt-6-luna", name="GPT-6 Luna",
        effort_levels=("none", *_EFFORTS),
    ),
    Profile(
        id="gpt-6.2-sol", name="GPT-6.2 Sol",
        effort_levels=_EFFORTS,
    ),
    Profile(
        id="claude-sonnet-5-6", name="Claude Sonnet 5.6",
        effort_levels=_EFFORTS,
    ),
    Profile(
        id="claude-opus-5-6", name="Claude Opus 5.6",
        effort_levels=_EFFORTS,
    ),
)


def available_profiles() -> tuple[Profile, ...]:
    # 별도 서버 모델도 공통 지침을 사용한다.
    if any(p.id == settings.text_model for p in _PROFILES):
        return _PROFILES
    return (*_PROFILES, Profile(id=settings.text_model, name=settings.text_model))


@dataclass(frozen=True)
class Models:
    review: Profile
    writer: Profile
    review_effort: str = ""
    rewrite_effort: str = ""
    review_max_tokens: int = 0
    rewrite_max_tokens: int = 0
    instructions: PromptEdits = PromptEdits()

    @property
    def local(self) -> bool:
        return self.review.provider == "Ollama"

    @property
    def builtin(self) -> bool:
        return self.review.id == BUILTIN_ID

    @property
    def cloud(self) -> bool:
        return not self.local and not self.builtin

    @classmethod
    def select(
        cls, model: str = "", rewrite_model: str = "", *,
        review_effort: str = "", rewrite_effort: str = "",
        review_max_tokens: int = 0, rewrite_max_tokens: int = 0,
        profiles: list[Profile] | None = None, instructions: PromptEdits = PromptEdits(),
    ) -> Models:
        if BUILTIN_ID in (model or settings.text_model, rewrite_model):
            if (model or settings.text_model) != BUILTIN_ID or rewrite_model not in ("", BUILTIN_ID):
                raise ValueError("No AI와 AI 모델은 함께 사용할 수 없습니다.")
            profiles = [_BUILTIN]
        allowed = {p.id: p for p in (available_profiles() if profiles is None else profiles)}
        review = allowed[model or settings.text_model]
        writer = allowed[rewrite_model] if rewrite_model else review
        # 이전 화면이나 API 클라이언트가 보낸 로컬 한도는 무시한다.
        if review.provider == "Ollama":
            review_max_tokens = 0
        if writer.provider == "Ollama":
            rewrite_max_tokens = 0
        for role, profile, effort, limit in (
            ("문구 점검", review, review_effort, review_max_tokens),
            ("카피 작성", writer, rewrite_effort, rewrite_max_tokens),
        ):
            if effort and effort not in profile.effort_levels:
                raise ValueError(f"{role} 모델에서 지원하지 않는 추론 수준입니다. 설정에서 다시 선택해 주세요.")
            if limit and limit not in profile.token_limits:
                raise ValueError(f"{role} 모델에서 지원하지 않는 출력 토큰 한도입니다. 설정에서 다시 선택해 주세요.")
        return cls(
            review, writer, review_effort, rewrite_effort, review_max_tokens, rewrite_max_tokens,
            PromptEdits() if review.id == BUILTIN_ID else instructions,
        )
