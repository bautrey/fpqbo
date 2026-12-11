"""One token refresh per company at a time, across threads.

The scheduler refreshes in a worker thread, a request can refresh on the event
loop, and an admin can refresh from the companies page. Intuit rotates the
refresh token on every refresh, so two overlapping refreshes leave the loser
holding a spent token, and its failure path would mark a healthy company
refresh_failed or expired.
"""

import threading

_LOCKS: dict[int, threading.Lock] = {}
_GUARD = threading.Lock()


def refresh_lock(company_id: int) -> threading.Lock:
    with _GUARD:
        return _LOCKS.setdefault(company_id, threading.Lock())
