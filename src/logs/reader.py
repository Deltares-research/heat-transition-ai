"""Reading back what ``blob_logger`` wrote.

The blob layout does the coarse filtering: ``<prefix>/<source>/<date>/`` means a
source and a date range narrow to a prefix listing, and only the blobs that
survive that are downloaded. Everything finer — level, event, free text — is a
pass over the parsed records.

That is deliberately a scan, not an index. These are operational logs for one
service read a few hundred lines at a time; a day's worth is a handful of
blobs, and anything that needs real querying belongs in a log analytics
workspace rather than here.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from typing import Any, Iterator, Sequence

from src.blob.blob_client import BlobStore
from src.logs.config import LogsConfig

__all__ = [
    "LogQuery",
    "LogReader",
    "ReadReport",
    "parse_since",
    "record_time",
    "summarise",
]


_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.IGNORECASE)
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def parse_since(text: str, now: datetime | None = None) -> datetime:
    """A relative age ("2h", "45m", "3d") or an absolute date/timestamp.

    Always returns an aware UTC datetime, since that is what the records carry
    and comparing those to a naive local one silently shifts the window.
    """
    now = now or datetime.now(timezone.utc)
    text = text.strip()

    match = _DURATION.match(text)
    if match:
        amount, unit = match.groups()
        return now - timedelta(**{_UNITS[unit.lower()]: float(amount)})

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"Could not read {text!r} as a time. Use a duration (2h, 45m, 3d) "
            "or a date (2026-11-29, 2026-11-29T14:00)."
        ) from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def record_time(record: dict[str, Any]) -> datetime:
    """The record's timestamp, or the epoch when it is missing or unreadable."""
    try:
        parsed = datetime.fromisoformat(str(record.get("ts", "")))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass
class LogQuery:
    """What to pull back. Every field narrows; none of them widen."""

    source: str = ""
    since: datetime | None = None
    until: datetime | None = None
    level: str = "DEBUG"
    event: str = ""          # fnmatch pattern, e.g. "ask.*"
    contains: str = ""       # case-insensitive substring over the whole record
    request_id: str = ""
    limit: int = 100         # the most recent N survivors, 0 for all

    @property
    def min_level(self) -> int:
        return logging.getLevelNamesMapping().get(self.level.upper(), logging.DEBUG)

    def matches(self, record: dict[str, Any]) -> bool:
        level = logging.getLevelNamesMapping().get(str(record.get("level", "")), 0)
        if level < self.min_level:
            return False

        when = record_time(record)
        if self.since and when < self.since:
            return False
        if self.until and when > self.until:
            return False

        if self.event and not fnmatch(str(record.get("event", "")), self.event):
            return False
        if self.request_id and record.get("request_id") != self.request_id:
            return False
        if self.contains:
            blob = json.dumps(record, ensure_ascii=False).lower()
            if self.contains.lower() not in blob:
                return False
        return True


@dataclass
class ReadReport:
    """What a read touched, for the "4 blobs, 1,203 lines" footer."""

    blobs: list[str] = field(default_factory=list)
    lines: int = 0
    unparsable: int = 0


class LogReader:
    """Lists, downloads and filters the log blobs for a query."""

    def __init__(
        self,
        config: LogsConfig | None = None,
        store: BlobStore | None = None,
    ) -> None:
        self.config = config or LogsConfig.load()
        self._store = store

    @property
    def store(self) -> BlobStore:
        if self._store is None:
            self._store = BlobStore(
                container=self.config.container,
                connection_string=self.config.connection_string,
                create=False,
            )
        return self._store

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None

    def __enter__(self) -> "LogReader":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ── blob selection ────────────────────────────────────────

    def prefix_for(self, source: str = "") -> str:
        parts = [part for part in (self.config.prefix, source) if part]
        return "/".join(parts) + "/" if parts else ""

    def sources(self) -> list[str]:
        """Every source that has ever written, from the blob names alone."""
        start = len(self.prefix_for())
        found = {
            name[start:].split("/")[0]
            for name in self.store.list(self.prefix_for())
            if "/" in name[start:]
        }
        return sorted(found)

    def blobs_for(self, query: LogQuery) -> list[str]:
        """Blob names whose date partition overlaps the query's window."""
        names = self.store.list(self.prefix_for(query.source))
        selected = [
            name for name in names
            if name.endswith(".jsonl") and self._in_window(name, query)
        ]
        return sorted(selected)

    @staticmethod
    def _blob_date(name: str) -> datetime | None:
        """The date partition in <prefix>/<source>/<YYYY-MM-DD>/<instance>.jsonl."""
        parts = name.split("/")
        if len(parts) < 2:
            return None
        try:
            return datetime.strptime(parts[-2], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    @classmethod
    def _in_window(cls, name: str, query: LogQuery) -> bool:
        """Keep a blob unless its whole day falls outside the window.

        A blob with an unreadable date is kept: written by something that did
        not follow the layout, it is better surfaced and filtered per record
        than silently skipped.
        """
        day = cls._blob_date(name)
        if day is None:
            return True
        if query.since and day + timedelta(days=1) <= query.since:
            return False
        if query.until and day > query.until:
            return False
        return True

    # ── records ───────────────────────────────────────────────

    def read(self, query: LogQuery) -> tuple[list[dict[str, Any]], ReadReport]:
        """Matching records, oldest first, capped at `query.limit` most recent."""
        report = ReadReport()
        matches: list[dict[str, Any]] = []

        for name in self.blobs_for(query):
            report.blobs.append(name)
            for record in self._records(name, report):
                if query.matches(record):
                    matches.append(record)

        matches.sort(key=record_time)
        if query.limit:
            matches = matches[-query.limit:]
        return matches, report

    def _records(self, name: str, report: ReadReport) -> Iterator[dict[str, Any]]:
        try:
            text = self.store.download_text(name)
        except Exception:  # noqa: BLE001 - one unreadable blob, not a failed read
            report.unparsable += 1
            return
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            report.lines += 1
            try:
                record = json.loads(line)
            except ValueError:
                report.unparsable += 1
                continue
            if isinstance(record, dict):
                yield record


def summarise(records: Sequence[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Counts by level, by event and by source — the `--stats` view."""
    summary: dict[str, dict[str, int]] = {"level": {}, "event": {}, "source": {}}
    for record in records:
        for key in summary:
            value = str(record.get(key, "?"))
            summary[key][value] = summary[key].get(value, 0) + 1
    return summary
