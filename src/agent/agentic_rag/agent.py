from __future__ import annotations
import dataclasses
import os
from pathlib import Path
from typing import Any, Callable, Iterator
from dotenv import load_dotenv
from pydantic_ai import Agent
from pydantic_ai.messages import ToolCallPart, ToolReturnPart
from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import RunContext, Tool, ToolDefinition

from src.agent.base import BaseAgent
from src.agent.response import AgentResponse, Reference, TokenUsage, ToolCall
from src.llm import BUILDER_REGISTRY
from src.db import DBClient
from src.embedding import Embedder
from src.tools import EMBEDDING_TOOLS

# The one tool this agent gets: semantic search over programme chunks.
RETRIEVAL_TOOL = "semantic_search"


load_dotenv(Path(__file__).parents[3] / "secrets/azure_llm.env")

# Interface language: the language the user writes in and gets answered in.
# Read straight from the environment — importing anything under `src.agent`
# runs `src/agent/__init__.py`, which loads the repo-root `.env`, so a real
# env var (Azure app setting, CI) still wins over the file.
LANGUAGE_ENV_VAR = "LANGUAGE"

# Codes match `chunk_nodes.language`, i.e. the renderings the corpus is
# ingested in (see src/ingestion/documents.py).
LANGUAGE_NAMES = {"nl": "Dutch", "en": "English"}


def _language_instructions() -> str:
    """The language section appended to the responder's system instructions.

    Pins both sides of the exchange: the question arrives in this language and
    the answer goes back in it, regardless of the passages' own language.
    """
    code = os.environ.get(LANGUAGE_ENV_VAR, "").strip().lower()
    if not code:
        raise RuntimeError(
            f"No language selected: set {LANGUAGE_ENV_VAR} in .env (or in the "
            f"environment) to one of {sorted(LANGUAGE_NAMES)}."
        )
    try:
        name = LANGUAGE_NAMES[code]
    except KeyError:
        raise ValueError(
            f"Unsupported {LANGUAGE_ENV_VAR}={code!r}. "
            f"Available: {sorted(LANGUAGE_NAMES)}"
        ) from None

    return (
        "\n\nLanguage:\n"
        f"- The passages are always in Dutch. The user writes in {name}: "
        f"answer in {name}.\n"
        "- Answering in English, translate the Dutch domain terms (buurt -> "
        "neighbourhood, wijk -> district, gemeente -> municipality). Answering "
        "in Dutch, keep them in Dutch and never mix English words into Dutch "
        "prose.\n"
        "- Verbatim quotes stay in Dutch either way."
    )


def _search_budget(max_calls: int) -> Callable:
    """A ``prepare`` hook offering the search tool at most ``max_calls`` times.

    ``Agent`` is a ReAct loop: left alone it keeps searching, refining its own
    query, until it decides it has enough — six rounds on a broad question.
    Returning None drops the tool from the schema for the remaining steps, so
    the model answers from what it already retrieved.

    Withdrawing the tool rather than capping with ``UsageLimits`` is what keeps
    this graceful: ``tool_calls_limit`` raises UsageLimitExceeded and loses the
    whole run, while a tool no longer on offer just ends the loop. Either way
    retrieval stays optional, so a greeting still costs zero searches.

    ``max_calls <= 0`` leaves the loop uncapped.
    """

    async def prepare(ctx: RunContext, tool_def: ToolDefinition) -> ToolDefinition | None:
        if max_calls <= 0:
            return tool_def
        used = sum(
            1
            for message in ctx.messages
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolCallPart) and part.tool_name == tool_def.name
        )
        return None if used >= max_calls else tool_def

    return prepare


def _search_instructions(max_calls: int) -> str:
    """The search-budget section appended to the responder's instructions.

    The budget is enforced by ``_search_budget`` whatever the model does, but
    saying it out loud changes behaviour: told it has one search, the model
    writes a broader query than it would as an opening move.
    """
    if max_calls <= 0:
        return ""
    if max_calls == 1:
        return (
            "\n\nSearch budget:\n"
            "- You get ONE search for this question. There is no second "
            "attempt, so make the query broad enough to cover what is asked "
            "rather than probing one narrow aspect of it."
        )
    return (
        "\n\nSearch budget:\n"
        f"- You get at most {max_calls} searches for this question. Spend the "
        "first on a broad query, and use the rest only to fill gaps the "
        "earlier results left open."
    )


