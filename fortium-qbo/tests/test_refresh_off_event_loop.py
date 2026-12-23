"""Admin pages, OAuth routes and token refreshes stay off the event loop (#103).

The 2026-12-10 outage was a pool wait on the event loop: `/health` stopped
answering while one request waited. Each path here stalls the way it would in
production and `/health` must still answer.

Moving refreshes into threads means two can overlap. Intuit rotates the
refresh token every time, so the loser of an overlap would spend a dead one;
the second half of this file covers the per-company lock that prevents it.
"""

import asyncio
import os
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import get_db
from app.dependencies.api_auth import verify_api_key
from app.models.qbo_company import QboCompany
from app.utils.clock import as_utc, utcnow

STALL = 1.0


@pytest.fixture
def app(monkeypatch):
    # app.main mounts "static" relative to the cwd (#90).
    monkeypatch.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app.main import app as real_app

    yield real_app
    real_app.dependency_overrides.clear()


def _health_during(app, method: str, path: str) -> tuple[float, httpx.Response]:
    """Seconds until /health answers while `path` is stalled, and its response."""

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            await client.get("/health")  # the app's first request builds its middleware
            start = time.perf_counter()
            stalled = asyncio.create_task(
                client.request(method, path, headers={"Cookie": "auth_session=x"})
            )
            await asyncio.sleep(0.05)
            health = await client.get("/health")
            elapsed = time.perf_counter() - start
            assert health.status_code == 200
            return elapsed, await stalled

    return asyncio.run(go())


class _StallingSession:
    """A session whose first statement waits, as a full pool makes it."""

    entered = 0

    def __init__(self, **kw):
        pass

    def execute(self, *a, **k):
        type(self).entered += 1
        time.sleep(STALL)
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    def close(self):
        pass


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/"),
        ("GET", "/admin/companies"),
        ("GET", "/admin/api-keys"),
        ("GET", "/api/qbo/connect"),
        ("GET", "/callback"),
        ("POST", "/api/qbo/companies/1/disconnect"),
        ("POST", "/api/qbo/companies/1/refresh"),
        ("POST", "/api/qbo/refresh-all"),
    ],
)
def test_health_answers_while_an_admin_route_waits_on_the_database(
    app, monkeypatch, method, path
):
    from app.routers import pages, qbo_oauth

    for mod in (pages, qbo_oauth):
        monkeypatch.setattr(mod, "SessionLocal", _StallingSession)
        monkeypatch.setattr(mod, "verify_session", lambda _t: "a@example.com")
    _StallingSession.entered = 0

    elapsed, _ = _health_during(app, method, path)

    assert _StallingSession.entered == 1, "the route never reached the database"
    assert elapsed < STALL / 2, f"/health took {elapsed:.2f}s"


def test_health_answers_while_the_google_callback_waits_on_the_database(monkeypatch):
    from app.routers import auth

    async def _token(_request):
        return {"userinfo": {"email": f"a@{auth.settings.google_allowed_domain}"}}

    monkeypatch.setattr(auth, "SessionLocal", _StallingSession)
    monkeypatch.setattr(
        auth,
        "get_oauth_client",
        lambda: SimpleNamespace(google=SimpleNamespace(authorize_access_token=_token)),
    )
    _StallingSession.entered = 0

    async def go():
        handler = next(
            r.endpoint for r in auth.router.routes if r.path.endswith("callback")
        )
        start = time.perf_counter()
        task = asyncio.create_task(handler(SimpleNamespace()))
        await asyncio.sleep(0.05)
        elapsed = time.perf_counter() - start
        return elapsed, await task

    elapsed, response = asyncio.run(go())
    assert _StallingSession.entered == 1
    assert response.status_code == 403
    assert elapsed < STALL / 2, f"the loop was blocked for {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# Token refresh
# ---------------------------------------------------------------------------


def dead_grant():
    """What intuitlib raises when Intuit no longer accepts the refresh token."""
    import requests
    from intuitlib.exceptions import AuthClientError

    response = requests.Response()
    response.status_code, response._content = 400, b'{"error": "invalid_grant"}'
    return AuthClientError(response)


