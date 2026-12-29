"""Per-request LLM token usage, collected through a context variable.

A request wraps its agent run in ``with collect_usage() as usage``; every
provider call that reports usage adds to it. Outside a collector, recording
is a no-op. Nothing here may raise into the request path.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0
    calls: int = 0  # provider calls that reported usage

    def add(self, prompt_tokens: int, completion_tokens: int, cached_prompt_tokens: int = 0) -> None:
        self.prompt_tokens += max(int(prompt_tokens or 0), 0)
        self.completion_tokens += max(int(completion_tokens or 0), 0)
        self.cached_prompt_tokens += max(int(cached_prompt_tokens or 0), 0)
        self.calls += 1

    def as_dict(self) -> dict[str, int] | None:
        """None when no provider reported usage — the caller keeps its old shape."""
        if not self.calls:
            return None
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "llm_calls": self.calls,
        }


_current: ContextVar[Usage | None] = ContextVar("llm_usage", default=None)


@contextmanager
def collect_usage() -> Iterator[Usage]:
    usage = Usage()
    token = _current.set(usage)
    try:
        yield usage
    finally:
        _current.reset(token)


def record_usage(prompt_tokens: int, completion_tokens: int, cached_prompt_tokens: int = 0) -> None:
    usage = _current.get()
    if usage is not None:
        usage.add(prompt_tokens, completion_tokens, cached_prompt_tokens)


def usage_from_openai(u: Any) -> dict[str, int] | None:
    """Map an OpenAI-style usage object; None when absent or unreadable."""
    try:
        if u is None or getattr(u, "prompt_tokens", None) is None:
            return None
        details = getattr(u, "prompt_tokens_details", None)
        return {
            "prompt_tokens": int(u.prompt_tokens or 0),
            "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
            "cached_prompt_tokens": int(getattr(details, "cached_tokens", 0) or 0),
        }
    except Exception:  # noqa: BLE001 — accounting never breaks the call
        return None


def usage_from_anthropic(u: Any) -> dict[str, int] | None:
    try:
        if u is None or getattr(u, "input_tokens", None) is None:
            return None
        return {
            "prompt_tokens": int(u.input_tokens or 0),
            "completion_tokens": int(getattr(u, "output_tokens", 0) or 0),
            "cached_prompt_tokens": int(getattr(u, "cache_read_input_tokens", 0) or 0),
        }
    except Exception:  # noqa: BLE001
        return None
