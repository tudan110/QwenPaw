"""Request credential for knowledge retrieval during automatic alarm analysis."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import secrets


HEADER = "X-QwenPaw-Alarm-Knowledge-Token"
ENV_KEY = "QWENPAW_REQUEST_ALARM_KNOWLEDGE_TOKEN"
QUERY_PATH = "/api/portal/knowledge-base/query"

current_token: ContextVar[str] = ContextVar(ENV_KEY, default="")
_active_tokens: set[str] = set()


@contextmanager
def automatic_alarm_knowledge():
    """Bind an opaque credential to the lifetime of the server's alarm run."""
    token = secrets.token_urlsafe(32)
    _active_tokens.add(token)
    context = current_token.set(token)
    owner = asyncio.current_task()
    if owner is not None:
        owner.add_done_callback(lambda _: _active_tokens.discard(token))
    try:
        yield
    finally:
        _active_tokens.discard(token)
        if current_token.get() == token:
            current_token.reset(context)


def is_active(token: str) -> bool:
    return token in _active_tokens
