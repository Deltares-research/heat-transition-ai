"""Base class for agents.

A subclass implements `_build_agents` — setting `self.responder` to the
pydantic-ai Agent it wants — and gets its settings from a ``config.json``
sitting next to that subclass's own module/package. The LLM client, tool
wiring and any retrieval belong to the subclass.

What this class owns beyond the config lookup is the conversation-memory
contract, because every agent would otherwise write it identically:
`respond` replays the history it is given into the run and hands the run's
new messages back for `src.context` to store. An agent that needs more than
a plain run — retrieving before the model, say — overrides `respond` and
calls `_response` to assemble the result.
"""

from __future__ import annotations

import inspect
import json
from abc import abstractmethod
from pathlib import Path
from typing import Any, Iterator

from pydantic_ai.messages import ToolCallPart, ToolReturnPart
from pydantic_ai.run import AgentRunResult

from src.agent.response import AgentResponse, Reference, TokenUsage, ToolCall
from src.paths import require_file

__all__ = ["BaseAgent"]


class BaseAgent:
    # The pydantic-ai Agent, built by the subclass in `_build_agents`.
    responder: Any

    def __init__(self) -> None:
        self.config: dict[str, Any] = self._load_config()
        self._build_agents()

    def _load_config(self) -> dict[str, Any]:
        config_dir = Path(inspect.getfile(type(self))).parent
        path = require_file(config_dir / "config.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    @abstractmethod
    def _build_agents(self) -> None:
        raise NotImplementedError

    def respond(self, prompt: str, history: list[Any] | None = None) -> AgentResponse:
        """Take a user prompt, return the agent's response.

        `history` is the earlier conversation to answer in light of, already
        windowed and trimmed by `src.context.ContextManager`. Omit it and the
        call is standalone, which is what the eval harness wants: one
        question, no neighbours.

        Passing it as `message_history` rather than pasting it into the prompt
        is what lets the model see its own earlier tool calls, so a follow-up
        builds on them instead of re-deriving the topic from prose.

        Agents hold no conversation state of their own — a single instance
        serves every user of the API — so memory arrives here or not at all.
        """
        result = self.responder.run_sync(prompt, message_history=history or None)
        return self._response(prompt, result)

    def _response(
        self,
        prompt: str,
        result: AgentRunResult,
        references: list[Reference] | None = None,
        messages: list[Any] | None = None,
    ) -> AgentResponse:
        """One run, packaged as an `AgentResponse`.

        `references` and `messages` default to what can be read off the run
        itself; an agent that retrieves before the model runs, or that pads
        the prompt, passes its own.
        """
        return AgentResponse(
            user_prompt=prompt,
            agent_response=result.output,
            references=self._references(result) if references is None else references,
            tool_calls=self._tool_calls(result),
            token_usage=[
                TokenUsage(
                    tokens_in=result.usage.input_tokens,
                    tokens_out=result.usage.output_tokens,
                )
            ],
            messages=result.new_messages() if messages is None else messages,
        )

    def _tool_returns(self, result: AgentRunResult) -> Iterator[ToolReturnPart]:
        """Every tool result in this run, in the order the model got them.

        `new_messages()`, not `all_messages()`: with a conversation replayed
        the latter also contains every earlier turn, and this answer would
        report the searches and sources of the whole chat as its own.
        """
        for message in result.new_messages():
            for part in getattr(message, "parts", []):
                if isinstance(part, ToolReturnPart):
                    yield part

    def _tool_calls(self, result: AgentRunResult) -> list[ToolCall]:
        """What the model called, paired with what came back."""
        results = {part.tool_call_id: part.content for part in self._tool_returns(result)}
        return [
            ToolCall(
                name=part.tool_name,
                arguments=part.args_as_dict(),
                result=results.get(part.tool_call_id),
            )
            for message in result.new_messages()
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolCallPart)
        ]

    def _references(self, result: AgentRunResult) -> list[Reference]:
        """One Reference per distinct chunk the model retrieved through a tool."""
        references: dict[str, Reference] = {}
        for part in self._tool_returns(result):
            rows = part.content if isinstance(part.content, list) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                chunk_id = row.get("chunk_id")
                if not chunk_id or chunk_id in references:
                    continue
                references[chunk_id] = Reference(
                    doc_id=row.get("doc_id", ""),
                    chunk_id=chunk_id,
                    title=row.get("doc_title"),
                    quote=row.get("text") or row.get("snippet"),
                )
        return list(references.values())

    @abstractmethod
    def _tools(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def _score(self) -> None:
        raise NotImplementedError
