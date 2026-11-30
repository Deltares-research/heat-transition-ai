"""`chat` - start the API and talk to the agent in the terminal.

Boots `apps.api` with uvicorn on loopback, waits for `/health`, then runs a
Rich chat loop against `POST /ask` — so what you see here is exactly what the
webapp sees, agent selection (`AGENT`) and all. The server is shut down again
on exit.

Point `--url` at an already-running API to skip the subprocess entirely.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests
from rich import box
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from src.agent import AGENT_ENV_VAR
from src.agent.basic_rag.agent import LANGUAGE_ENV_VAR

__all__ = ["add_parser", "run"]

ROOT = Path(__file__).parents[2]
API_TARGET = "apps.api:app"
DEFAULT_LOG_PATH = ROOT / "logs" / "api-chat.log"

# The agent call is one embedding round-trip plus one LLM completion; a slow
# model on a cold connection can sit well past a default 60s client timeout.
ASK_TIMEOUT = 300

QUIT_WORDS = {"exit", "quit", ":q", "q"}

HELP = """\
[bold]commands[/bold]
  [cyan]/refs[/cyan]    show or hide the full source quotes
  [cyan]/new[/cyan]     forget the conversation and start a fresh one
  [cyan]/clear[/cyan]   clear the screen (the conversation is kept)
  [cyan]/help[/cyan]    this list
  [cyan]exit[/cyan]     quit (Ctrl-C and Ctrl-D work too)"""

# Rich already falls back to ASCII boxes on a legacy console; these are the
# few glyphs we print ourselves, so they need the same treatment.
FANCY = {"prompt": "❯", "bullet": "▸", "up": "↑", "down": "↓", "dot": "·"}
PLAIN = {"prompt": ">", "bullet": "-", "up": "in", "down": "out", "dot": "|"}


class ChatPrompt(Prompt):
    """Rich's prompt with the trailing ``": "`` dropped — this is a chat
    caret, not a form field."""

    prompt_suffix = " "


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "chat",
        help="Start the API and chat with the agent in a terminal UI.",
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--port", type=int, default=8000, help="port to serve the API on")
    parser.add_argument("--host", default="127.0.0.1", help="interface to bind")
    parser.add_argument(
        "--url",
        default=None,
        help="talk to an API already running here instead of starting one",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=60.0,
        help="seconds to wait for /health before giving up",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=DEFAULT_LOG_PATH,
        help="where the API subprocess writes its log",
    )
    parser.add_argument(
        "--quotes",
        action="store_true",
        help="show the full source quote under every reference",
    )
    parser.set_defaults(handler=run)


# ──────────────────────────────────────────────────────────────
# API subprocess
# ──────────────────────────────────────────────────────────────

def _healthy(url: str, timeout: float = 1.0) -> bool:
    try:
        return requests.get(f"{url}/health", timeout=timeout).status_code == 200
    except requests.RequestException:
        return False


def _start_api(args: argparse.Namespace, url: str, console: Console) -> subprocess.Popen:
    """Launch uvicorn, with its own output tucked into a log file."""
    args.log_file.parent.mkdir(parents=True, exist_ok=True)
    log = args.log_file.open("w", encoding="utf-8")

    process = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", API_TARGET,
            "--host", args.host, "--port", str(args.port),
            "--log-level", "warning",
        ],
        cwd=ROOT,
        stdout=log,
        stderr=subprocess.STDOUT,
    )

    deadline = time.perf_counter() + args.startup_timeout
    with console.status(f"[dim]starting the api on {url}[/dim]", spinner="dots"):
        while time.perf_counter() < deadline:
            if _healthy(url):
                return process
            if process.poll() is not None:
                break
            time.sleep(0.3)

    process.terminate()
    tail = "".join(args.log_file.read_text(encoding="utf-8").splitlines(keepends=True)[-15:])
    raise RuntimeError(
        f"The API did not come up on {url} within {args.startup_timeout:.0f}s.\n\n"
        f"{tail.strip() or f'(nothing logged to {args.log_file})'}"
    )


def _stop_api(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


# ──────────────────────────────────────────────────────────────
# Rendering
# ──────────────────────────────────────────────────────────────

def _banner(console: Console, url: str, glyph: dict[str, str], spawned: bool) -> None:
    agent = os.environ.get(AGENT_ENV_VAR, "?")
    language = os.environ.get(LANGUAGE_ENV_VAR, "?")
    where = "started here" if spawned else "already running"

    title = Text("heat-transition-ai", style="bold cyan")
    detail = Text.assemble(
        ("agent ", "dim"), (agent, "bold"),
        ("  " + glyph["dot"] + "  ", "dim"),
        ("language ", "dim"), (language, "bold"),
        ("  " + glyph["dot"] + "  ", "dim"),
        ("api ", "dim"), (url, "bold"), (f" ({where})", "dim"),
    )

    console.print()
    console.print(
        Panel(
            Group(title, detail),
            box=box.ROUNDED,
            border_style="cyan",
            padding=(1, 3),
            expand=False,
        )
    )
    console.print("  [dim]ask a question, or /help for commands[/dim]")


def _usage_line(payload: dict[str, Any], elapsed: float, glyph: dict[str, str]) -> str:
    usage = payload.get("token_usage") or []
    tokens_in = sum(item.get("tokens_in", 0) for item in usage)
    tokens_out = sum(item.get("tokens_out", 0) for item in usage)
    if not usage:
        return f"{elapsed:.1f}s"
    return (
        f"{glyph['up']} {tokens_in:,}  {glyph['down']} {tokens_out:,}"
        f"  {glyph['dot']}  {elapsed:.1f}s"
    )


def _render_answer(
    console: Console, payload: dict[str, Any], elapsed: float, glyph: dict[str, str]
) -> None:
    console.print(
        Panel(
            Markdown(payload.get("agent_response") or "*(empty response)*"),
            box=box.ROUNDED,
            border_style="green",
            padding=(1, 2),
            title="[bold green]answer[/bold green]",
            title_align="left",
            subtitle=f"[dim]{_usage_line(payload, elapsed, glyph)}[/dim]",
            subtitle_align="right",
        )
    )


def _render_reasoning(console: Console, steps: list[str], glyph: dict[str, str]) -> None:
    if not steps:
        return
    body = "\n".join(f"[dim]{glyph['bullet']}[/dim] {step}" for step in steps)
    console.print(
        Panel(body, box=box.MINIMAL, border_style="dim", title="[dim]reasoning[/dim]",
              title_align="left", padding=(0, 2))
    )


def _render_tools(console: Console, calls: list[dict[str, Any]]) -> None:
    if not calls:
        return
    table = Table(box=box.MINIMAL, expand=True, header_style="dim", padding=(0, 1))
    table.add_column("tool", style="bold magenta", ratio=1, overflow="fold")
    table.add_column("arguments", style="dim", ratio=2, overflow="fold")
    for call in calls:
        table.add_row(call.get("name", "?"), str(call.get("arguments") or {}))
    console.print(table)


def _render_references(
    console: Console, references: list[dict[str, Any]], quotes: bool
) -> None:
    if not references:
        console.print("  [dim]no sources returned[/dim]\n")
        return

    table = Table(
        box=box.MINIMAL,
        expand=True,
        header_style="dim",
        padding=(0, 1),
        show_lines=quotes,
        title="[dim]sources[/dim]",
        title_justify="left",
    )
    table.add_column("#", style="dim", width=2, justify="right")
    table.add_column("document", style="bold", ratio=2, overflow="fold")
    table.add_column("chunk", style="dim cyan", ratio=1, overflow="fold")

    for index, reference in enumerate(references, start=1):
        title = reference.get("title") or reference.get("doc_id") or "?"
        quote = (reference.get("quote") or "").strip().replace("\n", " ")
        if quotes and quote:
            title = f"{title}\n[dim italic]{quote}[/dim italic]"
        elif quote:
            snippet = quote[:110] + ("..." if len(quote) > 110 else "")
            title = f"{title}\n[dim italic]{snippet}[/dim italic]"
        table.add_row(str(index), title, reference.get("chunk_id", ""))

    console.print(table)


def _render_error(console: Console, message: str) -> None:
    console.print(
        Panel(message, box=box.ROUNDED, border_style="red",
              title="[bold red]error[/bold red]", title_align="left", padding=(0, 2))
    )


# ──────────────────────────────────────────────────────────────
# Chat loop
# ──────────────────────────────────────────────────────────────

def _ask(
    url: str, prompt: str, session_id: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """The agent's response payload, or a message explaining why there isn't one.

    `session_id` is None on the first question; the API mints one and returns
    it on the payload, which the loop quotes back on every turn after.
    """
    try:
        response = requests.post(
            f"{url}/ask",
            json={"prompt": prompt, "session_id": session_id},
            timeout=ASK_TIMEOUT,
        )
    except requests.Timeout:
        return None, f"The agent did not answer within {ASK_TIMEOUT}s."
    except requests.RequestException as exc:
        return None, f"Could not reach the API: {exc}"

    if response.status_code != 200:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        return None, f"[bold]HTTP {response.status_code}[/bold]\n{detail}"

    return response.json(), None


def _forget(url: str, session_id: str | None) -> None:
    """Tell the API to drop the conversation. Best effort: it expires anyway."""
    if not session_id:
        return
    try:
        requests.delete(f"{url}/sessions/{session_id}", timeout=10)
    except requests.RequestException:
        pass


def _chat_loop(console: Console, url: str, args: argparse.Namespace,
               glyph: dict[str, str]) -> None:
    quotes = args.quotes
    session_id: str | None = None

    while True:
        console.print()
        try:
            prompt = ChatPrompt.ask(
                f"[bold cyan]{glyph['prompt']}[/bold cyan]", console=console
            )
        except (EOFError, KeyboardInterrupt):
            break

        prompt = prompt.strip()
        if not prompt:
            continue
        if prompt.lower() in QUIT_WORDS:
            break
        if prompt == "/help":
            console.print(HELP)
            continue
        if prompt == "/clear":
            console.clear()
            continue
        if prompt == "/new":
            _forget(url, session_id)
            session_id = None
            console.print("  [dim]conversation forgotten — starting fresh[/dim]")
            continue
        if prompt == "/refs":
            quotes = not quotes
            console.print(f"  [dim]full quotes {'on' if quotes else 'off'}[/dim]")
            continue

        console.print()
        started = time.perf_counter()
        try:
            with console.status("[dim]thinking[/dim]", spinner="dots"):
                payload, error = _ask(url, prompt, session_id)
        except KeyboardInterrupt:
            console.print("  [yellow]cancelled[/yellow]")
            continue
        elapsed = time.perf_counter() - started

        if error or payload is None:
            _render_error(console, error or "No response.")
            continue

        # Always take the id off the response: the API hands back a new one
        # if ours had expired, and holding the stale value would start every
        # subsequent turn from scratch without ever saying so.
        session_id = payload.get("session_id") or session_id

        _render_reasoning(console, payload.get("reasoning_steps") or [], glyph)
        _render_tools(console, payload.get("tool_calls") or [])
        _render_answer(console, payload, elapsed, glyph)
        _render_references(console, payload.get("references") or [], quotes)


def run(args: argparse.Namespace, console: Console) -> int:
    url = (args.url or f"http://{args.host}:{args.port}").rstrip("/")
    glyph = PLAIN if console.legacy_windows else FANCY

    process: subprocess.Popen | None = None
    if args.url:
        if not _healthy(url):
            raise ConnectionError(f"No API answering /health at {url}.")
    elif _healthy(url):
        console.print(f"[dim]reusing the api already listening on {url}[/dim]")
    else:
        process = _start_api(args, url, console)

    try:
        _banner(console, url, glyph, spawned=process is not None)
        _chat_loop(console, url, args, glyph)
    finally:
        if process is not None:
            _stop_api(process)

    console.print("\n[dim]bye[/dim]")
    return 0