class _Intuit:
    """Intuit's token endpoint: each refresh token works once."""

    def __init__(self, delay: float = 0.0):
        self.live = "r0"
        self.delay = delay
        self.refreshes = 0
        self.rejected = []
        self.lock = threading.Lock()
        self.started = threading.Event()
        intuit = self

        class AuthClient:
            def __init__(self, **kw):
                self.access_token = kw.get("access_token")
                self.refresh_token = kw.get("refresh_token")
                self.environment = kw.get("environment")
                self.client_id = kw.get("client_id")
                self.expires_in = 3600
                self.x_refresh_token_expires_in = 8726400

            def refresh(self):
                intuit.started.set()
                time.sleep(intuit.delay)
                with intuit.lock:
                    if self.refresh_token != intuit.live:
                        intuit.rejected.append(self.refresh_token)
                        raise dead_grant()
                    intuit.refreshes += 1
                    intuit.live = f"r{intuit.refreshes}"
                    self.refresh_token = intuit.live
                    self.access_token = f"a{intuit.refreshes}"

        self.AuthClient = AuthClient


@pytest.fixture
def world(tmp_path, monkeypatch):
    """One company with an expired token, in a real database, and a fake Intuit."""
    from app.routers import qbo_oauth
    from app.services import qbo_service, token_refresh_scheduler

    engine = create_engine(
        f"sqlite:///{tmp_path / 'c.db'}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    QboCompany.__table__.create(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    with Session() as db:
        db.add(
            QboCompany(
                name="Sandbox", code="SBX-1", realm_id="1", region="US",
                is_sandbox=False, access_token="a0", refresh_token="r0",
                token_status="active", token_expires_at=utcnow() - timedelta(minutes=1),
            )
        )
        db.commit()

    intuit = _Intuit(delay=0.2)
    settings = SimpleNamespace(
        get_qbo_credentials=lambda region, is_sandbox=False: ("id", "secret"),
        qbo_callback_url="https://example.invalid/callback",
    )
    for mod in (qbo_service, qbo_oauth):
        monkeypatch.setattr(mod, "AuthClient", intuit.AuthClient)
        monkeypatch.setattr(mod, "settings", settings)
    for mod in (token_refresh_scheduler, qbo_oauth):
        monkeypatch.setattr(mod, "SessionLocal", Session)
    monkeypatch.setattr(qbo_oauth, "_require_auth", lambda _r: "a@example.com")

    def row():
        with Session() as db:
            return db.get(QboCompany, 1)

    yield SimpleNamespace(Session=Session, intuit=intuit, row=row)
    engine.dispose()


def _request_refresh(world):
    from app.services.qbo_service import QBOService

    db = world.Session(expire_on_commit=False)
    try:
        svc = QBOService(db)
        return svc._get_client(svc._get_company(1))
    finally:
        db.close()


def test_health_answers_while_a_request_refreshes_its_token(app, world, monkeypatch):
    from app.services.qbo_service import QBOService

    world.intuit.delay = STALL

    def _db():
        db = world.Session(expire_on_commit=False)
        try:
            yield db
        finally:
            db.close()

    async def _fetched(self, *a, **k):
        return SimpleNamespace(to_dict=lambda: {"Id": "1"})

    monkeypatch.setattr(QBOService, "_fetch_by_id", _fetched)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_api_key] = lambda: SimpleNamespace(company_id=1)

    elapsed, response = _health_during(app, "GET", "/api/vendors/1?company_id=1")

    assert response.status_code == 200, response.text
    assert world.intuit.refreshes == 1, "the request never refreshed"
    assert elapsed < STALL / 2, f"/health took {elapsed:.2f}s"


def test_a_report_refreshes_its_token_off_the_loop(world, monkeypatch):
    from app.services.qbo_service import QBOService

    threads = []
    monkeypatch.setattr(
        QBOService, "_refresh_token", lambda self, c: threads.append(threading.current_thread())
    )

    async def _no_call(self, operation, *, op):
        return {}

    monkeypatch.setattr(QBOService, "_with_retry", _no_call)
    with world.Session(expire_on_commit=False) as db:
        asyncio.run(QBOService(db).get_trial_balance(1))
    assert len(threads) == 1
    assert threads[0] is not threading.current_thread()


