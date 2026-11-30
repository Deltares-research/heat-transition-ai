"""Conversation memory for the agent API.

`ContextManager` holds one thread per session and decides how much of it an
agent run sees. The agents stay stateless: they take a `history` argument and
hand back the messages their run produced, and this package owns everything
in between.

    from src.context import ContextManager

    manager = ContextManager(max_turns=6)
    with manager.turn(session_id) as turn:
        response = agent.respond(prompt, history=turn.history)
        turn.record(response.messages)
"""

from src.context.manager import ContextManager, Turn, trim
from src.context.store import Conversation, ConversationStore, new_session_id

__all__ = [
    "ContextManager",
    "Conversation",
    "ConversationStore",
    "Turn",
    "new_session_id",
    "trim",
]
