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

    entered = 0

    def execute(self, *a, **k):
        type(self).entered += 1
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
        _StallingDB.entered = 0
        start = time.perf_counter()
        stalled = asyncio.create_task(client.get(path, headers=headers))
        await asyncio.sleep(0.05)  # let the stalled request reach the dependency
        health = await client.get("/health")
        elapsed = time.perf_counter() - start
        stalled_response = await stalled
    assert health.status_code == 200
    # The probe only means something if the stalled request really reached the
    # database lookup, and was refused by it (no key / no admin row found).
    assert _StallingDB.entered == 1, "the stalled request never reached the database"
    assert stalled_response.status_code in (401, 403), stalled_response.status_code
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


@pytest.mark.parametrize("job", ["_refresh_expiring_tokens", "refresh_all_now"])
def test_scheduler_touches_the_database_and_intuit_off_the_event_loop(monkeypatch, job):
    # A burst can hold every pooled connection; a checkout on the loop would
    # then freeze the process for the pool timeout, /health included.
    import threading
    from datetime import timedelta
    from types import SimpleNamespace

    from app.services import token_refresh_scheduler as mod
    from app.services.qbo_service import QBOService
    from app.utils.clock import utcnow

    loop_thread = threading.current_thread()
    events = []

    def note(name):
        on_loop = threading.current_thread() is loop_thread
        events.append((name, "loop" if on_loop else "thread"))

    company = SimpleNamespace(
        id=1, code="SBX-1", token_status="active", refresh_token="r",
        token_expires_at=utcnow() + timedelta(minutes=1),
    )

    class _Query:
        def filter(self, *a):
            return self

        def all(self):
            note("query")
            return [company]

    class _Session:
        def __init__(self, **kw):
            assert kw == {"expire_on_commit": False}

        def connection(self):
            note("connection")

        def refresh(self, obj):
            note("reload")

        def query(self, *a):
            return _Query()

        def close(self):
            note("close")

    class _Service(QBOService):
        def _refresh_token(self, c):
            note("refresh")

    monkeypatch.setattr(mod, "SessionLocal", _Session)
    monkeypatch.setattr(mod, "QBOService", _Service)
    asyncio.run(getattr(mod.TokenRefreshScheduler(), job)())

    names = [name for name, _ in events]
    assert names[:4] == ["query", "connection", "reload", "refresh"], events
    assert names[-1] == "close", events
    assert {where for _, where in events} == {"thread"}, events


def test_a_shutdown_during_a_pool_wait_strands_no_connection(monkeypatch, tmp_path):
    # Cancelling the job used to close its session while a worker thread was
    # still waiting for a connection, which the thread then checked out for good.
    import threading

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import QueuePool

    from app.models.qbo_company import QboCompany
    from app.services import token_refresh_scheduler as mod

    engine = create_engine(
        f"sqlite:///{tmp_path / 'c.db'}", poolclass=QueuePool, pool_size=1,
        max_overflow=0, pool_timeout=5, connect_args={"check_same_thread": False},
    )
    QboCompany.__table__.create(engine)
    waiting = threading.Event()

    class _Session(sessionmaker(bind=engine).class_):
        def __init__(self, **kw):
            super().__init__(bind=engine, **kw)

        def connection(self, *a, **k):
            waiting.set()
            return super().connection(*a, **k)

        def query(self, *a, **k):
            waiting.set()
            return super().query(*a, **k)

    monkeypatch.setattr(mod, "SessionLocal", _Session)
    held = engine.connect()

    async def go():
        task = asyncio.create_task(mod.TokenRefreshScheduler()._refresh_expiring_tokens())
        while not waiting.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        held.close()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if engine.pool.checkedout() == 0:
                await asyncio.sleep(0.1)
                break

    try:
        asyncio.run(go())
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("job", ["_refresh_expiring_tokens", "refresh_all_now"])
def test_scheduler_skips_a_company_disconnected_while_it_waited(monkeypatch, job):
    from datetime import timedelta
    from types import SimpleNamespace

    from app.services import token_refresh_scheduler as mod
    from app.services.qbo_service import QBOService
    from app.utils.clock import utcnow

    company = SimpleNamespace(
        id=1, code="SBX-1", token_status="active", refresh_token="r",
        token_expires_at=utcnow() + timedelta(minutes=1),
    )
    refreshed = []

    class _Query:
        def filter(self, *a):
            return self

        def all(self):
            return [company] if company.token_status != "disconnected" else []

    class _Session:
        def __init__(self, **kw):
            pass

        def connection(self):
            pass

        def refresh(self, obj):
            # An admin disconnected the company after the job selected it.
            obj.token_status, obj.refresh_token = "disconnected", None

        def query(self, *a):
            return _Query()

        def close(self):
            pass

    class _Service(QBOService):
        def _refresh_token(self, c):
            refreshed.append(c.code)

    monkeypatch.setattr(mod, "SessionLocal", _Session)
    monkeypatch.setattr(mod, "QBOService", _Service)
    asyncio.run(getattr(mod.TokenRefreshScheduler(), job)())
    assert company.token_status == "disconnected", "the row was never re-read"
    assert refreshed == []


