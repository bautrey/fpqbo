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


def _converted_handlers():
    from app.routers import api_keys, pages, qbo_oauth
    from app.services.token_refresh_scheduler import TokenRefreshScheduler

    return [
        api_keys.create_api_key,
        api_keys.list_api_keys,
        api_keys.revoke_api_key,
        api_keys.reactivate_api_key,
        pages.home_page,
        pages.companies_page,
        pages.api_keys_page,
        qbo_oauth.refresh_company_token,
        TokenRefreshScheduler._refresh_expiring_tokens,
        TokenRefreshScheduler.refresh_all_now,
    ]


def test_handlers_that_block_on_the_session_are_sync(monkeypatch):
    # Each of these makes blocking session calls and awaits nothing, so it is a
    # plain `def`: FastAPI (or the scheduler, via asyncio.to_thread) runs it
    # in a thread. As `async def` each would run on the event loop.
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    still_async = [f.__qualname__ for f in _converted_handlers() if inspect.iscoroutinefunction(f)]
    assert still_async == []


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


def test_qbo_callback_reads_the_company_code_before_committing():
    import ast
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "app" / "routers" / "qbo_oauth.py"
    tree = ast.parse(src.read_text())
    callback = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "qbo_callback"
    )
    lines = ast.get_source_segment(src.read_text(), callback).splitlines()
    commit_lines = [i for i, line in enumerate(lines) if "to_thread(db.commit)" in line]
    reads_after = [
        lines[i]
        for c in commit_lines
        for i in range(c + 1, min(c + 4, len(lines)))
        if "existing." in lines[i]
    ]
    assert reads_after == [], reads_after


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


class _RefreshDB:
    """A request's session over one shared company row."""

    def __init__(self, row):
        self.row = row
        self.rollbacks = 0
        self.dirty = self.new = ()

    def refresh(self, obj):
        obj.refresh_token = self.row["refresh_token"]

    def commit(self):
        pass

    def rollback(self):
        self.rollbacks += 1


def _patch_refresh(monkeypatch, refresh_impl):
    from types import SimpleNamespace

    from app.services import qbo_service as mod

    class _Auth:
        def __init__(self, **kw):
            self.refresh_token = kw["refresh_token"]
            self.access_token = kw["access_token"]

        def refresh(self):
            refresh_impl(self)

    monkeypatch.setattr(mod, "AuthClient", _Auth)
    monkeypatch.setattr(mod, "apply_token_expiries", lambda company, client: None)
    monkeypatch.setattr(
        mod,
        "settings",
        SimpleNamespace(
            get_qbo_credentials=lambda region, is_sandbox=False: ("id", "secret"),
            qbo_callback_url="https://example.invalid/callback",
        ),
    )
    return mod


def _company(token):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=99, code="SBX-1", region="US", is_sandbox=False,
        access_token="a", refresh_token=token, token_status="active",
    )


def test_concurrent_refreshes_of_one_company_spend_the_token_once(monkeypatch):
    import threading
    import time

    state = {"active": 0, "peak": 0, "calls": 0}
    lock = threading.Lock()

    def slow_refresh(client):
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.2)
        client.refresh_token = client.refresh_token + "-rotated"
        with lock:
            state["active"] -= 1

    mod = _patch_refresh(monkeypatch, slow_refresh)
    row = {"refresh_token": "r0"}

    def run():
        db = _RefreshDB(row)
        svc = mod.QBOService.__new__(mod.QBOService)
        svc.db = db
        company = _company("r0")

        def commit():
            row["refresh_token"] = company.refresh_token

        db.commit = commit
        svc._refresh_token(company)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["peak"] == 1
    assert state["calls"] == 1
    assert row["refresh_token"] == "r0-rotated"


def test_a_failed_intuit_refresh_neither_rolls_back_nor_rereads_the_company(monkeypatch):
    from app.services.qbo_service import QboUnavailable

    def boom(client):
        raise RuntimeError("intuit 503")

    mod = _patch_refresh(monkeypatch, boom)
    row = {"refresh_token": "r0"}
    db = _RefreshDB(row)
    svc = mod.QBOService.__new__(mod.QBOService)
    svc.db = db
    company = _company("r0")

    with pytest.raises(QboUnavailable) as caught:
        svc._refresh_token(company)
    assert db.rollbacks == 0
    assert "SBX-1" in str(caught.value)
    assert company.token_status == "refresh_failed"


def test_manual_admin_refresh_waits_for_the_company_refresh_lock(monkeypatch):
    import threading
    import time

    from app.routers import qbo_oauth
    from app.services.refresh_lock import refresh_lock

    company = _company("r0")
    refreshed_at = []

    class _Auth:
        access_token = "A"
        refresh_token = "r1"

        def refresh(self):
            refreshed_at.append(time.monotonic())

    class _DB:
        def query(self, *a):
            return self

        def filter(self, *a):
            return self

        def first(self):
            return company

        def refresh(self, obj):
            pass

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(qbo_oauth, "_require_auth", lambda request: "a@b")
    monkeypatch.setattr(qbo_oauth, "SessionLocal", _DB)
    monkeypatch.setattr(qbo_oauth, "_get_intuit_auth_client", lambda **kw: _Auth())
    monkeypatch.setattr(qbo_oauth, "apply_token_expiries", lambda c, a: setattr(c, "token_expires_at", __import__("datetime").datetime(2030, 1, 1)))

    lock = refresh_lock(company.id)
    lock.acquire()
    t = threading.Thread(target=qbo_oauth.refresh_company_token, args=(None, company.id))
    t.start()
    time.sleep(0.2)
    released_at = time.monotonic()
    lock.release()
    t.join()
    assert refreshed_at and refreshed_at[0] >= released_at
