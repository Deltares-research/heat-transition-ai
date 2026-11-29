from __future__ import annotations
import os
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
from pydantic_ai import Agent

from src.agent.base import BaseAgent
from src.agent.response import AgentResponse, Reference, TokenUsage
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


def _context_block(chunks: list[dict[str, Any]]) -> str:
    if not chunks:
        return "(no passages were retrieved for this question)"
    blocks = []
    for chunk in chunks:
        heading = f" - {chunk['heading_path']}" if chunk.get("heading_path") else ""
        blocks.append(f"[{chunk['doc_id']}] {chunk['doc_title']}{heading}\n{chunk['text']}")
    return "\n\n".join(blocks)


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
            instructions=responder["system_instructions"] + _language_instructions(),
        )

    def _retrieve(self, prompt: str) -> list[dict[str, Any]]:
        """The K chunks whose embeddings sit closest to the question."""
        vector = self.embedder.embed([prompt])[0]
        return self.db.query(
            "top_chunks",
            embedding=vector,
            limit=self.config["responder"]["K"],
        )

    def respond(self, prompt: str) -> AgentResponse:

        chunks = self._retrieve(prompt)

        response = self.responder.run_sync(f"<context>\n{_context_block(chunks)}\n</context>\n\n{prompt}")

        return AgentResponse(
            user_prompt=prompt,
            agent_response=response.output,
            references=[
                Reference(
                    doc_id=chunk["doc_id"],
                    chunk_id=chunk["chunk_id"],
                    title=chunk["doc_title"],
                    quote=chunk["text"],
                )
                for chunk in chunks
            ],
            token_usage=[
                TokenUsage(
                    tokens_in=response.usage.input_tokens,
                    tokens_out=response.usage.output_tokens,
                ),
            ],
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
