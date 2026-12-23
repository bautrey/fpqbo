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


_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def refresh_lock(company_id: int) -> threading.Lock:
    """The lock every writer of this company's tokens holds.

    Intuit rotates the refresh token on each refresh, so two overlapping
    refreshes would leave one spending a dead token. Take it with a pool
    connection already checked out, and re-read the row once inside: waiters
    hold connections, so an owner still waiting for one could be waiting on
    them. One process serves this app, so a thread lock is enough.
    """
    with _locks_guard:
        return _locks.setdefault(company_id, threading.Lock())
