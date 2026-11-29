"""A stdlib ``logging`` handler that ships structured records to Blob Storage.

One JSON object per line, appended to::

    <prefix>/<source>/<YYYY-MM-DD>/<instance>.jsonl

``source`` names the component ("api"), ``instance`` the process that wrote the
line (host, pid and start time, hashed). One blob per process per day means the
date partition makes "the last two hours" a prefix query rather than a scan,
and a crashed instance never takes another's log down with it. The blob name is
recomputed per flush, so a process running past midnight rolls over on its own.

Records are handed to a background thread through a bounded queue, so no
request ever waits on an upload: ``emit`` only enqueues. The thread batches by
size *and* by age, whichever comes first, and flushes what is left on shutdown.
When the upload fails the batch is appended to a local fallback file rather
than dropped, which also covers running with no network at all.

Usage::

    from src.logs import get_logger, setup_logging

    setup_logging(source="api")
    log = get_logger(__name__)
    log.info("asked", extra={"event": "ask.completed", "duration_ms": 1203})

Anything passed in ``extra`` becomes a field on the record, so the CLI can
filter on it later.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import queue
import socket
import sys
import threading
import time
import traceback
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from src.blob.blob_client import BlobStore
from src.logs.config import LogsConfig

__all__ = [
    "BlobLogHandler",
    "BlobLogSink",
    "INSTANCE_ID",
    "bind_request_id",
    "current_request_id",
    "get_logger",
    "setup_logging",
    "shutdown_logging",
    "to_record",
]


ROOT = Path(__file__).parents[2]
FALLBACK_PATH = ROOT / "logs" / "blob-fallback.jsonl"

DEFAULT_BATCH_SIZE = 50
DEFAULT_FLUSH_INTERVAL = 5.0
DEFAULT_CAPACITY = 10_000
SHUTDOWN_TIMEOUT = 10.0

# Chatty at INFO and uninteresting here: the SDK logs a line per HTTP call,
# which for this handler means a line per flush — i.e. its own upload. Pinned
# to WARNING so a flush can never generate the records for the next flush.
QUIET_LOGGERS = (
    "azure",
    "azure.core.pipeline.policies.http_logging_policy",
    "azure.storage",
    "urllib3",
    # One INFO line per outbound call, carrying the full URL. The agent's own
    # model calls are already logged, with tokens, by the span bridge.
    "httpx",
    "httpx2",
    "httpcore",
    # The middleware in apps/api logs richer request lines than this does.
    "uvicorn.access",
)

# Attribute names LogRecord always carries; everything else came from `extra`
# and is ours to serialise. Built from a throwaway record rather than hardcoded
# so a new Python version's additions (`taskName` in 3.12) do not leak.
_STANDARD_ATTRS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None))
) | {"asctime", "message", "taskName"}

# Set while the worker thread is uploading. Any logging that happens down in
# the Azure SDK during that upload is dropped instead of queued, which is what
# stops a failing upload from feeding itself.
_local = threading.local()

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def _instance_id() -> str:
    """Short, stable id for this process: host, pid and start time."""
    seed = f"{socket.gethostname()}-{os.getpid()}-{time.time()}"
    return hashlib.sha1(seed.encode()).hexdigest()[:10]


INSTANCE_ID = _instance_id()


# ──────────────────────────────────────────────────────────────
# Request correlation
# ──────────────────────────────────────────────────────────────

def bind_request_id(request_id: str | None = None) -> str:
    """Attach an id to this context; every record logged under it carries it.

    A ContextVar rather than a thread-local: FastAPI handles requests on the
    event loop and runs sync endpoints in a worker thread, and the context is
    copied across that hop, so the id survives into `def ask(...)`.
    """
    value = request_id or uuid.uuid4().hex[:12]
    _request_id.set(value)
    return value


def current_request_id() -> str | None:
    return _request_id.get()


# ──────────────────────────────────────────────────────────────
# Record shape
# ──────────────────────────────────────────────────────────────

def _jsonable(value: Any) -> Any:
    """Whatever survives a round-trip to JSON; anything else as its repr."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return repr(value)


