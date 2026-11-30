"""Where conversations live between turns: a dict in this process.

Restart the API and every conversation is gone. That is a deliberate fit for
a service answering a handful of users at a time — no schema, no migration,
no extra round-trip per turn, and a session that outlives a deploy is worth
less here than the code it would take to keep it.

It stops being adequate the moment the API runs more than one worker or
instance, because a user's next turn can land on a process that has never
heard of them. `ConversationStore` is the only thing that would have to
change: swap the dict for Postgres behind the same four methods.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "Conversation",
    "ConversationStore",
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_TTL_SECONDS",
    "new_session_id",
]

# A conversation nobody has added to in this long is dropped the next time
# the store is touched. An hour outlasts a user stepping away for coffee; it
# does not outlast the working day.
DEFAULT_TTL_SECONDS = 3600

# Hard ceiling on live conversations, least-recently-used evicted first. Not
# a performance guard at this scale but a leak guard: without it, anything
# hitting /ask with a fresh id each time grows the dict until the process dies.
DEFAULT_MAX_SESSIONS = 64


def new_session_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Conversation:
    """One chat thread: the messages so far, and a lock over them."""

    session_id: str

    # Provider-native message objects, stored exactly as the agent handed them
    # back (pydantic-ai `ModelMessage`s today). Typed loosely so this module
    # stays free of the LLM library — `src.context.manager` is what reads into
    # them. Keeping them native is what makes replay lossless: tool calls and
    # their results survive the round-trip, so the model sees its own previous
    # searches rather than a prose summary of them.
    messages: list[Any] = field(default_factory=list)

    # User turns recorded, i.e. how many times this conversation has been
    # answered. Not derived from `messages` because a turn spans a variable
    # number of them (one per tool round-trip).
    turns: int = 0

    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # Serialises the turns of this conversation. Two browser tabs on one
    # session would otherwise read the same history, run concurrently, and
    # write back interleaved messages — leaving a tool call with no result
    # after it, which the next run sends to the model as a malformed history.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, messages: list[Any]) -> None:
        """Append one completed turn's messages."""
        if not messages:
            return
        self.messages.extend(messages)
        self.turns += 1
        self.updated_at = time.time()

    def summary(self) -> dict[str, Any]:
        """What the API reports about this conversation — never its contents.

        Deliberately metadata only: the transcript is the user's, and an
        endpoint that hands it back on a guessed session id is a disclosure
        bug waiting for someone to enumerate ids.
        """
        return {
            "session_id": self.session_id,
            "turns": self.turns,
            "messages": len(self.messages),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ConversationStore:
    """A TTL + LRU dict of conversations, safe to share across threads."""

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._conversations: OrderedDict[str, Conversation] = OrderedDict()

        # Guards the dict itself only, and is never held across an agent run —
        # that is what `Conversation.lock` is for. Holding this one for the
        # length of a model call would serialise every user behind one.
        self._lock = threading.Lock()

    def get_or_create(self, session_id: str | None = None) -> Conversation:
        """The conversation under `session_id`, started if it is new or expired.

        A `None` or unknown id yields a fresh conversation rather than an
        error: the first turn of a chat has no id to send, and a user whose
        session expired mid-coffee should get a new thread, not a 404.
        """
        with self._lock:
            self._evict()
            if session_id:
                conversation = self._conversations.get(session_id)
                if conversation is not None:
                    self._conversations.move_to_end(session_id)
                    return conversation
            else:
                session_id = new_session_id()

            conversation = Conversation(session_id=session_id)
            self._conversations[session_id] = conversation
            self._trim()
            return conversation

    def get(self, session_id: str) -> Conversation | None:
        with self._lock:
            self._evict()
            conversation = self._conversations.get(session_id)
            if conversation is not None:
                self._conversations.move_to_end(session_id)
            return conversation

    def delete(self, session_id: str) -> bool:
        """Forget a conversation. True if there was one to forget."""
        with self._lock:
            return self._conversations.pop(session_id, None) is not None

    def __len__(self) -> int:
        with self._lock:
            self._evict()
            return len(self._conversations)

    # ── internals: callers already hold self._lock ──────────────────

    def _evict(self) -> None:
        """Drop conversations idle past the TTL."""
        if self.ttl_seconds <= 0:
            return
        cutoff = time.time() - self.ttl_seconds
        stale = [
            session_id
            for session_id, conversation in self._conversations.items()
            if conversation.updated_at < cutoff
        ]
        for session_id in stale:
            del self._conversations[session_id]

    def _trim(self) -> None:
        """Evict least-recently-used conversations down to the ceiling."""
        if self.max_sessions <= 0:
            return
        while len(self._conversations) > self.max_sessions:
            self._conversations.popitem(last=False)
