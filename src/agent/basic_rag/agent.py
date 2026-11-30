from __future__ import annotations
import dataclasses
import os
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
from pydantic_ai import Agent
from pydantic_ai.messages import UserPromptPart

from src.agent.base import BaseAgent
from src.agent.response import AgentResponse, Reference
from src.llm import BUILDER_REGISTRY
from src.db import DBClient
from src.embedding import Embedder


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


def _conversation_instructions() -> str:
    """The follow-up section appended to the responder's instructions.

    Phrased conditionally because this agent also answers standalone questions
    in the eval harness, where there are no earlier turns at all.
    """
    return (
        "\n\nFollow-up questions:\n"
        "- Earlier turns of this conversation may precede the question. Read "
        "the question in light of them: resolve what 'that', 'there' and 'the "
        "second one' refer to before answering.\n"
        "- The passages above were retrieved for the current question only. "
        "Earlier turns show what was asked and answered, not the passages "
        "behind those answers."
    )


def _context_block(chunks: list[dict[str, Any]]) -> str:
    if not chunks:
        return "(no passages were retrieved for this question)"
    blocks = []
    for chunk in chunks:
        heading = f" - {chunk['heading_path']}" if chunk.get("heading_path") else ""
        blocks.append(f"[{chunk['doc_id']}] {chunk['doc_title']}{heading}\n{chunk['text']}")
    return "\n\n".join(blocks)


def _question_only(messages: list[Any], prompt: str) -> list[Any]:
    """``messages`` with the retrieved passages cut back out of the user prompt.

    This agent pastes K passages into the prompt itself, so stored verbatim a
    conversation would carry every turn's passages forever. Retrieval reruns
    from scratch on every turn anyway, so what the history owes the next turn
    is the question that was asked and the answer that was given, not the
    passages behind it. The model still saw them when it answered; only the
    record shrinks.
    """
    rewritten: list[Any] = []
    done = False
    for message in messages:
        parts = getattr(message, "parts", None)
        if done or not parts or not any(isinstance(p, UserPromptPart) for p in parts):
            rewritten.append(message)
            continue
        rewritten.append(
            dataclasses.replace(
                message,
                parts=[
                    dataclasses.replace(part, content=prompt)
                    if isinstance(part, UserPromptPart)
                    else part
                    for part in parts
                ],
            )
        )
        done = True
    return rewritten


class BasicRAGAgent(BaseAgent):
    """Fixed-pipeline RAG: embed the question, take the K nearest chunks, answer
    from them. Retrieval happens before the model is called and is not something
    it can steer — see the agentic variant for that.
    """

    def _build_agents(self) -> None:
        self.db = DBClient(readonly=True)
        self.embedder = Embedder()

        responder = self.config["responder"]
        self.responder = Agent(
            model=BUILDER_REGISTRY[responder["provider"]](responder["model"]),
            instructions=(
                responder["system_instructions"]
                + _conversation_instructions()
                + _language_instructions()
            ),
        )

    def _retrieve(self, prompt: str) -> list[dict[str, Any]]:
        """The K chunks whose embeddings sit closest to the question."""
        vector = self.embedder.embed([prompt])[0]
        return self.db.query(
            "top_chunks",
            embedding=vector,
            limit=self.config["responder"]["K"],
        )

    def respond(self, prompt: str, history: list[Any] | None = None) -> AgentResponse:
        """Overridden because this agent retrieves before the model runs.

        Retrieval sees the question alone, not the conversation: a follow-up
        phrased as "and the second one?" will retrieve poorly here. That is
        this agent's nature — fixed pipeline, no model in the loop before the
        search — and the agentic variant is where to go if it matters.
        """
        chunks = self._retrieve(prompt)

        result = self.responder.run_sync(
            f"<context>\n{_context_block(chunks)}\n</context>\n\n{prompt}",
            message_history=history or None,
        )

        return self._response(
            prompt,
            result,
            references=[
                Reference(
                    doc_id=chunk["doc_id"],
                    chunk_id=chunk["chunk_id"],
                    title=chunk["doc_title"],
                    quote=chunk["text"],
                )
                for chunk in chunks
            ],
            messages=_question_only(result.new_messages(), prompt),
        )


if __name__ == "__main__":

    agent = BasicRAGAgent()

    response = agent.respond(
        "Zwolle wil buurt voor buurt van het aardgas af. Welke wijken zijn als "
        "eerste aan de beurt voor een warmteplan, en wat bepaalt die volgorde?"
    )

    print("Answer:", response.agent_response)
    print()
    for reference in response.references:
        print(f"  [{reference.doc_id}] {reference.chunk_id} - {reference.title}")