def _context_block(chunks: list[dict[str, Any]]) -> str:
    if not chunks:
        return "(no passages were retrieved for this question)"
    blocks = []
    for chunk in chunks:
        heading = f" - {chunk['heading_path']}" if chunk.get("heading_path") else ""
        blocks.append(f"[{chunk['doc_id']}] {chunk['doc_title']}{heading}\n{chunk['text']}")
    return "\n\n".join(blocks)


class AgenticRAGAgent(BaseAgent):
    """Agentic RAG: the model searches the corpus itself.

    It gets one tool — semantic search over programme chunks — and decides
    when to call it, how to phrase the query and which municipality to narrow
    to. Nothing is retrieved before the model runs, so what ends up in
    `references` is whatever it actually looked at.
    """

    def _build_agents(self) -> None:
        self.db = DBClient(readonly=True)
        self.embedder = Embedder()

        responder = self.config["responder"]
        self.responder = Agent(
            model=BUILDER_REGISTRY[responder["provider"]](responder["model"]),
            instructions=(
                responder["system_instructions"]
                + _search_instructions(responder["max_tool_calls"])
                + _language_instructions()
            ),
            tools=self._tools(),
        )

    def _tools(self) -> list[Callable[..., list[dict[str, Any]]]]:
        """The retrieval tool, bound to this agent's db and embedder.

        `limit` is dropped from the tool's params but kept in its defaults:
        `bind` builds the signature the model sees from `params` and merges
        `defaults` into every call regardless, so K reaches the query while
        staying out of the schema — breadth is ours to set, not the model's.
        `language` is pinned the same way, since retrieval is Dutch-only.

        `dataclasses.replace` rather than mutation: EMBEDDING_TOOLS is a
        module-level registry shared with the MCP server.
        """
        tool = EMBEDDING_TOOLS["semantic_search"]
        tool = dataclasses.replace(
            tool,
            params=[
                param for param in tool.params
                if param not in ("limit", "gemeente")
            ],
            defaults={
                **tool.defaults,
                "limit": self.config["responder"]["K"],
                "language": "nl",
                # TEMPORARY: chunk_gemeente_edges is empty, so no chunk is
                # linked to a municipality and any real gemeente value matches
                # nothing. Leaving it in the schema just invites the model to
                # filter itself down to zero rows whenever a question names a
                # municipality. Restore it once ingestion links chunks.
                "gemeente": "%",
            },
        )
        return [
            Tool(
                tool.bind(self.db, self.embedder),
                name=tool.name,
                description=tool.description,
                prepare=_search_budget(self.config["responder"]["max_tool_calls"]),
            )
        ]

    def _tool_returns(self, result: AgentRunResult) -> Iterator[ToolReturnPart]:
        """Every tool result in the run, in the order the model got them."""
        for message in result.all_messages():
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
            for message in result.all_messages()
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolCallPart)
        ]

    def _references(self, result: AgentRunResult) -> list[Reference]:
        """One Reference per distinct chunk the model actually retrieved."""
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

    def respond(self, prompt: str) -> AgentResponse:

        # No pre-retrieval: the prompt goes to the model as the user wrote it,
        # and the model reaches for the search tool if it needs passages.
        # The search budget is enforced by the tool's `prepare` hook, so the
        # loop ends by the tool going away rather than by an exception.
        response = self.responder.run_sync(prompt)

        return AgentResponse(
            user_prompt=prompt,
            agent_response=response.output,
            references=self._references(response),
            tool_calls=self._tool_calls(response),
            token_usage=[
                TokenUsage(
                    tokens_in=response.usage.input_tokens,
                    tokens_out=response.usage.output_tokens,
                ),
            ],
        )


if __name__ == "__main__":

    agent = AgenticRAGAgent()

    response = agent.respond(
        "Zwolle wil buurt voor buurt van het aardgas af. Welke wijken zijn als "
        "eerste aan de beurt voor een warmteplan, en wat bepaalt die volgorde?"
    )

    print("Answer:", response.agent_response)
    print()
    for reference in response.references:
        print(f"  [{reference.doc_id}] {reference.chunk_id} - {reference.title}")
