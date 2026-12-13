"""Opt-in, provider-independent context budgeting for text conversations."""
from dataclasses import dataclass
from enum import Enum
from typing import Optional
from .conversation import validate_messages
from .types import AIError


class _Limit(Enum):
    CONFIGURED = 1


USE_CONFIGURED_LIMIT = _Limit.CONFIGURED


class ContextTrimWarning(UserWarning):
    """A configured context budget omitted older complete conversation turns."""


def validate_limit(limit):
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise AIError("Context limit must be a positive integer or None (disabled).", "configuration")
    return limit


def validate_limits(limits):
    if not isinstance(limits, dict):
        raise AIError("Context limits must map profiles to model limits.", "configuration")
    for profile, models in limits.items():
        if not isinstance(profile, str) or not profile.strip() or not isinstance(models, dict):
            raise AIError("Invalid context-limit profile.", "configuration")
        for model, limit in models.items():
            if not isinstance(model, str) or not model.strip() or limit is None:
                raise AIError("Invalid context-limit model.", "configuration")
            validate_limit(limit)


def configured_limit(prefs, profile, model):
    return prefs.get("context_limits", {}).get(profile, {}).get(model)


@dataclass(frozen=True)
class ContextReport:
    context_limit: Optional[int]
    original_input_tokens: int
    estimated_input_tokens: int
    reserved_output_tokens: int
    removed_turns: int

    @property
    def utilization(self):
        if self.context_limit is None:
            return None
        return (self.estimated_input_tokens + self.reserved_output_tokens) / self.context_limit

    def summary(self):
        if self.context_limit is None:
            return "Estimated input: %s tokens (no context limit configured)." % self.estimated_input_tokens
        return ("Estimated context: %s/%s tokens (%.1f%%, including %s reserved output); "
                "%s older complete turn(s) omitted from request; saved history unchanged."
                % (self.estimated_input_tokens + self.reserved_output_tokens, self.context_limit,
                   self.utilization * 100, self.reserved_output_tokens, self.removed_turns))


@dataclass(frozen=True)
class ContextPlan:
    messages: list
    report: ContextReport


def _message_tokens(message):
    # A deliberately cautious heuristic, not a provider tokenizer. Six tokens
    # per message and three per request approximate role/framing overhead.
    try:
        size = len(message["content"].encode("utf-8"))
    except UnicodeError as exc:
        raise AIError("Context contains invalid Unicode text.", "configuration") from exc
    return (size + 2) // 3 + 6


def plan_context(messages, max_tokens, limit=None):
    """Return a new request and estimates; never modify the caller's history.

    Messages may start with one system message and must end with a user message.
    The estimate (UTF-8 bytes / 3 plus framing overhead) is not a hard provider
    token count. Configure a lower budget when extra safety margin is needed.
    """
    validate_limit(limit)
    if type(max_tokens) is not int or max_tokens <= 0:
        raise AIError("Maximum output tokens must be a positive integer.", "configuration")
    if not isinstance(messages, list):
        raise AIError("Messages must be a list.", "configuration")
    prefix = []
    if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
        if not isinstance(messages[0].get("content"), str):
            raise AIError("System instructions must be text.", "configuration")
        prefix = [{"role": "system", "content": messages[0]["content"]}]
    history = validate_messages(messages[len(prefix):])
    if not history or history[-1]["role"] != "user":
        raise AIError("Conversation must end with a user message.", "configuration")
    costs = [_message_tokens(message) for message in history]
    fixed = 3 + sum(_message_tokens(message) for message in prefix)
    original = fixed + sum(costs)
    remaining, start = original, 0
    if limit is not None:
        mandatory = fixed + costs[-1] + max_tokens
        if mandatory > limit:
            raise AIError("Context overflow: system instructions, latest user message and reserved output "
                          "need an estimated %s tokens; limit is %s. Reduce input/output or increase the configured limit."
                          % (mandatory, limit), "context_overflow")
        while remaining + max_tokens > limit:
            remaining -= costs[start] + costs[start + 1]
            start += 2
    return ContextPlan(prefix + history[start:], ContextReport(limit, original, remaining, max_tokens, start // 2))
