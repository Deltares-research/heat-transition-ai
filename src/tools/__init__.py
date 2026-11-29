"""Tools available to the agent, ready for an MCP server to register.

``AGENT_TOOLS`` is a name -> tool registry built at import time. Today it
only merges in the SQL tools from ``src/tools/sql_tools.py`` (one per
``src/db/sql/queries.sql`` query); other tool sources (e.g. non-SQL ones)
should be merged into it here as they're added, so callers only ever import
one registry::

    from src.tools import AGENT_TOOLS

    for tool in AGENT_TOOLS.values():
        mcp.add_tool(tool.bind(db), name=tool.name, description=tool.description)
"""

from src.tools.sql_tools import (
    EmbeddingSearchTool,
    SQLTool,
    load_embedding_tools,
    load_sql_tools,
)

AGENT_TOOLS: dict[str, SQLTool] = {
    **load_sql_tools(),
}

# Kept separate from AGENT_TOOLS because binding these needs an Embedder as
# well as a DBClient — see EmbeddingSearchTool.bind.
EMBEDDING_TOOLS: dict[str, EmbeddingSearchTool] = {
    **load_embedding_tools(),
}

__all__ = [
    "SQLTool",
    "EmbeddingSearchTool",
    "load_sql_tools",
    "load_embedding_tools",
    "AGENT_TOOLS",
    "EMBEDDING_TOOLS",
]
