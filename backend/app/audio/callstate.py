"""
Per-call state changes held back while a phrase is only prefetched.

A browser call sends a phrase ahead at every pause (prefetch) and then the finished phrase. Voice
isolation and the speaker check learn from each call (the isolation model's state after the first
turn, the caller's voiceprint and its refreshes, the last decision shown to the page). A prefetch
must not teach them anything: its audio may be a colleague's words before the caller's, or one of
several growing prefixes of the same phrase. Inside `held()` those changes are collected instead
of applied, and `apply()` makes them once the turn uses that very prefetch.

The same mechanism decides what one phrase may teach (app/audio/pipeline.py): its changes are held
until the phrase is accepted; a rejected phrase passes on only its reports (`report`), so a voice
that was turned away never becomes the call's caller, isolation state or level.

A context variable, so it follows the prefetch task into `asyncio.to_thread` workers and no other
request sees it.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

Change = Callable[[], None]

_held: ContextVar[list[Change] | None] = ContextVar("callstate_held", default=None)


def change(fn: Change) -> None:
    """Apply `fn` now, or hold it when running inside `held()`."""
    pending = _held.get()
    if pending is None:
        fn()
    else:
        pending.append(fn)


def report(fn: Change) -> None:
    """
    Like `change`, for what is only reported (the last decision shown to the page), never learned:
    `keep_reports` passes these on even for a phrase whose learning is dropped.
    """
    fn.callstate_report = True  # type: ignore[attr-defined]
    change(fn)


def keep_reports(pending: list[Change]) -> list[Change]:
    return [fn for fn in pending if getattr(fn, "callstate_report", False)]


def holding() -> bool:
    return _held.get() is not None


@contextmanager
def held() -> Iterator[list[Change]]:
    """Collect the per-call changes made inside; the list is what `apply` takes."""
    pending: list[Change] = []
    token = _held.set(pending)
    try:
        yield pending
    finally:
        _held.reset(token)


def apply(pending: list[Change]) -> None:
    for fn in pending:
        fn()


def apply_each(pending: list[Change]) -> None:
    """Pass held changes on: applied now, or held again by an enclosing `held()` (a prefetch)."""
    for fn in pending:
        change(fn)
