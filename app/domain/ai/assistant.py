"""The AI operations the backend proxies to AI-service (design B.5, E.3).

The backend authenticates the user, resolves the tenant and membership,
checks the permission and then asks AI-service on that user's behalf. The
actor below is everything AI-service learns about the caller; it travels only
in the signed context, never in a request body.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from app.domain.client_safe import ClientSafeError


@dataclass(frozen=True, slots=True)
class AIActor:
    tenant_id: str
    user_id: str
    membership_id: str
    role: str
    permission: str  # the one permission checked for this operation (E.6)
    correlation_id: str


@dataclass(frozen=True, slots=True)
class ChatAnswer:
    """The answer text only. The AI service may still report the passages it
    retrieved; they are never read here, so they can never be returned (G-18)."""

    answer: str


# The reply when the course material doesn't cover a question, or when a
# tutor answer can't be trusted to cite its sources. Fixed, never generated.
# It is the same text the AI service gives, so a student sees one message.
NOT_COVERED_ANSWER = (
    "Your course materials don't cover this yet, so I can't answer it from them. "
    "Try rephrasing, or ask your lecturer to upload material on this topic."
)


@dataclass(frozen=True, slots=True)
class TutorCitation:
    """A passage a tutor answer cites as [number]. The source and title are the
    backend's own records of the document, the pages and the excerpt are the
    cited passage's own: nothing here is the model's."""

    number: int
    source_id: str
    asset_id: str
    title: str
    page_start: int | None
    page_end: int | None
    excerpt: str


@dataclass(frozen=True, slots=True)
class TutorAnswer:
    """One tutor turn. ``grounded`` False means NOT_COVERED_ANSWER with no
    citations. Nothing of it is kept by the backend."""

    answer: str
    grounded: bool
    citations: tuple[TutorCitation, ...] = ()


@dataclass(frozen=True, slots=True)
class Explanation:
    explanation: str


QUESTION_TYPES = frozenset({"mcq", "true_false"})
DIFFICULTIES = frozenset({"easy", "medium", "hard"})
MAX_GENERATED_TEXT = 4000


@dataclass(frozen=True, slots=True)
class GeneratedOption:
    text: str
    is_correct: bool


@dataclass(frozen=True, slots=True)
class GeneratedQuestion:
    """A question proposed by AI-service in the shape of CreateQuestionRequest
    (M5 design §3). Never saved here: the lecturer reviews it and creates it
    through the assessment API."""

    question_type: str
    prompt: str
    options: tuple[GeneratedOption, ...]
    explanation: str | None
    difficulty: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "question_type": self.question_type,
            "prompt": self.prompt,
            "options": [{"text": o.text, "is_correct": o.is_correct} for o in self.options],
            "explanation": self.explanation,
            "difficulty": self.difficulty,
        }


def _text(value: object, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_GENERATED_TEXT:
        raise ClientSafeError("text must be a non-empty string")
    return value


def parse_generated_question(item: object) -> GeneratedQuestion | None:
    """The backend's own check of one AI item: the backend question rules
    (known type and difficulty, at least two distinct options, exactly one
    correct; true_false is exactly True/False). None when the item fails."""
    try:
        if not isinstance(item, dict):
            raise ClientSafeError("not an object")
        question_type, difficulty = item.get("question_type"), item.get("difficulty")
        if question_type not in QUESTION_TYPES or difficulty not in DIFFICULTIES:
            raise ClientSafeError("unknown type or difficulty")
        raw_options = item.get("options")
        if not isinstance(raw_options, list):
            raise ClientSafeError("options must be a list")
        options = []
        for raw in raw_options:
            if not isinstance(raw, dict) or not isinstance(raw.get("is_correct"), bool):
                raise ClientSafeError("bad option")
            options.append(GeneratedOption(text=_text(raw.get("text")) or "", is_correct=raw["is_correct"]))
        if len(options) < 2 or sum(o.is_correct for o in options) != 1:
            raise ClientSafeError("needs two or more options and exactly one correct")
        if len({o.text.strip().lower() for o in options}) != len(options):
            raise ClientSafeError("options must be distinct")
        if question_type == "true_false" and sorted(o.text for o in options) != ["False", "True"]:
            raise ClientSafeError("true_false options are True and False")
        return GeneratedQuestion(
            question_type=str(question_type),
            prompt=_text(item.get("prompt")) or "",
            options=tuple(options),
            explanation=_text(item.get("explanation"), optional=True),
            difficulty=str(difficulty),
        )
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class GeneratedQuestions:
    questions: list[GeneratedQuestion]
    discarded: int


MAX_MEMORY_TOPIC = 255


@dataclass(frozen=True, slots=True)
class MemoryItem:
    topic: str
    mastery_score: float
    attempts: int


@dataclass(frozen=True, slots=True)
class MemoryObservation:
    """One graded outcome for the learner's memory of a topic (M5 ruling R3)."""

    topic: str
    correct: bool


class AIAssistantError(Exception):
    """AI-service did not produce a usable answer. ``unavailable`` marks a
    failure to reach it (503) as opposed to a bad or refused exchange (502)."""

    def __init__(self, message: str, *, error_code: str, unavailable: bool = False) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.unavailable = unavailable


class AIAssistantGateway(ABC):
    @abstractmethod
    async def chat(self, actor: AIActor, message: str) -> ChatAnswer: ...

    @abstractmethod
    async def tutor_turn(self, actor: AIActor, message: str) -> TutorAnswer:
        """One question, answered on its own: no earlier turn is sent and
        nothing is stored (R1)."""

    @abstractmethod
    async def explain(self, actor: AIActor, subject: str) -> Explanation: ...

    @abstractmethod
    async def query_memory(self, actor: AIActor, topics: list[str] | None = None) -> list[MemoryItem]: ...

    @abstractmethod
    async def record_memory(self, actor: AIActor, observations: list[MemoryObservation]) -> list[MemoryItem]: ...

    @abstractmethod
    async def generate_questions(
        self, actor: AIActor, topic: str, count: int, difficulty: str, question_type: str
    ) -> GeneratedQuestions: ...