def test_no_service_method_builds_its_client_on_the_loop():
    # Building the client can refresh the token, and intuitlib's constructor
    # fetches Intuit's discovery document over HTTP every time.
    import ast
    import inspect

    from app.services import qbo_service

    tree = ast.parse(inspect.getsource(qbo_service))
    blocking = {"_get_client", "_refresh_token", "_ensure_fresh_token"}
    methods = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)]
    assert len(methods) >= 90, len(methods)
    found = [
        f"{m.name}:{n.lineno}"
        for m in methods
        for n in ast.walk(m)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in blocking
    ]
    assert found == []


def _manual(_world):
    from app.routers import qbo_oauth

    result = qbo_oauth.refresh_company_token(SimpleNamespace(), 1)
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    assert result["success"], result


def _scheduled(_world):
    from app.services.token_refresh_scheduler import TokenRefreshScheduler

    asyncio.run(TokenRefreshScheduler()._refresh_expiring_tokens())


def _refresh_all(_world):
    from app.services.token_refresh_scheduler import TokenRefreshScheduler

    results = asyncio.run(TokenRefreshScheduler().refresh_all_now())
    assert results["failed"] == [], results


@pytest.mark.parametrize("other", [_request_refresh, _manual, _scheduled, _refresh_all])
def test_overlapping_refreshes_never_spend_a_rotated_token(world, other):
    errors = []

    def run(fn):
        try:
            fn(world)
        except Exception as exc:  # noqa: BLE001 - reported by the assertion
            errors.append(exc)

    first = threading.Thread(target=run, args=(_request_refresh,))
    second = threading.Thread(target=run, args=(other,))
    first.start()
    assert world.intuit.started.wait(5)
    second.start()
    first.join(20)
    second.join(20)

    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert world.intuit.rejected == []
    row = world.row()
    assert row.refresh_token == world.intuit.live
    assert row.token_status == "active"
    assert as_utc(row.token_expires_at) > utcnow()


