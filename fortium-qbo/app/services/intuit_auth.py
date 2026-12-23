"""Intuit OAuth client with a timeout, and the per-company refresh lock."""

import threading

from intuitlib.client import AuthClient as _IntuitAuthClient

INTUIT_TIMEOUT_SECONDS = 30


class AuthClient(_IntuitAuthClient):
    """intuitlib's client with a timeout on every HTTP call.

    intuitlib sets none, and its constructor already makes one call (the
    discovery document). A hung call would keep a worker thread, and during a
    refresh the company's lock, forever.
    """

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", INTUIT_TIMEOUT_SECONDS)
        return super().request(method, url, **kwargs)


class RefreshLock:
    """Held by every writer of one company's tokens.

    Intuit rotates the refresh token on each refresh, so two overlapping
    refreshes would leave one spending a dead token. Take it with a pool
    connection already checked out, and re-read the row once inside: waiters
    hold connections, so an owner still waiting for one could be waiting on
    them. One process serves this app, so a thread lock is enough.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Refreshes that failed. A waiter that sees it move knows the one it
        # waited for failed, and need not repeat it.
        self.failures = 0

    def acquire(self, timeout: float = -1) -> bool:
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> "RefreshLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


_locks: dict[int, RefreshLock] = {}
_locks_guard = threading.Lock()


def refresh_lock(company_id: int) -> RefreshLock:
    """The one lock for this company."""
    with _locks_guard:
        return _locks.setdefault(company_id, RefreshLock())
