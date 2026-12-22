"""Token usage per agent run (C7, ADR-0018), collected from LangChain callbacks.

`with collect_usage(agent_name) as usage:` puts a callback handler in a context
variable that LangChain adds to every callback manager configured inside the block,
(nested blocks: only the innermost counts a call, so a sub-agent's tokens aren't
counted twice),
so every chat model call in the agent's subgraph reports to it, even when the caller
passes its own config. It does not replace the run's other callbacks (a LangSmith
tracer keeps working), unlike passing `callbacks=[...]` in a config would.

Anthropic's cache tokens: langchain-anthropic's `usage_metadata["input_tokens"]`
**includes** cache reads and writes; `input_token_details` has `cache_read`, and
cache writes either split by TTL (`ephemeral_5m_input_tokens`,
`ephemeral_1h_input_tokens`, with `cache_creation` zeroed) or unsplit
(`cache_creation`, counted here as 5-minute writes, the default TTL). Verified
against langchain-anthropic 1.7.6 (`_create_usage_metadata`).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tracers.context import register_configure_hook

from measured_evals import Usage

log = logging.getLogger("measured_ops.usage")

UNKNOWN_MODEL = "unknown"


def _int(d: Mapping[str, Any], key: str) -> int:
    value = d.get(key) or 0
    return int(value)


def usage_from_langchain(agent: str, model: str, usage_metadata: Mapping[str, Any]) -> Usage:
    """Convert one call's `AIMessage.usage_metadata` to a `Usage` (uncached input apart)."""
    details: Mapping[str, Any] = usage_metadata.get("input_token_details") or {}
    cache_read = _int(details, "cache_read")
    write_1h = _int(details, "ephemeral_1h_input_tokens")
    write_5m = _int(details, "ephemeral_5m_input_tokens") + _int(details, "cache_creation")
    total_in = _int(usage_metadata, "input_tokens")
    uncached = total_in - cache_read - write_5m - write_1h
    if uncached < 0:
        log.warning(
            "usage: %s on %s reported more cache tokens than input tokens; counting 0 uncached",
            agent,
            model,
        )
        uncached = 0
    return Usage(
        agent=agent,
        model=model,
        input_tokens=uncached,
        output_tokens=_int(usage_metadata, "output_tokens"),
        cache_read_tokens=cache_read,
        cache_write_5m_tokens=write_5m,
        cache_write_1h_tokens=write_1h,
    )


class UsageCollector(BaseCallbackHandler):
    """Collects usage for one agent run. Calls without a model name count as "unknown"
    (priced as unknown, never free); a call that reports no usage counts as one call on the
    "unknown" model with zero tokens."""

    run_inline = True  # record in the caller's thread; no executor hop

    def __init__(self, agent: str, record: Callable[[Usage], None] | None = None) -> None:
        super().__init__()
        self.agent = agent
        self._record = record
        self._lock = threading.Lock()
        self._models: dict[UUID, str] = {}
        self._calls: list[Usage] = []

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: UUID,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if _current.get() is not self:
            return  # an inner collect_usage block owns this call
        name = (metadata or {}).get("ls_model_name")
        if isinstance(name, str) and name:
            with self._lock:
                self._models[run_id] = name

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        if _current.get() is not self:
            return  # an inner collect_usage block owns this call
        with self._lock:
            fallback = self._models.pop(run_id, None)
        generation = (
            response.generations[0][0] if response.generations and response.generations[0] else None
        )
        message = generation.message if isinstance(generation, ChatGeneration) else None
        if not isinstance(message, AIMessage) or message.usage_metadata is None:
            # Still a call: counted on an "unknown" model, which no price table lists, so
            # a calls cap sees it and a cost cap fails closed (never free, ADR-0023).
            log.warning(
                "usage: a model call by %s reported no usage; counted as one unpriced call",
                self.agent,
            )
            self._add(Usage(agent=self.agent, model=UNKNOWN_MODEL, input_tokens=0, output_tokens=0))
            return
        model = (
            message.response_metadata.get("model_name")
            or (response.llm_output or {}).get("model_name")
            or fallback
            or UNKNOWN_MODEL
        )
        usage = usage_from_langchain(self.agent, str(model), dict(message.usage_metadata))
        self._add(usage)

    def _add(self, usage: Usage) -> None:
        with self._lock:
            self._calls.append(usage)
        if self._record is None:
            return
        try:
            self._record(usage)
        except Exception as exc:  # still counted in this pass; missing only if it is cut off
            log.error("usage: a call by %s was not recorded (%s)", self.agent, type(exc).__name__)

    def calls(self) -> list[Usage]:
        """One `Usage` per model call, in order. Not summed: some prices depend on each
        call's prompt length (Claude Haiku 5.5), so cost is computed per call."""
        with self._lock:
            return list(self._calls)


_current: ContextVar[UsageCollector | None] = ContextVar("measured_ops_usage", default=None)
register_configure_hook(_current, inheritable=True)  # once, at import


@contextmanager
def collect_usage(
    agent: str, record: Callable[[Usage], None] | None = None
) -> Iterator[UsageCollector]:
    """Count every chat model call made inside the block (and its tasks) for `agent`.
    `record` also gets each one as it ends, to keep it somewhere that outlives the block."""
    collector = UsageCollector(agent, record)
    token = _current.set(collector)
    try:
        yield collector
    finally:
        _current.reset(token)
