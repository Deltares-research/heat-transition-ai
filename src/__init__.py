"""heat-transition-ai: one import surface for the apps.

    from src import DBClient, BlobStore, get_agent

Every name below is resolved lazily (PEP 562 ``__getattr__``): the subpackage
behind it is imported on first attribute access, not when ``src`` is. That
matters because any ``src.*`` import runs this file first, and the subsystems
are far from equal — ``src.paths`` costs ~0.1s to import while ``src.agent``
pulls in pydantic-ai and litellm for ~11s. Re-exporting eagerly would hand
that bill to every entry point, including the ones that touch no model at all
(`heat-cli ingest-gemeentes`).

Importing a subpackage directly still works and is the better choice inside
``src`` itself — this facade exists so `apps/` has one place to import from,
not to replace `from src.db import DBClient`.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

# Public name -> defining subpackage, grouped by subsystem. A name must be in
# its subpackage's own __all__ to belong here; `main` is deliberately absent,
# since blob, db and embedding each define their own and a facade can only
# carry one.
_EXPORTS_BY_MODULE: dict[str, tuple[str, ...]] = {
    "src.agent": (
        "AGENT_ENV_VAR",
        "AGENT_REGISTRY",
        "AgentResponse",
        "AgenticRAGAgent",
        "BaseAgent",
        "BasicRAGAgent",
        "DummyAgent",
        "Reference",
        "TokenUsage",
        "ToolCall",
        "get_agent",
        "score",
    ),
    "src.blob": (
        "BlobInfo",
        "BlobStore",
        "SyncReport",
        "resolve_connection_string",
    ),
    "src.db": (
        "DBClient",
        "clean",
        "load_registry",
        "parse_response",
        "resolve_dsn",
        "table_counts",
    ),
    "src.embedding": (
        "Embedder",
        "EmbeddingConfig",
    ),
    "src.ingestion": (
        "COLUMNS",
        "DEFAULT_BUURT_PATH",
        "DEFAULT_GEMEENTE_PATH",
        "DEFAULT_LOG_PATH",
        "DOCUMENT_TABLES",
        "DocumentPlan",
        "DocumentResult",
        "GEMEENTE_TABLES",
        "GemeenteIngestResult",
        "IngestReport",
        "STAGE_LABELS",
        "download_pdfs",
        "find_id_clashes",
        "ingest_chunks",
        "ingest_documents",
        "ingest_gemeentes",
        "ingest_questions",
        "list_documents",
        "log_result",
        "plan_document_ingest",
        "run_gemeente_ingest",
    ),
    "src.llm": (
        "BUILDER_REGISTRY",
    ),
    "src.logs": (
        "BlobLogHandler",
        "LogQuery",
        "LogReader",
        "LogsConfig",
        "bind_request_id",
        "current_request_id",
        "get_logger",
        "instrument_agents",
        "setup_logging",
        "shutdown_logging",
    ),
    "src.responder": (
        "ask",
        "ask_batch",
    ),
    "src.text": (
        "Chunk",
        "chunk_markdown",
        "pdf_to_markdown",
        "translate_markdown",
    ),
    "src.tools": (
        "AGENT_TOOLS",
        "EMBEDDING_TOOLS",
        "EmbeddingSearchTool",
        "SQLTool",
        "load_embedding_tools",
        "load_sql_tools",
    ),
    "src.console": (
        "safe_console",
    ),
    "src.paths": (
        "require_file",
    ),
}

_MODULE_BY_NAME: dict[str, str] = {
    name: module for module, names in _EXPORTS_BY_MODULE.items() for name in names
}

__all__ = sorted(_MODULE_BY_NAME)


def __getattr__(name: str) -> Any:
    """Import the subpackage defining `name` the first time it is asked for."""
    try:
        module = _MODULE_BY_NAME[name]
    except KeyError:
        raise AttributeError(f"module 'src' has no attribute {name!r}") from None

    value = getattr(importlib.import_module(module), name)
    globals()[name] = value  # cached: later lookups never reach __getattr__
    return value


def __dir__() -> list[str]:
    return __all__


if TYPE_CHECKING:
    # Never executed. Type checkers and IDEs don't follow __getattr__, so the
    # same names are spelled out here to keep `from src import X` resolvable
    # and autocompletable. Keep in sync with _EXPORTS_BY_MODULE above.
    from src.agent import (
        AGENT_ENV_VAR,
        AGENT_REGISTRY,
        AgentResponse,
        AgenticRAGAgent,
        BaseAgent,
        BasicRAGAgent,
        DummyAgent,
        Reference,
        TokenUsage,
        ToolCall,
        get_agent,
        score,
    )
    from src.blob import BlobInfo, BlobStore, SyncReport, resolve_connection_string
    from src.console import safe_console
    from src.db import (
        DBClient,
        clean,
        load_registry,
        parse_response,
        resolve_dsn,
        table_counts,
    )
    from src.embedding import Embedder, EmbeddingConfig
    from src.ingestion import (
        COLUMNS,
        DEFAULT_BUURT_PATH,
        DEFAULT_GEMEENTE_PATH,
        DEFAULT_LOG_PATH,
        DOCUMENT_TABLES,
        GEMEENTE_TABLES,
        STAGE_LABELS,
        DocumentPlan,
        DocumentResult,
        GemeenteIngestResult,
        IngestReport,
        download_pdfs,
        find_id_clashes,
        ingest_chunks,
        ingest_documents,
        ingest_gemeentes,
        ingest_questions,
        list_documents,
        log_result,
        plan_document_ingest,
        run_gemeente_ingest,
    )
    from src.llm import BUILDER_REGISTRY
    from src.logs import (
        BlobLogHandler,
        LogQuery,
        LogReader,
        LogsConfig,
        bind_request_id,
        current_request_id,
        get_logger,
        instrument_agents,
        setup_logging,
        shutdown_logging,
    )
    from src.paths import require_file
    from src.responder import ask, ask_batch
    from src.text import Chunk, chunk_markdown, pdf_to_markdown, translate_markdown
    from src.tools import (
        AGENT_TOOLS,
        EMBEDDING_TOOLS,
        EmbeddingSearchTool,
        SQLTool,
        load_embedding_tools,
        load_sql_tools,
    )
