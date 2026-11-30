"""Pydantic schema for what one agent call produces."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

__all__ = ["AgentResponse", "Reference", "TokenUsage", "ToolCall"]


class ToolCall(BaseModel):
    """One tool invocation the agent made while producing its response."""

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: Any = None


class TokenUsage(BaseModel):
    """Token accounting for a single underlying model call."""

    tokens_in: int
    tokens_out: int


class Reference(BaseModel):
    """One source chunk the agent drew on, traceable to its document.

    ``chunk_id`` follows the ``{doc_id}:{chunk_index}`` scheme from
    ``src.ingestion.chunks.chunk_id`` — doc_id alone is kept alongside it since
    it is what ``report_nodes`` (and its ``title``) key on.
    """

    doc_id: str
    chunk_id: str
    title: str | None = None
    quote: str | None = None


class AgentResponse(BaseModel):
    """Everything produced by one `BaseAgent.respond()` call."""

    user_prompt: str
    agent_response: str
    tool_calls: list[ToolCall] | None = Field(default_factory=list)
    reasoning_steps: list[str] | None = Field(default_factory=list)
    references: list[Reference] | None = Field(default_factory=list)
    token_usage: list[TokenUsage] | None = Field(default_factory=list)
    # Not set by `respond()` itself — filled in afterwards by
    # `src.agent.scoring.score()`, which judges this response's RAG quality
    # (faithfulness, answer/context relevancy) standalone, per question.
    scoring: str | None = None

    # Which conversation this answer belongs to. Set by the API, not by the
    # agent: the agent is handed history and never learns whose it is.
    session_id: str | None = None

    # The provider-native messages this run produced (pydantic-ai
    # `ModelMessage`s), for `src.context` to append to the stored thread.
    # Carried out of the agent rather than reconstructed, so tool calls and
    # their results replay losslessly on the next turn.
    #
    # `Any` keeps this schema free of the LLM library, and `exclude=True`
    # keeps the payload out of the HTTP response — it is plumbing between the
    # agent and the context manager, and it contains every retrieved passage
    # verbatim, which is not something to ship to a browser each turn.
    messages: Any = Field(default=None, exclude=True, repr=False)
