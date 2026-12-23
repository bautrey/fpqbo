"""Intuit OAuth client with a timeout, and the per-company refresh lock."""

import logging
import threading

import requests
from intuitlib.client import AuthClient as _IntuitAuthClient
from intuitlib.exceptions import AuthClientError

from app.exceptions import QboUnavailable

logger = logging.getLogger(__name__)

INTUIT_TIMEOUT_SECONDS = 30


class AuthClient(_IntuitAuthClient):
    """intuitlib's client with a timeout on every HTTP call.

    A timeout, a network error, a 429 or a 5xx raises QboUnavailable (503) from any
    call. An AuthClientError then means Intuit refused what it was sent.

    intuitlib sets none, and its constructor already makes one call (the
    discovery document). A hung call would keep a worker thread, and during a
    refresh the company's lock, forever. When that first call is refused the
    constructor raises QboUnavailable too: no token has been tried yet.
    """

    def __init__(self, *args, **kwargs):
        try:
            super().__init__(*args, **kwargs)
        except (requests.RequestException, AuthClientError) as e:
            logger.error("Intuit's discovery document is unavailable: %s", e)
            raise QboUnavailable("Intuit is not answering. Try again shortly.") from e

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", INTUIT_TIMEOUT_SECONDS)
        try:
            response = super().request(method, url, **kwargs)
        except requests.RequestException as e:
            logger.error("Intuit did not answer %s: %s", url, e)
            raise QboUnavailable("Intuit is not answering. Try again shortly.") from e
        if response.status_code == 429 or response.status_code >= 500:
            # AuthClientError's text carries the body and Intuit's intuit_tid.
            logger.error("Intuit answered %s: %s", url, AuthClientError(response))
            raise QboUnavailable("Intuit is not answering. Try again shortly.")
        return response


def is_dead_grant(exc: Exception) -> bool:
    """Intuit said the refresh token itself is no good. Only a reconnect fixes that.

    Any other refusal (wrong app credentials, say) is not cured by reconnecting.
    """
    return isinstance(exc, AuthClientError) and b"invalid_grant" in (exc.content or b"")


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
        # Whether Intuit refused the token in the last of them.
        self.refused = False

    def failed(self, *, refused: bool) -> None:
        """Record a failed refresh. Call it with the lock held."""
        self.failures += 1
        self.refused = refused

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
