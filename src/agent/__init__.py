from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

from src.agent.base import BaseAgent
from src.agent.dummy import DummyAgent
from src.agent.response import AgentResponse, Reference, TokenUsage, ToolCall
from src.agent.scoring import score
from src.agent.basic_rag import BasicRAGAgent
from src.agent.agentic_rag import AgenticRAGAgent

# Does not override variables already set in the environment, so a real env
# var (Azure app setting, CI secret, `AGENT=... python -m ...`) wins over .env.
load_dotenv(Path(__file__).parents[2] / ".env")

# Env var naming which registered agent the API and the aiops eval run.
AGENT_ENV_VAR = "AGENT"

# Which agent implementation gets deployed, keyed by a name the API/CLI pass
# in — not to be confused with config file lookup, which each agent now
# resolves on its own (BaseAgent always loads config/config.json).
AGENT_REGISTRY: dict[str, type[BaseAgent]] = {
    "dummy": DummyAgent,
    "basic_rag": BasicRAGAgent,
    "agentic_rag": AgenticRAGAgent,
}


def get_agent(name: str | None = None) -> BaseAgent:
    """Instantiate the agent registered under `name`. See AGENT_REGISTRY.

    With no name, use the one the ``AGENT`` env var names (loaded from the
    repo-root ``.env`` unless already set in the environment).
    """
    if name is None:
        name = os.environ.get(AGENT_ENV_VAR, "").strip()
        if not name:
            raise RuntimeError(
                f"No agent selected: set {AGENT_ENV_VAR} in .env (or in the "
                f"environment) to one of {sorted(AGENT_REGISTRY)}."
            )
    try:
        # Tolerate casing/hyphen variants of a registered name ("Basic-RAG").
        agent_cls = AGENT_REGISTRY[name.strip().lower().replace("-", "_")]
    except KeyError:
        raise KeyError(
            f"No agent registered as {name!r}. Available: {sorted(AGENT_REGISTRY)}"
        ) from None
    return agent_cls()


__all__ = [
    "AgentResponse",
    "BaseAgent",
    "Reference",
    "TokenUsage",
    "ToolCall",
    "score",
    "BasicRAGAgent",
    "AGENT_ENV_VAR",
    "AGENT_REGISTRY",
    "get_agent",
]
