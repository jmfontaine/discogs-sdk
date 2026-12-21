"""Request budgets: caps on the network attempts one client sends inside a scope."""

from __future__ import annotations

import threading
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

# Budgets open in the current execution context, outermost first, as
# (owner, budget) pairs, where owner is the client's budget key: an object only
# that client holds, so a context outliving the client never limits another one
# that happens to reuse its id(). A ContextVar, like the cache scopes, so one task's or
# thread's scope never limits another's requests; a task or a copied context
# started inside a scope holds the same budget objects and so draws from them.
_BUDGETS: ContextVar[tuple[tuple[object, RequestBudget], ...]] = ContextVar(
    "discogs_sdk_request_budgets", default=()
)
# One lock for every budget, so an attempt is charged to all the budgets over it
# at once, or to none: two threads sharing a budget can never both take its last
# attempt, nor can one take it from an outer budget and the other from an inner.
_LOCK = threading.Lock()


class RequestBudget:
    """A cap on the network attempts a client sends inside one scope.

    Every network attempt costs one, a retry or a failed connection included; a
    cache hit and a request ``cache_only()`` refuses cost nothing. An attempt is
    charged just before it is sent, so ``used`` also counts one that was then
    cancelled or interrupted before its response arrived.
    """

    __slots__ = ("_limit", "_used")

    def __init__(self, limit: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError(f"limit must be an int, got {type(limit).__name__}")
        if limit < 0:
            raise ValueError(f"limit must be at least 0, got {limit}")
        self._limit = limit
        self._used = 0

    @property
    def limit(self) -> int:
        """Network attempts the scope allows."""
        return self._limit

    @property
    def used(self) -> int:
        """Network attempts charged to this budget so far."""
        return self._used

    @property
    def remaining(self) -> int:
        """Network attempts this budget still allows."""
        return self._limit - self._used

    def __repr__(self) -> str:
        return f"RequestBudget(limit={self._limit}, used={self._used})"


@contextmanager
def budget_scope(owner: object, limit: int) -> Generator[RequestBudget]:
    """Open a budget of *limit* attempts for the client whose budget key is *owner*."""
    budget = RequestBudget(limit)
    token = _BUDGETS.set((*_BUDGETS.get(), (owner, budget)))
    try:
        yield budget
    finally:
        _BUDGETS.reset(token)


def open_budgets(owner: object) -> list[RequestBudget]:
    """The budgets open for *owner* in the current context, outermost first."""
    return [budget for key, budget in _BUDGETS.get() if key is owner]


def exhausted_budget(owner: object) -> RequestBudget | None:
    """The outermost budget open for *owner* with no attempt left, if any.

    A check only: nothing is charged, and the answer can change before the next
    ``charge_attempt()``, which decides.
    """
    for key, budget in _BUDGETS.get():
        if key is owner and budget.remaining <= 0:
            return budget
    return None


def charge_attempt(owner: object) -> RequestBudget | None:
    """Charge one attempt to every budget open for *owner*.

    Returns ``None`` once charged, or the outermost budget that cannot afford it,
    in which case nothing is charged anywhere.
    """
    budgets = open_budgets(owner)
    if not budgets:
        return None
    with _LOCK:
        for budget in budgets:
            if budget.remaining <= 0:
                return budget
        for budget in budgets:
            budget._used += 1
    return None
