"""`logs` - read back what the API wrote to Blob Storage.

    heat-cli logs                                  the last 100 lines of today
    heat-cli logs --since 2h --level WARNING       only what went wrong
    heat-cli logs --event "ask.*" --details        the agent calls, in full
    heat-cli logs --request-id 9f1c2a0b4d5e        one request, end to end
    heat-cli logs --follow                         tail as new records land
    heat-cli logs --stats                          counts by level and event

A record is one JSON object; the table shows the fields every record has and
`--details` adds the ones that vary by event (tokens, duration, tool calls).
`--json` prints the raw lines instead, for piping into jq.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table

from src.logs import LogQuery, LogReader, LogsConfig, parse_since, record_time, summarise

__all__ = ["add_parser", "run"]


LEVEL_STYLE = {
    "DEBUG": "dim",
    "INFO": "cyan",
    "WARNING": "yellow",
    "ERROR": "bold red",
    "CRITICAL": "bold white on red",
}

# Shown as columns; everything else is a detail field.
CORE_FIELDS = {"ts", "level", "source", "logger", "event", "message", "run"}

FOLLOW_INTERVAL = 3.0


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "logs",
        help="Browse the API logs stored in Blob Storage.",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--source",
        default="",
        help="component that wrote the records (api, check); default: all",
    )
    parser.add_argument(
        "--since",
        default="24h",
        help="duration (2h, 45m, 3d) or date (2026-11-29) to start from",
    )
    parser.add_argument("--until", default="", help="stop at this time (same formats)")
    parser.add_argument(
        "--level",
        default="DEBUG",
        help="minimum level: DEBUG, INFO, WARNING, ERROR, CRITICAL",
    )
    parser.add_argument("--event", default="", help="event name, globbable: 'ask.*'")
    parser.add_argument("--grep", default="", help="case-insensitive substring match")
    parser.add_argument("--request-id", default="", help="every record for one request")
    parser.add_argument(
        "--limit", type=int, default=100, help="most recent N records, 0 for all"
    )
    parser.add_argument(
        "--details", action="store_true", help="show the per-event fields too"
    )
    parser.add_argument("--json", action="store_true", help="raw JSONL, one per line")
    parser.add_argument(
        "--stats", action="store_true", help="counts by level, event and source"
    )
    parser.add_argument(
        "--follow", action="store_true", help=f"poll every {FOLLOW_INTERVAL:.0f}s for new records"
    )
    parser.set_defaults(handler=run)


def _query(args: argparse.Namespace) -> LogQuery:
    return LogQuery(
        source=args.source,
        since=parse_since(args.since),
        until=parse_since(args.until) if args.until else None,
        level=args.level,
        event=args.event,
        contains=args.grep,
        request_id=args.request_id,
        limit=max(0, args.limit),
    )


# ──────────────────────────────────────────────────────────────
# Rendering
# ──────────────────────────────────────────────────────────────

def _clock(record: dict[str, Any]) -> str:
    when = record_time(record).astimezone()
    return when.strftime("%m-%d %H:%M:%S")


def _details(record: dict[str, Any]) -> str:
    """The fields that vary by event, as `key=value`, longest last."""
    pairs = []
    for key, value in record.items():
        if key in CORE_FIELDS or key == "error":
            continue
        rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
        pairs.append((key, rendered))
    pairs.sort(key=lambda pair: len(pair[1]))
    return "  ".join(f"[dim]{key}=[/dim]{value}" for key, value in pairs)


def _render_records(
    console: Console, records: list[dict[str, Any]], details: bool
) -> None:
    table = Table(
        box=box.MINIMAL,
        expand=True,
        header_style="dim",
        padding=(0, 1),
        show_lines=details,
    )
    table.add_column("time", style="dim", no_wrap=True)
    table.add_column("level", no_wrap=True)
    table.add_column("event", style="magenta", no_wrap=True)
    table.add_column("message", ratio=1, overflow="fold")

    for record in records:
        level = str(record.get("level", "?"))
        message = str(record.get("message", ""))

        if details:
            extra = _details(record)
            if extra:
                message = f"{message}\n{extra}"
        if record.get("error"):
            trace = str(record["error"]).strip().splitlines()
            message = f"{message}\n[red]{trace[-1] if trace else ''}[/red]"
            if details:
                message = f"{message}\n[dim red]{chr(10).join(trace)}[/dim red]"

        table.add_row(
            _clock(record),
            f"[{LEVEL_STYLE.get(level, 'white')}]{level}[/{LEVEL_STYLE.get(level, 'white')}]",
            str(record.get("event", "")),
            message,
        )

    console.print(table)


def _render_stats(console: Console, records: list[dict[str, Any]]) -> None:
    summary = summarise(records)
    for dimension, counts in summary.items():
        if not counts:
            continue
        table = Table(title=f"by {dimension}", box=box.MINIMAL, title_justify="left")
        table.add_column(dimension, style="bold")
        table.add_column("records", justify="right")
        for name, count in sorted(counts.items(), key=lambda item: -item[1]):
            table.add_row(name, f"{count:,}")
        console.print(table)


# ──────────────────────────────────────────────────────────────
# Commands
# ──────────────────────────────────────────────────────────────

def _emit(
    console: Console, records: list[dict[str, Any]], args: argparse.Namespace
) -> None:
    if args.json:
        for record in records:
            console.print_json(json.dumps(record, ensure_ascii=False))
    else:
        _render_records(console, records, args.details)


def _follow(console: Console, reader: LogReader, args: argparse.Namespace) -> int:
    """Poll for records newer than the last one seen.

    The cursor is a timestamp rather than a blob offset, so it survives the
    midnight rollover and a second API instance starting up mid-tail.
    """
    query = _query(args)
    records, _ = reader.read(query)
    _emit(console, records, args)

    cursor = record_time(records[-1]) if records else (query.since or datetime.now(timezone.utc))
    console.print(f"[dim]following from {cursor.astimezone():%H:%M:%S} - ctrl-c to stop[/dim]")

    while True:
        time.sleep(FOLLOW_INTERVAL)
        query = _query(args)
        query.since = cursor
        query.limit = 0

        fresh, _ = reader.read(query)
        fresh = [record for record in fresh if record_time(record) > cursor]
        if fresh:
            _emit(console, fresh, args)
            cursor = record_time(fresh[-1])


def run(args: argparse.Namespace, console: Console) -> int:
    config = LogsConfig.load()
    console.print(f"[bold]logs[/bold]       {config.describe()}")

    with LogReader(config) as reader:
        if args.follow:
            try:
                return _follow(console, reader, args)
            except KeyboardInterrupt:
                console.print("\n[dim]stopped following[/dim]")
                return 0

        query = _query(args)
        window = f"{query.since.astimezone():%Y-%m-%d %H:%M}"
        console.print(
            f"[bold]window[/bold]     since {window}"
            + (f" until {query.until.astimezone():%Y-%m-%d %H:%M}" if query.until else "")
        )

        records, report = reader.read(query)

        if not records:
            console.print(
                f"\n[yellow]No records matched[/yellow] "
                f"({len(report.blobs)} blob(s), {report.lines:,} line(s) scanned)"
            )
            known = reader.sources()
            if known and args.source and args.source not in known:
                console.print(f"Known sources: {', '.join(known)}")
            return 0

        console.print()
        if args.stats:
            _render_stats(console, records)
        else:
            _emit(console, records, args)

        console.print(
            f"[dim]{len(records):,} of {report.lines:,} record(s) "
            f"from {len(report.blobs)} blob(s)[/dim]"
        )
        if report.unparsable:
            console.print(f"[yellow]{report.unparsable} unreadable line(s) skipped[/yellow]")
    return 0