def test_a_second_company_lookup_after_a_commit_runs_no_sql(tmp_path):
    # Many service methods reach _get_company again after _get_client, whose
    # in-request token refresh commits and hands the connection back. A query
    # at that point checks a connection out on the event loop; under pool
    # contention that froze the process on 2026-12-10.
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    from app.models.qbo_company import QboCompany
    from app.services.qbo_service import QBOService

    engine = create_engine(f"sqlite:///{tmp_path / 'c.db'}")
    QboCompany.__table__.create(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    try:
        db.add(QboCompany(name="Sandbox", code="SBX-1", realm_id="1", region="US"))
        db.commit()
        svc = QBOService.__new__(QBOService)
        svc.db = db
        svc._clients = {}
        # Held, as the calling service method holds it: the session's identity
        # map is weak, so an unreferenced row would simply be read again.
        company = svc._get_company(1)
        db.commit()  # what a token refresh does mid-request

        statements = []
        event.listen(engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
        assert svc._get_company(company.id) is company
        assert statements == [], statements
    finally:
        db.close()
        engine.dispose()


def test_admin_api_key_handlers_run_in_the_threadpool():
    # They make only blocking session calls (create commits, then refreshes,
    # which checks a connection out again). As `async def` those checkouts
    # ran on the event loop and could freeze it under pool contention.
    import inspect

    from app.routers import api_keys

    handlers = [r.endpoint for r in api_keys.router.routes]
    assert len(handlers) >= 4, handlers
    assert not [h.__name__ for h in handlers if inspect.iscoroutinefunction(h)]


def test_a_failed_token_save_rolls_back(monkeypatch):
    # A failed flush leaves the session needing a rollback with nothing dirty;
    # without it the caller's next use of it raises PendingRollbackError.
    from types import SimpleNamespace

    from app.services import qbo_service as mod

    class _Auth:
        access_token, refresh_token = "a2", "r2"

        def __init__(self, **kw):
            pass

        def refresh(self):
            pass

    calls = []

    def _commit():
        calls.append("commit")
        if calls.count("commit") == 1:
            raise RuntimeError("flush failed")

    monkeypatch.setattr(mod, "AuthClient", _Auth)
    monkeypatch.setattr(mod, "apply_token_expiries", lambda c, a: None)
    monkeypatch.setattr(
        mod,
        "settings",
        SimpleNamespace(
            get_qbo_credentials=lambda region, is_sandbox=False: ("id", "secret"),
            qbo_callback_url="https://example.invalid/callback",
        ),
    )
    svc = mod.QBOService.__new__(mod.QBOService)
    svc.db = SimpleNamespace(
        dirty=(), new=(), rollback=lambda: calls.append("rollback"), commit=_commit,
    )
    company = SimpleNamespace(
        code="SBX-1", region="US", is_sandbox=False,
        access_token="a", refresh_token="r", token_status="active",
    )
    with pytest.raises(mod.QboUnavailable):
        svc._refresh_token(company)
    assert calls == ["commit", "rollback"], calls


def test_a_refused_token_does_not_roll_back_a_clean_session(monkeypatch):
    # The rollback hands the connection back to the pool; the refresh_failed
    # write after it would then wait on the pool from the event loop.
    from types import SimpleNamespace

    from intuitlib.exceptions import AuthClientError

    from app.services import qbo_service as mod

    class _Auth:
        def __init__(self, **kw):
            pass

        def refresh(self):
            raise AuthClientError(
                SimpleNamespace(status_code=400, content=b'{"error":"invalid_grant"}', headers={})
            )

    calls = []
    monkeypatch.setattr(mod, "AuthClient", _Auth)
    monkeypatch.setattr(
        mod,
        "settings",
        SimpleNamespace(
            get_qbo_credentials=lambda region, is_sandbox=False: ("id", "secret"),
            qbo_callback_url="https://example.invalid/callback",
        ),
    )
    svc = mod.QBOService.__new__(mod.QBOService)
    svc.db = SimpleNamespace(
        dirty=(), new=(),
        rollback=lambda: calls.append("rollback"),
        commit=lambda: calls.append("commit"),
    )
    company = SimpleNamespace(
        code="SBX-1", region="US", is_sandbox=False,
        access_token="a", refresh_token="r", token_status="active",
    )
    with pytest.raises(mod.QboCompanyDisconnected) as caught:
        svc._refresh_token(company)
    assert calls == ["commit"], calls
    assert company.token_status == "refresh_failed"
    assert "SBX-1" in str(caught.value)