def to_record(record: logging.LogRecord, source: str) -> dict[str, Any]:
    """One LogRecord as the flat JSON object that goes on the wire."""
    data: dict[str, Any] = {
        "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(
            timespec="milliseconds"
        ),
        "level": record.levelname,
        "source": source,
        "logger": record.name,
        "event": getattr(record, "event", None) or record.name,
        "message": record.getMessage(),
        "run": INSTANCE_ID,
    }

    request_id = current_request_id()
    if request_id:
        data["request_id"] = request_id

    if record.exc_info:
        data["error"] = "".join(traceback.format_exception(*record.exc_info)).strip()

    for key, value in record.__dict__.items():
        if key in _STANDARD_ATTRS or key in data:
            continue
        data[key] = _jsonable(value)

    return data


# ──────────────────────────────────────────────────────────────
# Sink
# ──────────────────────────────────────────────────────────────

class BlobLogSink:
    """Appends batches of records to the day's blob for this process."""

    def __init__(
        self,
        source: str = "app",
        config: LogsConfig | None = None,
        store: BlobStore | None = None,
    ) -> None:
        self.source = source
        self.config = config or LogsConfig.load()
        self._store = store
        self.records_written = 0
        self.bytes_written = 0

    @property
    def store(self) -> BlobStore:
        """Opened on the first flush, not at construction.

        Importing this module must not reach the network: a unit test, a CLI
        command that logs nothing, or an API booting while storage is briefly
        unreachable should all get as far as their first real log line.
        """
        if self._store is None:
            self._store = BlobStore(
                container=self.config.container,
                connection_string=self.config.connection_string,
            )
        return self._store

    def blob_name(self, when: datetime | None = None) -> str:
        when = when or datetime.now(timezone.utc)
        parts = (
            self.config.prefix,
            self.source,
            when.strftime("%Y-%m-%d"),
            f"{INSTANCE_ID}.jsonl",
        )
        return "/".join(part for part in parts if part)

    def write(self, records: Sequence[dict[str, Any]]) -> int:
        """Append records as JSONL. Raises if the upload fails."""
        if not records:
            return 0
        body = "".join(
            json.dumps(record, ensure_ascii=False, default=repr) + "\n"
            for record in records
        )
        self.bytes_written += self.store.append_text(self.blob_name(), body)
        self.records_written += len(records)
        return len(records)

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None


# ──────────────────────────────────────────────────────────────
# Handler
# ──────────────────────────────────────────────────────────────

