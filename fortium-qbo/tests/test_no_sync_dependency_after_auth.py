"""No API-key route depends on a sync callable besides the database and auth.

FastAPI runs a sync dependency in its threadpool. The outage fix (#103) makes
verify_api_key hold a pool connection for the rest of the request, so a sync
dependency after it would need a second worker thread while that connection is
held. Under a burst every worker can be an auth call waiting on the pool, and
the holder could then never finish and release it.
"""

import inspect
import os

from app.database import get_db
from app.dependencies.api_auth import verify_api_key


def test_api_key_routes_have_no_sync_dependency_after_auth(monkeypatch):
    from fastapi.routing import iter_route_contexts

    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.main import app

    def calls(dependant):
        for d in getattr(dependant, "dependencies", []):
            yield d.call
            yield from calls(d)

    checked = 0
    sync = set()
    for r in iter_route_contexts(app.routes):
        deps = list(calls(getattr(r, "dependant", None)))
        if verify_api_key not in deps:
            continue
        checked += 1
        for c in deps:
            if c in (verify_api_key, get_db) or not callable(c):
                continue
            if not inspect.iscoroutinefunction(c) and not inspect.iscoroutinefunction(
                getattr(c, "__call__", None)
            ):
                sync.add(f"{c.__module__}.{getattr(c, '__qualname__', c)}")
    assert checked >= 30, f"only {checked} API-key routes found; check the iteration"
    assert sorted(sync) == []