def test_a_waiting_request_reuses_the_refresh_that_just_finished(world):
    threads = [threading.Thread(target=_request_refresh, args=(world,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert world.intuit.refreshes == 1
    assert world.intuit.rejected == []


def test_a_shutdown_waits_for_a_background_refresh_to_save(world):
    # Once Intuit has rotated the token, exiting before the commit would leave
    # the company with a dead one.
    from app.services.token_refresh_scheduler import TokenRefreshScheduler

    world.intuit.delay = 0.5

    async def go():
        sched = TokenRefreshScheduler()
        sched._running = True
        sched._task = asyncio.create_task(sched._refresh_expiring_tokens())
        while not world.intuit.started.is_set():
            await asyncio.sleep(0.01)
        await sched.stop()
        return world.row().refresh_token  # what the process would exit with

    assert asyncio.run(go()) == "r1"


def test_requests_queued_behind_a_failed_refresh_do_not_each_retry_it(world):
    from app.exceptions import QboCompanyDisconnected

    world.intuit.live = "somebody else's"  # Intuit refuses the stored token
    refused = []

    def run():
        try:
            _request_refresh(world)
        except QboCompanyDisconnected as exc:
            refused.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    threads[0].start()
    assert world.intuit.started.wait(5)
    for t in threads[1:]:
        t.start()
    for t in threads:
        t.join(20)
    assert len(refused) == 4
    assert len(world.intuit.rejected) == 1

    # A request that arrives afterwards does try again.
    run()
    assert len(world.intuit.rejected) == 2


def test_a_request_gives_up_on_a_refresh_that_hangs(world, monkeypatch):
    from app.exceptions import QboUnavailable
    from app.services import qbo_service

    monkeypatch.setattr(qbo_service, "REFRESH_WAIT_SECONDS", 0.2, raising=False)
    world.intuit.delay = 1.5
    holder = threading.Thread(target=_request_refresh, args=(world,))
    holder.start()
    assert world.intuit.started.wait(5)
    start = time.perf_counter()
    try:
        with pytest.raises(QboUnavailable):
            _request_refresh(world)
        assert time.perf_counter() - start < 1
    finally:
        holder.join(20)


def test_a_disconnect_during_a_refresh_stays_disconnected(world, monkeypatch):
    from app.routers import qbo_oauth

    monkeypatch.setattr(
        qbo_oauth.settings, "get_qbo_credentials", lambda region, is_sandbox=False: None
    )
    # The refresh needs credentials, the revocation call must not leave the
    # machine: only the service keeps them.
    from app.services import qbo_service

    monkeypatch.setattr(
        qbo_service,
        "settings",
        SimpleNamespace(
            get_qbo_credentials=lambda region, is_sandbox=False: ("id", "secret"),
            qbo_callback_url="https://example.invalid/callback",
        ),
    )

    refreshing = threading.Thread(target=_request_refresh, args=(world,))
    refreshing.start()
    assert world.intuit.started.wait(5)
    response = qbo_oauth.disconnect_company(SimpleNamespace(), 1)
    if asyncio.iscoroutine(response):
        response = asyncio.run(response)
    refreshing.join(20)

    assert "message=disconnected" in response.headers["location"]
    row = world.row()
    assert row.token_status == "disconnected"
    assert row.refresh_token is None


def test_a_reconnect_during_a_refresh_keeps_the_new_tokens(world):
    from app.routers import qbo_oauth

    refreshing = threading.Thread(target=_request_refresh, args=(world,))
    refreshing.start()
    assert world.intuit.started.wait(5)
    saved = qbo_oauth._save_company(
        "1", "Renamed", "US", False,
        SimpleNamespace(
            access_token="new-a", refresh_token="new-r",
            expires_in=3600, x_refresh_token_expires_in=8726400,
        ),
    )
    refreshing.join(20)

    assert saved is True
    row = world.row()
    assert (row.access_token, row.refresh_token) == ("new-a", "new-r")
    assert (row.name, row.code, row.token_status) == ("Renamed", "SBX-1", "active")


def test_a_first_connection_creates_the_company(world):
    from app.routers import qbo_oauth

    client = SimpleNamespace(
        access_token="a", refresh_token="r", expires_in=3600, x_refresh_token_expires_in=60,
    )
    assert qbo_oauth._save_company("2", "Newco", "CA", False, client) is True
    with world.Session() as db:
        row = db.query(QboCompany).filter(QboCompany.realm_id == "2").one()
        assert (row.name, row.region, row.token_status) == ("Newco", "CA", "active")
        assert (row.access_token, row.refresh_token) == ("a", "r")
        assert row.code.startswith("NEW-")


def test_a_request_that_waited_out_a_disconnect_is_refused(world):
    from app.exceptions import QboCompanyDisconnected
    from app.services.qbo_service import QBOService

    with world.Session(expire_on_commit=False) as db:
        svc = QBOService(db)
        company = svc._get_company(1)
        db.commit()
        with world.Session() as admin:
            row = admin.get(QboCompany, 1)
            row.token_status, row.refresh_token, row.access_token = "disconnected", None, None
            row.token_expires_at = None
            admin.commit()
        with pytest.raises(QboCompanyDisconnected):
            svc._get_client(company)
    assert world.intuit.refreshes == 0
    assert world.row().token_status == "disconnected"


def test_a_refresh_takes_its_connection_before_the_lock():
    # Requests wait for the lock while holding a connection. An owner that
    # took the lock first could then wait on a pool its own waiters filled.
    from app.services import qbo_service

    events = []

    class _Lock:
        failures = 0

        def acquire(self, timeout):
            events.append("lock")
            return True

        def release(self):
            events.append("unlock")

    company = SimpleNamespace(
        id=1, code="SBX-1", token_status="active",
        token_expires_at=utcnow() - timedelta(minutes=1),
    )
    svc = qbo_service.QBOService(
        SimpleNamespace(
            connection=lambda: events.append("connection"),
            refresh=lambda c: events.append("reload"),
        )
    )
    svc._refresh_token = lambda c: events.append("refresh")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(qbo_service, "refresh_lock", lambda _id: _Lock())
        svc.refresh_if(company, lambda c: True)
    assert events == ["connection", "lock", "reload", "refresh", "unlock"]


def test_intuit_calls_have_a_timeout(monkeypatch):
    # intuitlib passes none, and a hung call would hold the company's refresh
    # lock for good.
    import requests

    from app.exceptions import QboUnavailable
    from app.services.intuit_auth import AuthClient

    seen = []

    def _request(self, method, url, **kw):
        seen.append(kw.get("timeout"))
        raise requests.ConnectionError("stop here")

    monkeypatch.setattr(requests.Session, "request", _request)
    with pytest.raises(QboUnavailable):
        AuthClient(
            client_id="i", client_secret="s", environment="production",
            redirect_uri="https://example.invalid",
        )
    assert seen and seen[0]


def _timed_out(self, method, url, **kw):
    import requests

    raise requests.ReadTimeout("discovery timed out")


def _answers(status, content):
    def request(self, method, url, **kw):
        import requests

        response = requests.Response()
        response.status_code = status
        response._content = content
        return response

    return request


_bad_gateway = _answers(502, b"bad gateway")
_forbidden = _answers(403, b"forbidden")
_throttled = _answers(429, b"slow down")


@pytest.fixture(params=[_timed_out, _bad_gateway, _forbidden])
def no_discovery(request, world, monkeypatch):
    """The real AuthClient, whose constructor cannot fetch the discovery document."""
    import requests

    from app.routers import qbo_oauth
    from app.services import intuit_auth, qbo_service

    for mod in (qbo_service, qbo_oauth):
        monkeypatch.setattr(mod, "AuthClient", intuit_auth.AuthClient)
    monkeypatch.setattr(requests.Session, "request", request.param)
    return world


@pytest.mark.parametrize("token_age", [timedelta(hours=1), timedelta(minutes=-1)])
def test_a_failed_discovery_fetch_answers_503(app, no_discovery, token_age):
    with no_discovery.Session() as db:
        db.get(QboCompany, 1).token_expires_at = utcnow() + token_age
        db.commit()

    def _db():
        with no_discovery.Session(expire_on_commit=False) as db:
            yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_api_key] = lambda: SimpleNamespace(company_id=1)

    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.get("/api/vendors/1?company_id=1")

    assert asyncio.run(go()).status_code == 503
    assert no_discovery.row().token_status == "active", "the token was never tried"


def test_connect_shows_the_error_page_when_discovery_fails(app, no_discovery, monkeypatch):
    from app.routers import qbo_oauth

    monkeypatch.setattr(qbo_oauth.settings, "qbo_us_configured", True, raising=False)

    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.get("/api/qbo/connect")

    response = asyncio.run(go())
    assert response.status_code == 503
    assert "QuickBooks Connection Error" in response.text


def test_the_callback_answers_503_when_discovery_fails(no_discovery):
    from app.routers import qbo_oauth

    request = SimpleNamespace(session={"qbo_oauth_state": "s", "qbo_oauth_region": "US"})
    response = asyncio.run(qbo_oauth.qbo_callback(request, code="c", state="s", realmId="1"))
    assert response.status_code == 503
    assert b"QuickBooks Connection Error" in response.body


def test_a_manual_refresh_without_discovery_leaves_the_company_active(no_discovery):
    from app.routers import qbo_oauth

    result = qbo_oauth.refresh_company_token(SimpleNamespace(), 1)
    assert (result["success"], result["reconnect_required"]) == (False, False), result
    assert no_discovery.row().token_status == "active", "the token was never tried"


def _token_endpoint(monkeypatch, answer):
    """The real AuthClient: discovery works, and `answer` handles every POST."""
    import json

    import requests

    from app.routers import qbo_oauth
    from app.services import intuit_auth, qbo_service

    keys = (
        "authorization_endpoint", "token_endpoint", "revocation_endpoint",
        "userinfo_endpoint", "issuer", "jwks_uri",
    )
    discovery = _answers(200, json.dumps({k: "https://example.invalid" for k in keys}).encode())

    def _request(self, method, url, **kw):
        return (answer if method == "POST" else discovery)(self, method, url, **kw)

    for mod in (qbo_service, qbo_oauth):
        monkeypatch.setattr(mod, "AuthClient", intuit_auth.AuthClient)
    monkeypatch.setattr(requests.Session, "request", _request)


@pytest.mark.parametrize(
    "answer, status, reconnect",
    [
        (_timed_out, "active", False),
        (_bad_gateway, "active", False),
        (_throttled, "active", False),
        (_answers(401, b'{"error": "invalid_client"}'), "active", False),
        (_answers(200, b"<html>not json"), "active", False),
        (_answers(400, b'{"error": "invalid_grant"}'), "expired", True),
    ],
)
def test_a_manual_refresh_expires_the_company_only_when_intuit_refuses_the_token(
    world, monkeypatch, answer, status, reconnect
):
    from app.routers import qbo_oauth

    _token_endpoint(monkeypatch, answer)
    result = qbo_oauth.refresh_company_token(SimpleNamespace(), 1)
    assert (result["success"], result["reconnect_required"]) == (False, reconnect), result
    assert world.row().token_status == status


@pytest.mark.parametrize(
    "answer, code, status, logged",
    [
        (_timed_out, 503, "active", "timed out"),
        (_bad_gateway, 503, "active", "bad gateway"),
        (_throttled, 503, "active", "slow down"),
        (_answers(401, b'{"error": "invalid_client"}'), 503, "active", "invalid_client"),
        (_answers(200, b"<html>not json"), 503, "active", "Token refresh failed"),
        (_answers(400, b'{"error": "invalid_grant"}'), 409, "refresh_failed", "invalid_grant"),
    ],
)
def test_a_request_marks_the_refresh_failed_only_when_intuit_refuses_the_token(
    world, monkeypatch, caplog, answer, code, status, logged
):
    from fastapi import HTTPException

    _token_endpoint(monkeypatch, answer)
    with pytest.raises(HTTPException) as refused:
        _request_refresh(world)
    assert (refused.value.status_code, world.row().token_status) == (code, status)
    assert ("reconnect" in refused.value.detail) == (code == 409)
    assert (ALERT in caplog.text) == (code == 409)
    assert logged in caplog.text and "SBX-1" in caplog.text


ALERT = "QuickBooks connection needs reconnecting: company=SBX-1"


@pytest.mark.parametrize("expires_in", [-60, 55 * 60, None], ids=["lapsed", "fresh", "unknown"])
@pytest.mark.parametrize("status", ["refresh_failed", "expired"])
def test_the_scheduler_repeats_the_alert_until_someone_reconnects(
    world, monkeypatch, caplog, status, expires_in
):
    # A refusal can come while the access token still works: a manual refresh, say.
    with world.Session() as db:
        company = db.get(QboCompany, 1)
        company.token_status = status
        company.token_expires_at = (
            None if expires_in is None else utcnow() + timedelta(seconds=expires_in)
        )
        db.commit()
    _token_endpoint(monkeypatch, _answers(400, b'{"error": "invalid_grant"}'))

    for _cycle in range(2):
        caplog.clear()
        _scheduled(world)
        assert ALERT in caplog.text
        assert min(r.levelno for r in caplog.records if ALERT in r.message) >= 30, "dropped (#45)"


@pytest.mark.parametrize("refresh", [_scheduled, _refresh_all])
@pytest.mark.parametrize("status", ["refresh_failed", "expired"])
def test_a_company_whose_token_works_again_heals_itself(world, refresh, status):
    with world.Session() as db:
        db.get(QboCompany, 1).token_status = status
        db.commit()

    refresh(world)

    assert (world.intuit.refreshes, world.row().token_status) == (1, "active")


@pytest.mark.parametrize("refresh", ["request", "manual"])
def test_a_failed_save_never_shows_the_tokens(tmp_path, world, monkeypatch, caplog, refresh):
    # SQLAlchemy's error text lists the values it was saving, unless told not to.
    from sqlalchemy import text

    from app import database
    from app.exceptions import QboUnavailable
    from app.routers import qbo_oauth

    engine = create_engine(
        f"sqlite:///{tmp_path / 'c.db'}",
        connect_args={"check_same_thread": False},
        hide_parameters=database.engine.hide_parameters,
    )
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TRIGGER no_save BEFORE UPDATE ON qbo_companies "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        ))
    world.Session.configure(bind=engine)
    world.intuit.live = "r0"

    if refresh == "request":
        with pytest.raises(QboUnavailable) as failed:
            _request_refresh(world)
        shown = failed.value.detail
    else:
        shown = qbo_oauth.refresh_company_token(SimpleNamespace(), 1)["message"]
        assert "disk full" not in shown
    engine.dispose()

    assert world.intuit.refreshes == 1 and "disk full" in caplog.text, "the save never failed"
    for token in ("'a1'", "'r1'"):
        assert token not in caplog.text + shown


def test_a_failed_save_does_not_ask_for_a_reconnect(world, monkeypatch, caplog):
    from sqlalchemy.orm import Session

    from app.exceptions import QboUnavailable

    def _commit(self):
        raise RuntimeError("database went away")

    monkeypatch.setattr(Session, "commit", _commit)
    with pytest.raises(QboUnavailable) as failed:
        _request_refresh(world)
    monkeypatch.undo()

    assert "reconnect" not in failed.value.detail
    assert "database went away" in caplog.text and ALERT not in caplog.text
    assert world.row().token_status == "active", "the scheduler must try it again"


@pytest.mark.parametrize(
    "answer, status",
    [(_timed_out, 503), (_bad_gateway, 503), (_throttled, 503), (_answers(400, b"bad code"), 400)],
)
def test_the_callback_blames_the_code_only_when_intuit_refuses_it(
    world, monkeypatch, answer, status
):
    from app.routers import qbo_oauth

    _token_endpoint(monkeypatch, answer)
    request = SimpleNamespace(session={"qbo_oauth_state": "s", "qbo_oauth_region": "US"})
    response = asyncio.run(qbo_oauth.qbo_callback(request, code="c", state="s", realmId="1"))
    assert response.status_code == status


def test_a_request_queued_behind_a_failed_manual_refresh_does_not_retry_it(world):
    from app.exceptions import QboCompanyDisconnected
    from app.routers import qbo_oauth

    world.intuit.live = "somebody else's"  # Intuit refuses the stored token
    manual = threading.Thread(
        target=qbo_oauth.refresh_company_token, args=(SimpleNamespace(), 1)
    )
    manual.start()
    assert world.intuit.started.wait(5)
    with pytest.raises(QboCompanyDisconnected):
        _request_refresh(world)
    manual.join(20)
    assert len(world.intuit.rejected) == 1


@pytest.mark.parametrize("first", ["request", "manual"])
def test_a_request_queued_behind_an_outage_is_not_told_to_reconnect(world, monkeypatch, first):
    # The company was refused earlier. This refresh times out, which proves nothing.
    from app.exceptions import QboUnavailable
    from app.routers import qbo_oauth

    with world.Session() as db:
        db.get(QboCompany, 1).token_status = "refresh_failed"
        db.commit()
    tries = []

    def _outage(self):
        tries.append(1)
        world.intuit.started.set()
        time.sleep(0.5)
        raise QboUnavailable("Intuit is not answering. Try again shortly.")

    monkeypatch.setattr(world.intuit.AuthClient, "refresh", _outage)

    def ahead():
        if first == "manual":
            qbo_oauth.refresh_company_token(SimpleNamespace(), 1)
        else:
            with pytest.raises(QboUnavailable):
                _request_refresh(world)

    holder = threading.Thread(target=ahead)
    holder.start()
    assert world.intuit.started.wait(5)
    with pytest.raises(QboUnavailable):
        _request_refresh(world)
    holder.join(20)
    assert len(tries) == 1, "the request did not wait"


def test_two_callbacks_for_a_new_company_create_it_once(world, monkeypatch):
    # realm_id has no unique constraint, so nothing else stops the second insert.
    from app.routers import qbo_oauth

    make_code = qbo_oauth._generate_company_code

    def _slow(db, name):
        time.sleep(0.2)
        return make_code(db, name)

    monkeypatch.setattr(qbo_oauth, "_generate_company_code", _slow)
    client = SimpleNamespace(
        access_token="a", refresh_token="r", expires_in=3600, x_refresh_token_expires_in=60,
    )
    saves = [
        threading.Thread(target=qbo_oauth._save_company, args=("2", "Newco", "US", False, client))
        for _ in range(2)
    ]
    for t in saves:
        t.start()
    for t in saves:
        t.join(20)
    with world.Session() as db:
        assert db.query(QboCompany).filter(QboCompany.realm_id == "2").count() == 1


def test_require_admin_hands_its_connection_back():
    # The sync handler after it waits for a worker thread; holding a pool
    # connection through that wait can starve the workers that need one.
    from app.dependencies import api_auth

    calls = []
    admin = SimpleNamespace(email="a@example.com")
    db = SimpleNamespace(
        execute=lambda *a: calls.append("execute")
        or SimpleNamespace(scalar_one_or_none=lambda: admin),
        commit=lambda: calls.append("commit"),
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(api_auth, "verify_session", lambda _c: "a@example.com")
        assert api_auth.require_admin("cookie", db) is admin
    assert calls == ["execute", "commit"]
