"""The auth dependencies must never block the event loop on the database.

Outage 2026-12-10 23:05Z: a burst of concurrent requests exhausted the
SQLAlchemy pool (3 + 2 overflow). `verify_api_key` was `async def` but made a
blocking `db.execute`, so the pool wait (up to 30s) ran on the event loop and
froze the whole process: the requests already holding connections could not
finish and release them, and `/health` itself timed out. Each waiter froze
the loop for 30s in turn, so the service stayed down until it was restarted.

A sync (`def`) dependency runs in FastAPI's threadpool, so a slow database
lookup blocks one worker thread and every other request keeps moving.
"""

import asyncio
import inspect
import os
import time

import httpx
import pytest

from app.database import get_db
from app.dependencies.api_auth import require_admin, verify_api_key

DB_STALL_SECONDS = 1.0


class _StallingResult:
    def scalar_one_or_none(self):
        return None


class _StallingDB:
    """Stands in for a session whose pool checkout is waiting."""

    def execute(self, *a, **k):
        time.sleep(DB_STALL_SECONDS)
        return _StallingResult()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _stalling_db():
    yield _StallingDB()


async def _health_latency_while_auth_waits(app, path: str, headers: dict) -> float:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        # The clock starts before the stalled request is scheduled. A blocking
        # dependency freezes the loop inside the sleep below, so starting the
        # clock after it would time a loop that had already recovered.
        start = time.perf_counter()
        stalled = asyncio.create_task(client.get(path, headers=headers))
        await asyncio.sleep(0.05)  # let the stalled request reach the dependency
        health = await client.get("/health")
        elapsed = time.perf_counter() - start
        await stalled
    assert health.status_code == 200
    return elapsed


@pytest.fixture
def stalling_app(monkeypatch):
    # app.main mounts StaticFiles(directory="static") relative to the CWD; chdir
    # to the package dir so the import works wherever pytest runs from (the
    # same move as _load_app in test_api_key_company_scoping.py).
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.main import app

    app.dependency_overrides[get_db] = _stalling_db
    try:
        yield app
    finally:
        app.dependency_overrides.pop(get_db, None)




def test_health_answers_while_an_api_key_lookup_waits_on_the_database(stalling_app):
    elapsed = asyncio.run(
        _health_latency_while_auth_waits(
            stalling_app, "/api/companies/me", {"X-API-Key": "fqbo_anything"}
        )
    )
    assert elapsed < DB_STALL_SECONDS / 2, (
        f"/health took {elapsed:.2f}s while verify_api_key waited on the database: "
        "the lookup is blocking the event loop"
    )


def test_health_answers_while_an_admin_lookup_waits_on_the_database(stalling_app, monkeypatch):
    monkeypatch.setattr(
        "app.dependencies.api_auth.verify_session", lambda _cookie: "someone@example.com"
    )
    elapsed = asyncio.run(
        _health_latency_while_auth_waits(
            stalling_app, "/admin/api-keys/", {"Cookie": "auth_session=anything"}
        )
    )
    assert elapsed < DB_STALL_SECONDS / 2, (
        f"/health took {elapsed:.2f}s while require_admin waited on the database: "
        "the lookup is blocking the event loop"
    )


def test_postgres_pool_holds_a_burst_of_concurrent_requests(monkeypatch):
    # 3 + 2 was sized for Supabase's external pooler; on Render Postgres a
    # burst of 6 concurrent reads used it up (2026-12-10).
    from app import database

    monkeypatch.setattr(database.settings, "database_url", "postgresql://u:p@h/db")
    kwargs = database._get_engine_kwargs()
    assert kwargs["pool_size"] + kwargs["max_overflow"] >= 15


@pytest.mark.parametrize("dep", [verify_api_key, require_admin])
def test_database_backed_auth_dependencies_are_sync(dep):
    # FastAPI runs a plain `def` dependency in its threadpool. An `async def`
    # one runs on the event loop, where a blocking session call stalls everything.
    assert not inspect.iscoroutinefunction(dep)


def test_verify_api_key_leaves_the_request_holding_a_connection():
    # QBOService shares this session and queries it on the event loop. The
    # connection must already be checked out (here, in the threadpool) so
    # those queries never wait on the pool from the loop.
    from types import SimpleNamespace

    calls = []
    key = SimpleNamespace(company_id=1, can_write=True, last_used_at=None)

    class _DB:
        def execute(self, *a, **k):
            calls.append("execute")
            return SimpleNamespace(scalar_one_or_none=lambda: key)

        def commit(self):
            calls.append("commit")

        def connection(self):
            calls.append("connection")

    request = SimpleNamespace(state=SimpleNamespace(), method="GET")
    verify_api_key(request, x_api_key="fqbo_x", company_id=1, db=_DB())
    assert calls[-1] == "connection", calls
    assert calls.index("connection") > calls.index("commit"), calls


def test_every_api_key_route_is_async(monkeypatch):
    # verify_api_key leaves a pool connection checked out. A sync route body
    # would then need a second worker thread while holding it, and a burst of
    # auth calls waiting on the pool can occupy every worker: the holders
    # could never finish. Async route bodies reuse the connection on the loop.
    from fastapi.routing import iter_route_contexts

    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.main import app

    def uses_key(dependant):
        if dependant is None:
            return False
        if getattr(dependant, "call", None) is verify_api_key:
            return True
        return any(uses_key(d) for d in getattr(dependant, "dependencies", []))

    key_routes = [
        r for r in iter_route_contexts(app.routes) if uses_key(getattr(r, "dependant", None))
    ]
    assert len(key_routes) >= 30, f"only {len(key_routes)} API-key routes found; check the iteration"
    sync = [r.path for r in key_routes if not inspect.iscoroutinefunction(r.endpoint)]
    assert sync == []


def test_request_sessions_do_not_reload_rows_after_commit():
    # A reload after commit checks a connection out of the pool, and async
    # routes use this session on the event loop.
    from app.database import get_db as real_get_db

    gen = real_get_db()
    db = next(gen)
    try:
        assert db.expire_on_commit is False
    finally:
        gen.close()


def test_api_key_routes_have_no_sync_dependency_after_auth(monkeypatch):
    # A sync dependency (e.g. a router's _get_service) needs a worker thread
    # while verify_api_key's connection is held; under a burst every worker
    # can be an auth call waiting on the pool, so the holder never finishes.
    from fastapi.routing import iter_route_contexts

    from app.database import get_db

    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.main import app

    def calls(dependant):
        for d in getattr(dependant, "dependencies", []):
            yield d.call
            yield from calls(d)

    sync = set()
    for r in iter_route_contexts(app.routes):
        deps = list(calls(getattr(r, "dependant", None)))
        if verify_api_key not in deps:
            continue
        for c in deps:
            if c in (verify_api_key, get_db) or not callable(c):
                continue
            if not inspect.iscoroutinefunction(c) and not inspect.iscoroutinefunction(
                getattr(c, "__call__", None)
            ):
                sync.add(f"{c.__module__}.{getattr(c, '__qualname__', c)}")
    assert sorted(sync) == []