class BlobLogHandler(logging.Handler):
    """Queues records and uploads them from a background thread."""

    def __init__(
        self,
        source: str = "app",
        config: LogsConfig | None = None,
        level: int = logging.INFO,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        capacity: int = DEFAULT_CAPACITY,
        fallback_path: Path | str | None = FALLBACK_PATH,
        sink: BlobLogSink | None = None,
    ) -> None:
        super().__init__(level=level)
        self.source = source
        self.sink = sink or BlobLogSink(source=source, config=config)
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self.fallback_path = Path(fallback_path) if fallback_path else None

        self.dropped = 0        # queue was full: the app outran the uploads
        self.failed = 0         # upload raised; went to the fallback file
        self._warned = False

        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=capacity)
        self._stop = threading.Event()
        self._closed = False
        self._worker = threading.Thread(
            target=self._run, name="blob-log", daemon=True
        )
        self._worker.start()
        atexit.register(self.close)

    # ── producer side ─────────────────────────────────────────

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(_local, "flushing", False):
            return  # logged by our own upload; see QUIET_LOGGERS
        try:
            payload = to_record(record, self.source)
        except Exception:  # noqa: BLE001 - a bad record must not kill the app
            self.handleError(record)
            return
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            self.dropped += 1

    # ── consumer side ─────────────────────────────────────────

    def _run(self) -> None:
        batch: list[dict[str, Any]] = []
        deadline = time.monotonic() + self.flush_interval

        while not self._stop.is_set():
            try:
                batch.append(self._queue.get(timeout=max(0.05, deadline - time.monotonic())))
            except queue.Empty:
                pass

            if batch and (len(batch) >= self.batch_size or time.monotonic() >= deadline):
                self._flush(batch)
                batch = []
                deadline = time.monotonic() + self.flush_interval

        batch.extend(self._drain())
        self._flush(batch)

    def _drain(self) -> Iterable[dict[str, Any]]:
        while True:
            try:
                yield self._queue.get_nowait()
            except queue.Empty:
                return

    def _flush(self, batch: Sequence[dict[str, Any]]) -> None:
        if not batch:
            return
        _local.flushing = True
        try:
            self.sink.write(batch)
        except Exception as exc:  # noqa: BLE001 - never raise into the app
            self.failed += len(batch)
            self._fallback(batch, exc)
        finally:
            _local.flushing = False

    def _fallback(self, batch: Sequence[dict[str, Any]], exc: Exception) -> None:
        """Keep the records locally when the upload fails, and say so once.

        Once per handler, not once per batch: a storage account that is down
        stays down for many flushes, and the point of the warning is to tell
        you where the records went, not to fill the console with it.
        """
        if not self._warned:
            self._warned = True
            print(
                f"[logs] blob upload failed ({exc.__class__.__name__}: {exc}); "
                f"writing to {self.fallback_path or 'nowhere - fallback disabled'}",
                file=sys.stderr,
            )
        if self.fallback_path is None:
            return
        try:
            self.fallback_path.parent.mkdir(parents=True, exist_ok=True)
            with self.fallback_path.open("a", encoding="utf-8") as handle:
                for record in batch:
                    handle.write(json.dumps(record, ensure_ascii=False, default=repr) + "\n")
        except OSError:
            pass  # out of options; losing logs must not take the process with it

    # ── lifecycle ─────────────────────────────────────────────

    def flush(self) -> None:
        """Block until the queue has drained (bounded by SHUTDOWN_TIMEOUT)."""
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.05)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._worker.join(timeout=SHUTDOWN_TIMEOUT)
        self.sink.close()
        try:
            atexit.unregister(self.close)
        except Exception:  # noqa: BLE001 - interpreter already tearing down
            pass
        super().close()

    def stats(self) -> dict[str, Any]:
        return {
            "blob": self.sink.blob_name(),
            "written": self.sink.records_written,
            "queued": self._queue.qsize(),
            "dropped": self.dropped,
            "failed": self.failed,
        }


# ──────────────────────────────────────────────────────────────
# Wiring
# ──────────────────────────────────────────────────────────────

def get_logger(name: str) -> logging.Logger:
    """A logger that reaches the blob handler once setup_logging has run."""
    return logging.getLogger(name)


def setup_logging(
    source: str = "api",
    level: int | str = logging.INFO,
    config: LogsConfig | None = None,
    console: bool = True,
    quiet: Sequence[str] = QUIET_LOGGERS,
) -> BlobLogHandler | None:
    """Attach the blob handler to the root logger. Idempotent.

    Returns the handler, or None when the log store is not configured — a
    missing ``secrets/logs.env`` degrades to console-only logging rather than
    stopping the app from starting, since logging is never the reason anyone
    ran it.
    """
    if isinstance(level, str):
        level = logging.getLevelNamesMapping().get(level.upper(), logging.INFO)

    root = logging.getLogger()
    root.setLevel(level)

    for name in quiet:
        logging.getLogger(name).setLevel(logging.WARNING)

    if console and not any(
        type(handler) is logging.StreamHandler for handler in root.handlers
    ):
        stream = logging.StreamHandler()
        stream.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s  %(message)s")
        )
        root.addHandler(stream)

    for handler in root.handlers:
        if isinstance(handler, BlobLogHandler):
            return handler

    try:
        handler = BlobLogHandler(source=source, config=config, level=level)
    except RuntimeError as exc:
        logging.getLogger(__name__).warning("blob logging disabled: %s", exc)
        return None

    root.addHandler(handler)
    return handler


def shutdown_logging() -> None:
    """Flush and detach every blob handler. Safe to call more than once."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, BlobLogHandler):
            handler.close()
            root.removeHandler(handler)
