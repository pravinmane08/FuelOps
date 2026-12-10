"""Fail-closed resolution for ambiguous PostgreSQL commits.

This helper never replays a command. The lookup must use the original
scoped idempotency key against the authoritative database.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


class AmbiguousCommitUnresolved(RuntimeError):
    """No committed result is visible for the original idempotency key."""


def resolve_ambiguous_commit(lookup: Callable[[], T | None]) -> T:
    """Return the recorded result, or fail closed without command replay."""
    result = lookup()
    if result is None:
        raise AmbiguousCommitUnresolved(
            "no committed result found; command replay is not authorized"
        )
    return result
