"""Deciding what an agent run gets to see of the conversation so far.

The whole transcript is kept (see `src.context.store`); only a slice of it is
sent to the model. Two rules, cheapest first:

1. **Last N turns.** Older exchanges fall out of the window entirely.
2. **Tool results from the last M turns only.** Older tool calls keep their
   call and a one-line stub in place of the payload.

Rule 2 is the one that matters here. A RAG turn carries K full passages back
as a tool result, so five turns of chat is five times K passages of
already-read prose riding along in every subsequent request — the largest
thing in the context and the least useful, since the model already wrote its
answer from it. Eliding the payload while keeping the call leaves the model
knowing it searched, what it searched for, and which chunks came back, at a
few dozen tokens instead of a few thousand.

Nothing is summarised and nothing is counted in tokens: no extra model call
per turn, no tokeniser, no second failure mode on the hot path. If
conversations start running long enough that N turns of prose is itself the
problem, a rolling summary is the next thing to add.
"""

from __future__ import annotations

import dataclasses
from contextlib import contextmanager
from typing import Any, Iterator

from pydantic_ai.messages import ToolReturnPart, UserPromptPart

from src.context.store import (
    DEFAULT_MAX_SESSIONS,
    DEFAULT_TTL_SECONDS,
    Conversation,
    ConversationStore,
)

__all__ = ["ContextManager", "Turn", "trim"]

# Exchanges replayed to the model. Six is roughly where a user stops expecting
# to be remembered anyway, and it bounds the request regardless of how long
# someone leaves a tab open.
DEFAULT_MAX_TURNS = 6

# Turns whose tool results survive in full. One means the turn just answered:
# enough for "and what about the second one you mentioned?" to resolve against
# the actual passages rather than against the model's paraphrase of them.
DEFAULT_KEEP_TOOL_RESULTS = 1


def _turn_starts(messages: list[Any]) -> list[int]:
    """Index of each message that opens a turn, i.e. carries a user prompt.

    Tool results come back as `ToolReturnPart`s inside a request, not as user
    prompts, so a multi-search turn still counts as one turn.
    """
    return [
        index
        for index, message in enumerate(messages)
        if any(
            isinstance(part, UserPromptPart) for part in getattr(message, "parts", [])
        )
    ]


def _window_start(starts: list[int], keep: int, total: int) -> int:
    """First message index of the last `keep` turns.

    `keep <= 0` means keep nothing, which is `total` — an empty slice, and for
    the tool-result boundary, "elide every payload".
    """
    if keep <= 0:
        return total
    if len(starts) <= keep:
        return 0
    return starts[-keep]


def _stub(content: Any) -> str:
    """What replaces an elided tool payload.

    Names the chunks so the model can tell whether a fresh search would cover
    new ground, and says plainly that the text is gone rather than letting the
    model read an empty result as "the search found nothing".
    """
    if isinstance(content, list):
        chunk_ids = [
            row["chunk_id"]
            for row in content
            if isinstance(row, dict) and row.get("chunk_id")
        ]
        if chunk_ids:
            return (
                f"[{len(content)} passages were returned here earlier in this "
                f"conversation and have been dropped to save context: "
                f"{', '.join(chunk_ids)}. The text is no longer available — "
                f"search again if you need it.]"
            )
        return (
            f"[{len(content)} results were returned here earlier in this "
            f"conversation and have been dropped to save context.]"
        )
    return (
        "[A result was returned here earlier in this conversation and has "
        "been dropped to save context.]"
    )


def _elide(message: Any) -> Any:
    """`message` with its tool payloads stubbed out, or unchanged if it has none.

    The `ToolReturnPart` itself stays: drop it and the `ToolCallPart` in the
    preceding response is left dangling, which most providers reject outright.
    `dataclasses.replace` rather than mutation — these objects are the stored
    transcript, and trimming must not destroy what it only meant to shrink.
    """
    parts = getattr(message, "parts", None)
    if not parts or not any(isinstance(part, ToolReturnPart) for part in parts):
        return message
    return dataclasses.replace(
        message,
        parts=[
            dataclasses.replace(part, content=_stub(part.content))
            if isinstance(part, ToolReturnPart)
            else part
            for part in parts
        ],
    )


def trim(
    messages: list[Any],
    max_turns: int = DEFAULT_MAX_TURNS,
    keep_tool_results: int = DEFAULT_KEEP_TOOL_RESULTS,
) -> list[Any]:
    """The slice of `messages` worth replaying, with old payloads elided.

    `max_turns <= 0` replays everything. Note that system instructions are not
    in here: the agents set `instructions=` rather than a system prompt, which
    pydantic-ai re-applies per run instead of storing in the history — so a
    replayed conversation can never accumulate stale copies of them.
    """
    starts = _turn_starts(messages)
    if not starts:
        return list(messages)

    first = (
        0
        if max_turns <= 0 or len(starts) <= max_turns
        else starts[-max_turns]
    )
    verbatim = _window_start(starts, keep_tool_results, len(messages))

    return [
        message if index >= verbatim else _elide(message)
        for index, message in enumerate(messages[first:], start=first)
    ]


@dataclasses.dataclass
class Turn:
    """One exchange in progress: what the agent is given, and where its
    output goes back.

    Handed out by `ContextManager.turn()`, which holds the conversation's lock
    for as long as this object is alive.
    """

    conversation: Conversation
    history: list[Any]

    @property
    def session_id(self) -> str:
        return self.conversation.session_id

    @property
    def index(self) -> int:
        """1-based position of this turn in the conversation."""
        return self.conversation.turns + 1

    def record(self, messages: list[Any] | None) -> None:
        """Persist what the run produced — the native messages off the result.

        Called only on success: an agent that raised leaves the conversation
        exactly as it was, so a failed turn is not replayed as context for the
        retry.
        """
        self.conversation.record(list(messages or []))


class ContextManager:
    """Conversation memory for the API: hold the thread, hand out the window.

    One instance per process, shared across requests. The agent stays
    stateless — it is a single cached instance serving every user, so the only
    safe place for per-user state is here.
    """

    def __init__(
        self,
        max_turns: int = DEFAULT_MAX_TURNS,
        keep_tool_results: int = DEFAULT_KEEP_TOOL_RESULTS,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
    ) -> None:
        self.max_turns = max_turns
        self.keep_tool_results = keep_tool_results
        self.store = ConversationStore(
            ttl_seconds=ttl_seconds, max_sessions=max_sessions
        )

    @contextmanager
    def turn(self, session_id: str | None = None) -> Iterator[Turn]:
        """Open a turn on `session_id`, starting the conversation if it is new.

        The conversation's lock is held for the body — i.e. across the whole
        agent run, seconds of it — so concurrent turns on one session queue up
        rather than interleaving their messages. Different sessions never
        contend.

            with manager.turn(session_id) as turn:
                response = agent.respond(prompt, history=turn.history)
                turn.record(response.messages)
        """
        conversation = self.store.get_or_create(session_id)
        with conversation.lock:
            yield Turn(
                conversation=conversation,
                history=trim(
                    conversation.messages,
                    max_turns=self.max_turns,
                    keep_tool_results=self.keep_tool_results,
                ),
            )

    def get(self, session_id: str) -> Conversation | None:
        return self.store.get(session_id)

    def reset(self, session_id: str) -> bool:
        """Forget a conversation — the "new chat" button. True if one existed."""
        return self.store.delete(session_id)
