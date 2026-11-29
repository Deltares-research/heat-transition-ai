"""Rich-based command-line interface for the heat-transition-ai pipeline.

    heat-cli ingest-gemeentes
    heat-cli ingest-documents --prefix corpus/ --limit 5
    heat-cli eval
    heat-cli chat
    heat-cli logs --since 2h

Each command is a thin presentation layer over the same code the plain
entry points call — `src/ingestion/*` for the pipeline commands,
`aiops/run_eval.py` for `eval`, `apps/api` for `chat`, `src/logs` for
`logs`. This package only decides how to show the work, never what the
work is.
"""

from apps.cli.app import build_parser, main

__all__ = ["build_parser", "main"]
