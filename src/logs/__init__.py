"""Structured logging for the API, stored in Azure Blob Storage.

Write side (``blob_logger``): a ``logging.Handler`` that batches records onto a
background thread and appends them as JSONL to the log container described by
``secrets/logs.env``. Read side (``reader``): prefix-listing and filtering over
the same blobs, behind ``heat-cli logs``.

    from src.logs import get_logger, setup_logging

    setup_logging(source="api")
    log = get_logger(__name__)
    log.info("answered", extra={"event": "ask.completed", "duration_ms": 1203})
"""

from src.logs.blob_logger import (
    BlobLogHandler,
    BlobLogSink,
    INSTANCE_ID,
    bind_request_id,
    current_request_id,
    get_logger,
    setup_logging,
    shutdown_logging,
    to_record,
)
from src.logs.config import ENV_PATH, LogsConfig
from src.logs.instrumentation import instrument_agents
from src.logs.reader import LogQuery, LogReader, parse_since, record_time, summarise

__all__ = [
    "BlobLogHandler",
    "BlobLogSink",
    "ENV_PATH",
    "INSTANCE_ID",
    "LogQuery",
    "LogReader",
    "LogsConfig",
    "bind_request_id",
    "current_request_id",
    "get_logger",
    "instrument_agents",
    "parse_since",
    "record_time",
    "setup_logging",
    "shutdown_logging",
    "summarise",
    "to_record",
]
