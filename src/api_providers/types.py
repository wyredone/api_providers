"""Toolkit-independent public data types."""
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple
from . import categories as _categories


class AIError(Exception):
    """Safe error message with a stable machine-readable category."""
    def __init__(self, message: str, category: str = "provider", status: Optional[int] = None):
        super().__init__(message)
        self.category = category
        self.status = status


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def category(self) -> str:
        """Main type: chat, image, video, tts, stt, music, embedding, rerank, moderation or other;
        see api_providers.categories."""
        return _categories.model_category(self.id, self.metadata)

    @property
    def types(self) -> Tuple[str, ...]:
        """Every type of this model, main type first (for example ("chat", "vision"))."""
        return _categories.model_types(self.id, self.metadata)

    @property
    def capabilities(self) -> Dict[str, Optional[bool]]:
        """tools, json, reasoning, vision, long_context: True, False or None when the provider gave no data."""
        return _categories.capabilities(self.id, self.metadata)

    @property
    def prices(self) -> Dict[str, Optional[float]]:
        """Provider prices: input/output dollars per million tokens, image dollars per image; None when not given."""
        return _categories.prices(self.metadata)

    @property
    def context_length(self) -> Optional[int]:
        """Context window in tokens when the provider lists it."""
        return _categories.context_length(self.metadata)

    @property
    def created(self) -> Optional[float]:
        """Unix time the model was published (Ollama: pulled) when the provider lists it."""
        return _categories.created(self.metadata)


@dataclass(frozen=True)
class AIResponse:
    text: str
    provider: str
    model: str
    usage: Dict[str, Any] = field(default_factory=dict)
    finish_reason: Optional[str] = None


@dataclass(frozen=True)
class StreamEvent:
    text: str = ""
    done: bool = False
    usage: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConnectionResult:
    ok: bool
    message: str
    latency_ms: float
