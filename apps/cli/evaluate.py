"""`eval` - run the aiops RAG-quality eval and render the report.

Same work as `python -m aiops.run_eval`, rendered with Rich instead of plain
text: a progress bar over the golden dataset (one agent call plus one judge
call per question), then a per-question table of the judge's metrics. The
exit code matches the plain runner, so either can gate CI.
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from aiops.run_eval import (
    DEFAULT_DATASET,
    DEFAULT_REPORT,
    MIN_SCORE,
    load_dataset,
    mean_score,
)
from aiops.run_eval import run as run_eval
from src.agent import AGENT_ENV_VAR

__all__ = ["add_parser", "run"]

# `score()` returns "faithfulness=0.90 | answer_relevancy=0.85 | ... | prose".
_METRIC_RE = re.compile(r"(\w+)=([01](?:\.\d+)?)")

STAGE_LABELS = {"asking": "asking agent", "scoring": "judging"}


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "eval",
        help="Run the aiops RAG-quality eval over the golden dataset.",
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--dataset", type=Path, default=DEFAULT_DATASET, help="golden dataset (jsonl)"
    )
    parser.add_argument(
        "--report", type=Path, default=DEFAULT_REPORT, help="where to write report.json"
    )
    parser.add_argument(
        "--agent",
        default=None,
        help=f"registered agent to evaluate (default: the {AGENT_ENV_VAR} env var)",
    )
    parser.set_defaults(handler=run)


def _score_style(value: float) -> str:
    if value >= 0.8:
        return "green"
    if value >= MIN_SCORE:
        return "yellow"
    return "red"


def _cell(value: float | None) -> str:
    if value is None:
        return "[dim]-[/dim]"
    return f"[{_score_style(value)}]{value:.2f}[/{_score_style(value)}]"


def _reasoning(scoring: str) -> str:
    """The judge's one-line justification: whatever follows the metrics."""
    tail = scoring.rsplit("|", 1)[-1].strip()
    return "" if _METRIC_RE.search(tail) else tail


def _render_report(console: Console, rows: list[dict], report_path: str) -> int:
    table = Table(
        title="RAG quality per question",
        box=box.SIMPLE_HEAVY,
        show_lines=True,
        expand=True,
        title_style="bold",
        header_style="bold dim",
    )
    table.add_column("question", ratio=1, overflow="fold")
    table.add_column("faith", justify="right", width=6)
    table.add_column("answer", justify="right", width=6)
    table.add_column("context", justify="right", width=7)
    table.add_column("mean", justify="right", width=6)

    failed = 0
    for row in rows:
        metrics = {name: float(value) for name, value in _METRIC_RE.findall(row["scoring"])}
        mean = mean_score(row["scoring"])
        if mean is None or mean < MIN_SCORE:
            failed += 1

        question = row["question"]
        reasoning = _reasoning(row["scoring"])
        if reasoning:
            question = f"{question}\n[dim italic]{reasoning}[/dim italic]"

        table.add_row(
            question,
            _cell(metrics.get("faithfulness")),
            _cell(metrics.get("answer_relevancy")),
            _cell(metrics.get("context_relevancy")),
            f"[bold]{_cell(mean)}[/bold]",
        )

    console.print()
    console.print(table)

    passed = len(rows) - failed
    style = "green" if not failed else "red"
    console.print(
        Panel(
            f"[{style}]{passed}/{len(rows)}[/{style}] questions at or above "
            f"{MIN_SCORE:.2f}\n[dim]report written to {report_path}[/dim]",
            box=box.ROUNDED,
            border_style=style,
            expand=False,
        )
    )
    return 1 if failed else 0


def run(args: argparse.Namespace, console: Console) -> int:
    agent_name = args.agent or os.environ.get(AGENT_ENV_VAR, "[dim]unset[/dim]")
    console.print(f"[bold]agent[/bold]      {agent_name}")
    console.print(f"[bold]dataset[/bold]    {args.dataset}")
    console.print(f"[bold]report[/bold]     {args.report}")

    total = len(load_dataset(args.dataset))
    if not total:
        console.print(f"\n[red]No questions in {args.dataset}[/red]")
        return 1

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("evaluating", total=total)

        def on_progress(question: str, stage: str) -> None:
            if stage == "done":
                progress.advance(task)
            else:
                label = STAGE_LABELS.get(stage, stage)
                progress.update(task, description=f"{label} [dim]{question[:46]}[/dim]")

        rows = run_eval(args.dataset, args.report, args.agent, on_progress=on_progress)

    return _render_report(console, rows, str(args.report))
