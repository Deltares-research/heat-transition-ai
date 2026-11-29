"""FastAPI app exposing the agent in ``src/agent`` over HTTP.

Run:
    python -m apps.api               # uvicorn on :8000
    uvicorn apps.api:app --reload    # dev server with reload

Every request is logged as a structured record and shipped to Blob Storage by
``src.logs`` — see `heat-cli logs` for reading them back.
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from src.agent import AGENT_ENV_VAR, AgentResponse, BaseAgent
from src.agent import get_agent as build_agent
from src.logs import (
    bind_request_id,
    get_logger,
    instrument_agents,
    setup_logging,
    shutdown_logging,
)

__all__ = ["app"]

log = get_logger("apps.api")

# Names this service's log blobs: <prefix>/api/<date>/<instance>.jsonl.
LOG_SOURCE = os.environ.get("LOG_SOURCE", "api")
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# Prompts and answers are logged truncated: enough to recognise a conversation
# when reading the logs, far short of storing the corpus back into them.
PREVIEW_CHARS = 500

# Liveness polling would otherwise be most of the log. Failures still surface:
# a non-2xx response is logged whatever the path.
QUIET_PATHS = {"/health"}

# The webapp talks to this API directly (CORS) when not run behind Vite's dev
# proxy, e.g. `vite preview` or a separately hosted build.
CORS_ORIGINS = os.environ.get(
    "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
).split(",")


class AskRequest(BaseModel):
    prompt: str = Field(..., min_length=1)


@lru_cache(maxsize=1)
def get_agent() -> BaseAgent:
    """The agent named by the AGENT env var (.env locally, app settings in
    Azure), built once and reused — everything below is agnostic to which
    agent is behind it."""
    return build_agent()


def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + f"... (+{len(text) - limit})"


def _status_level(status: int) -> int:
    """Log level for an HTTP status: 5xx is ours, 4xx is theirs, 2xx is noise."""
    if status >= 500:
        return logging.ERROR
    if status >= 400:
        return logging.WARNING
    return logging.INFO


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the log stream before the first request, flush it after the last.

    Closing the handler on shutdown is what makes the last few seconds of a
    deploy legible: the queue is drained and uploaded instead of dying with
    the process.
    """
    handler = setup_logging(source=LOG_SOURCE, level=LOG_LEVEL)
    instrument_agents()

    log.info(
        "api started",
        extra={
            "event": "api.started",
            "agent": os.environ.get(AGENT_ENV_VAR, "?"),
            "blob": handler.sink.blob_name() if handler else None,
        },
    )
    try:
        yield
    finally:
        log.info("api stopping", extra={"event": "api.stopping"})
        shutdown_logging()


app = FastAPI(title="heat-transition-ai agent API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def log_requests(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """One record per request, and an id tying it to whatever it logged.

    The id is echoed back as `x-request-id`, so a user reporting a bad answer
    hands you the one string that finds every line behind it:
    `heat-cli logs --request-id <id>`.
    """
    request_id = bind_request_id(request.headers.get("x-request-id"))
    started = time.perf_counter()
    base = {
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "client": request.client.host if request.client else None,
    }

    try:
        response = await call_next(request)
    except Exception:
        log.exception(
            f"{request.method} {request.url.path} raised",
            extra={
                **base,
                "event": "http.error",
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )
        raise

    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    response.headers["x-request-id"] = request_id

    if response.status_code >= 400 or request.url.path not in QUIET_PATHS:
        log.log(
            _status_level(response.status_code),
            f"{request.method} {request.url.path} -> {response.status_code}",
            extra={
                **base,
                "event": "http.request",
                "status": response.status_code,
                "duration_ms": duration_ms,
            },
        )
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/ask", response_model=AgentResponse)
def ask(request: AskRequest) -> AgentResponse:
    agent = get_agent()
    agent_name = type(agent).__name__

    log.info(
        "ask",
        extra={
            "event": "ask.started",
            "agent": agent_name,
            "prompt": _preview(request.prompt),
            "prompt_chars": len(request.prompt),
        },
    )

    started = time.perf_counter()
    try:
        response = agent.respond(request.prompt)
    except NotImplementedError as exc:
        log.warning(
            "no agent wired up",
            extra={"event": "ask.unimplemented", "agent": agent_name},
        )
        raise HTTPException(
            status_code=501,
            detail="No concrete agent is wired up yet — BaseAgent.respond() is abstract.",
        ) from exc
    except Exception:
        log.exception(
            "ask failed",
            extra={
                "event": "ask.failed",
                "agent": agent_name,
                "prompt": _preview(request.prompt),
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )
        raise

    usage = response.token_usage or []
    log.info(
        "answered",
        extra={
            "event": "ask.completed",
            "agent": agent_name,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "prompt": _preview(request.prompt),
            "answer": _preview(response.agent_response),
            "answer_chars": len(response.agent_response or ""),
            "tokens_in": sum(item.tokens_in for item in usage),
            "tokens_out": sum(item.tokens_out for item in usage),
            "tool_calls": [call.name for call in response.tool_calls or []],
            "references": len(response.references or []),
        },
    )
    return response
