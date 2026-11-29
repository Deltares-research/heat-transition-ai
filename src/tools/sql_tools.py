"""Registered SQL queries (``src/db/sql/queries.sql``), wrapped as tools.

Each query's ``-- name`` / ``-- description`` / ``-- use when`` header
(parsed by :func:`src.db.load_registry`) becomes an :class:`SQLTool`: a
callable that takes the database connection as its first argument plus the
query's own named parameters, carrying enough metadata to register itself
with an MCP server later::

    from src.tools import SQL_TOOLS

    db = DBClient(readonly=True)
    for tool in SQL_TOOLS.values():
        mcp.add_tool(tool.bind(db), name=tool.name, description=tool.description)

Adding a query to ``queries.sql`` adds a tool here; nothing in this module
needs editing.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from src.db import DBClient, load_registry
from src.embedding import Embedder

__all__ = [
    "SQLTool", "EmbeddingSearchTool", "QUERIES_PATH",
    "load_sql_tools", "load_embedding_tools",
]

QUERIES_PATH = Path(__file__).parents[1] / "db" / "sql" / "queries.sql"

# The query parameter an LLM cannot supply: a 3072-float vector. Queries using
# it are reached through EmbeddingSearchTool instead of SQLTool.
EMBEDDING_PARAM = "embedding"

# Every query parameter is a string by convention (`$gemeente`, `$term`, ...)
# except these, which need their real type so the generated signature — and
# the MCP input schema an LLM fills in — accepts the values queries.sql
# expects: a float vector for a cosine-similarity search, an int for a count.
_PARAM_TYPES: dict[str, type] = {
    "embedding": list[float],
    "limit": int,
}


@dataclass(frozen=True)
class SQLTool:
    """One registered read query, plus the metadata an MCP tool needs."""

    name: str
    description: str
    use_when: str
    params: list[str]
    query: str

    def run(self, db: DBClient, **params: Any) -> list[dict[str, Any]]:
        """Execute this query against ``db``. See ``DBClient.query``."""
        return db.query(self.name, **params)

    def bind(self, db: DBClient) -> Callable[..., list[dict[str, Any]]]:
        """A version of :meth:`run` with ``db`` already supplied, carrying
        this tool's name/description/signature — ready for ``mcp.add_tool()``,
        whose input-schema inspection needs a plain ``**kwargs``-free callable.
        """

        def bound(**params: Any) -> list[dict[str, Any]]:
            return self.run(db, **params)

        bound.__name__ = self.name
        bound.__doc__ = self.description
        bound.__signature__ = inspect.Signature(
            [
                inspect.Parameter(
                    p, inspect.Parameter.KEYWORD_ONLY,
                    annotation=_PARAM_TYPES.get(p, str),
                )
                for p in self.params
            ]
        )
        bound.__annotations__ = {p: _PARAM_TYPES.get(p, str) for p in self.params} | {"return": list}
        return bound


@dataclass(frozen=True)
class EmbeddingSearchTool:
    """A cosine-similarity query, exposed so it can be called with plain text.

    ``similar_chunks`` and friends take ``$embedding`` — a 3072-float vector no
    model can write out as a tool argument. This wraps one of them so the
    caller passes ``query`` text instead, and the vector is produced here.
    """

    name: str
    description: str
    query_name: str
    params: list[str]            # the wrapped query's params, minus `embedding`
    defaults: dict[str, Any]     # params not listed here are required

    def run(
        self, db: DBClient, embedder: Embedder, query: str, **params: Any,
    ) -> list[dict[str, Any]]:
        """Embed ``query``, then run the wrapped query with that vector."""
        vector = embedder.embed([query])[0]
        return db.query(self.query_name, embedding=vector, **params)

    def bind(self, db: DBClient, embedder: Embedder) -> Callable[..., list[dict[str, Any]]]:
        """``run`` with ``db``/``embedder`` supplied, carrying this tool's
        name/description/signature — the same contract as ``SQLTool.bind``.
        """

        def bound(*, query: str, **params: Any) -> list[dict[str, Any]]:
            return self.run(db, embedder, query, **{**self.defaults, **params})

        bound.__name__ = self.name
        bound.__doc__ = self.description
        bound.__signature__ = inspect.Signature(
            [inspect.Parameter("query", inspect.Parameter.KEYWORD_ONLY, annotation=str)]
            + [
                inspect.Parameter(
                    p, inspect.Parameter.KEYWORD_ONLY,
                    default=self.defaults.get(p, inspect.Parameter.empty),
                    annotation=_PARAM_TYPES.get(p, str),
                )
                for p in self.params
            ]
        )
        bound.__annotations__ = (
            {"query": str}
            | {p: _PARAM_TYPES.get(p, str) for p in self.params}
            | {"return": list}
        )
        return bound


# One entry per cosine-similarity query in queries.sql. `params` is filled in
# from the registry by load_embedding_tools, so only the text an LLM reads and
# the sensible defaults live here.
_EMBEDDING_SEARCHES: tuple[dict[str, Any], ...] = (
    {
        "name": "semantic_search",
        "query_name": "similar_chunks",
        "description": (
            "Semantic search over programme chunk text. Ranks passages by meaning "
            "rather than wording, so it finds relevant text that uses different "
            "terms than the question.\n\n"
            "Use when: the user's phrasing is unlikely to appear literally in the "
            "source documents. For exact terms, names or figures, use search_quotes "
            "instead.\n\n"
            "Parameters:\n"
            "- query: the text to search for, as a natural-language phrase.\n"
            "- gemeente: municipality name, e.g. 'Zwolle'. Pass '%' for all.\n"
            "- language: chunk language, 'nl' or 'en'. Pass '%' for both.\n"
            "- limit: maximum passages to return."
        ),
        "defaults": {"gemeente": "%", "language": "%", "limit": 10},
    },
    {
        "name": "semantic_search_in_document",
        "query_name": "similar_chunks_in_document",
        "description": (
            "Semantic search restricted to one programme document's passages, "
            "ranked by meaning.\n\n"
            "Use when: you already have a doc_id (from reports_for_municipality or "
            "an earlier search) and want the passages in that one report closest to "
            "a topic.\n\n"
            "Parameters:\n"
            "- query: the text to search for, as a natural-language phrase.\n"
            "- doc_id: the document to search within.\n"
            "- limit: maximum passages to return."
        ),
        "defaults": {"limit": 10},
    },
)


def load_sql_tools(path: Path = QUERIES_PATH) -> dict[str, SQLTool]:
    """Every ``-- name:`` query in ``path`` that an LLM can call directly,
    wrapped as an :class:`SQLTool`.

    Queries taking ``$embedding`` are excluded — see
    :func:`load_embedding_tools`, which exposes those as text-in tools.
    """
    registry = load_registry(path)
    return {
        name: SQLTool(
            name=name,
            description=spec["description"],
            use_when=spec["use_when"],
            params=spec["params"],
            query=spec["query"],
        )
        for name, spec in registry.items()
        if EMBEDDING_PARAM not in spec["params"]
    }


def load_embedding_tools(path: Path = QUERIES_PATH) -> dict[str, EmbeddingSearchTool]:
    """The cosine-similarity queries in ``path``, wrapped as text-in tools."""
    registry = load_registry(path)
    return {
        search["name"]: EmbeddingSearchTool(
            name=search["name"],
            description=search["description"],
            query_name=search["query_name"],
            params=[
                p for p in registry[search["query_name"]]["params"]
                if p != EMBEDDING_PARAM
            ],
            defaults=search["defaults"],
        )
        for search in _EMBEDDING_SEARCHES
    }
