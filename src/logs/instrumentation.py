"""Optional: pydantic-ai's own telemetry, routed into the same blob log.

Why OpenTelemetry rather than a bespoke hook — pydantic-ai is instrumented with
OTel out of the box (``Agent.instrument_all()``), and emits a span per agent
run, per model request and per tool call, carrying the GenAI semantic
conventions: model name, token counts, finish reason, tool arguments. That is
exactly what ``AgentResponse`` cannot tell you, because it only describes the
call that succeeded.

**Logfire** is the framework that fits pydantic-ai best — same authors, one
line to enable (``logfire.instrument_pydantic_ai()``), and a UI built for
reading agent runs. It is a hosted product, but it does not have to be: with
``logfire.configure(send_to_logfire=False)`` it is a local OTel front end and
its spans still reach the processor below. Taking the OTel API directly, as
this module does, keeps the dependency optional and the logs in one place —
swap in Logfire the day you want the UI, and nothing here changes.

Nothing in this module is required. Without ``opentelemetry-sdk`` installed
(``uv add opentelemetry-sdk``) ``instrument_agents()`` logs why it did nothing
and returns False, and the API carries on with request-level logging only.
"""

from __future__ import annotations

import logging
from typing import Any

__all__ = ["instrument_agents", "SPAN_EVENT", "AGENT_SCOPES"]

log = logging.getLogger(__name__)

SPAN_EVENT = "agent.span"

# Only spans from these instrumentation scopes are logged. The tracer provider
# is global and shared: FastAPI emits its own spans on it (a span per request,
# per dependency and per serialisation), which would triple the log volume and
# duplicate what the API middleware already records in one line. Matched as a
# substring, so "pydantic_ai" catches the versioned scope names too.
AGENT_SCOPES = ("pydantic_ai", "pydantic-ai", "logfire.pydantic_ai")

# Span attributes worth promoting to top-level fields, so the CLI can filter on
# them without digging through the attribute bag.
_PROMOTED = {
    "gen_ai.request.model": "model",
    "gen_ai.system": "provider",
    "gen_ai.provider.name": "provider",
    "gen_ai.usage.input_tokens": "tokens_in",
    "gen_ai.usage.output_tokens": "tokens_out",
    "gen_ai.aggregated_usage.input_tokens": "tokens_in",
    "gen_ai.aggregated_usage.output_tokens": "tokens_out",
    "gen_ai.operation.name": "operation",
    "gen_ai.tool.name": "tool",
    "gen_ai.agent.name": "agent",
    "gen_ai.conversation.id": "conversation_id",
}

# Dropped before the rest of the attributes are kept: schema metadata and the
# tool/model parameter dumps, which are several KB of the same text on every
# single span and say nothing about the run that produced it.
_SKIPPED = (
    "logfire.json_schema",
    "logfire.span_type",
    "gen_ai.tool.definitions",
    "model_request_parameters",
    # The whole conversation again, on the run span. The per-request chat spans
    # already carry gen_ai.input.messages / gen_ai.output.messages.
    "pydantic_ai.all_messages",
)

# Prompts and retrieved passages arrive here in full (gen_ai.input.messages).
# Truncated per attribute for the same reason the API truncates its own
# previews: a log is for recognising a run, not for storing the corpus twice.
ATTRIBUTE_CHARS = 1000

# A span processor cannot be removed from a tracer provider once added, so a
# second call would log every span twice for the rest of the process. Lifespan
# runs once per app, but an app created twice in one process (tests, an ASGI
# reloader) would otherwise double the agent log.
_installed = False


def _is_agent_span(span: Any, scopes: tuple[str, ...]) -> bool:
    """Keep agent spans, drop everyone else's.

    Two ways in: the instrumentation scope is pydantic-ai's, or the span
    carries GenAI semantic-convention attributes. The second catches spans from
    any other model instrumentation (Logfire's, an OpenAI SDK's) without having
    to name it here.
    """
    scope = getattr(span.instrumentation_scope, "name", "") or ""
    if any(known in scope for known in scopes):
        return True
    return any(key.startswith("gen_ai.") for key in (span.attributes or ()))


def instrument_agents(
    service_name: str = "heat-transition-ai",
    scopes: tuple[str, ...] = AGENT_SCOPES,
) -> bool:
    """Send pydantic-ai spans to the logging handlers. True if it took effect.

    Imports live inside the function: this module is imported by the API at
    startup whether or not the OTel packages are installed, and a missing
    optional dependency should cost one log line, not an ImportError.
    """
    global _installed
    if _installed:
        return True

    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
    except ImportError:
        log.info(
            "agent tracing off: opentelemetry-sdk is not installed "
            "(uv add opentelemetry-sdk, or uv add logfire for the UI too)",
            extra={"event": "agent.tracing.skipped"},
        )
        return False

    try:
        from pydantic_ai import Agent
    except ImportError:
        log.info("agent tracing off: pydantic-ai not importable",
                 extra={"event": "agent.tracing.skipped"})
        return False

    class LoggingSpanProcessor(SpanProcessor):
        """Turns each finished span into one structured log record.

        on_end only, never on_start: a span is logged once, when its duration
        and token counts are actually known.
        """

        def on_end(self, span: ReadableSpan) -> None:
            if not _is_agent_span(span, scopes):
                return

            attributes: dict[str, Any] = dict(span.attributes or {})
            fields: dict[str, Any] = {
                "event": SPAN_EVENT,
                "span": span.name,
                "duration_ms": round((span.end_time - span.start_time) / 1e6, 1)
                if span.end_time and span.start_time
                else None,
                "trace_id": format(span.context.trace_id, "032x") if span.context else None,
            }
            for key, name in _PROMOTED.items():
                if key in attributes:
                    fields[name] = attributes.pop(key)
            for key in _SKIPPED:
                attributes.pop(key, None)
            if attributes:
                fields["attributes"] = {
                    key: str(value)[:ATTRIBUTE_CHARS] for key, value in attributes.items()
                }

            failed = span.status is not None and span.status.is_ok is False
            log.log(
                logging.ERROR if failed else logging.INFO,
                span.name,
                extra=fields,
            )

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        # Nobody has configured OTel (the default is a no-op provider), so this
        # process owns the global one. If Logfire configured it first, the
        # branch below adds our processor to theirs instead of fighting over it.
        provider = TracerProvider(
            resource=Resource.create({"service.name": service_name})
        )
        trace.set_tracer_provider(provider)

    provider.add_span_processor(LoggingSpanProcessor())
    Agent.instrument_all()
    _installed = True

    log.info("agent tracing on", extra={"event": "agent.tracing.enabled"})
    return True
