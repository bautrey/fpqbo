"""The service's errors have to say which thing went wrong.

Before this, `qbo_service` signalled every failure with `ValueError`, and
around seventy-nine router handlers answered any `ValueError` with a 404 and
the message verbatim. Three of the eleven raise sites were not missing records
at all:

    QBO credentials not configured for: US
    Token refresh failed for FOR-138. Please reconnect at /admin/companies.
    QBO company FOR-138 is disconnected. Please reconnect via /admin/companies.

All three came back as `404 not found`. A sync job or monitor routing on the
status code recorded "this company does not exist" while the truth was "our
credentials are broken and every request will fail until a human reconnects".

So these tests assert on status codes, not messages. A message nobody parses
was never the problem — the problem was the number that automation reads.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.dependencies.api_auth import verify_api_key
from app.exceptions import QboCompanyDisconnected, QboNotFound, QboUnavailable
from app.routers import vendors
from app.services.qbo_service import RECONNECT_REQUIRED_STATUSES, QBOService


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# The types themselves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc,status",
    [
        (QboNotFound("x"), 404),
        (QboCompanyDisconnected("x"), 409),
        (QboUnavailable("x"), 503),
    ],
    ids=["not-found-404", "disconnected-409", "unavailable-503"],
)
def test_each_condition_carries_its_own_status(exc, status):
    assert exc.status_code == status


@pytest.mark.parametrize(
    "exc",
    [QboNotFound("x"), QboCompanyDisconnected("x"), QboUnavailable("x")],
    ids=["not-found", "disconnected", "unavailable"],
)
def test_none_of_them_is_a_value_error(exc):
    """The whole point. `except ValueError -> 404` must no longer catch them.

    A handler that still does that would put every one of these back to 404,
    which is the defect being removed.
    """
    assert not isinstance(exc, (ValueError, TypeError))
    assert isinstance(exc, HTTPException), (
        "must be an HTTPException or the routers' blanket `except Exception` "
        "rewraps it as a 500 before the status can matter"
    )


# ---------------------------------------------------------------------------
# What the service raises for each condition
# ---------------------------------------------------------------------------


def _svc(company=None):
    svc = QBOService.__new__(QBOService)
    svc._clients = {}

    class _Q:
        def filter(self, *a, **k):
            return self

        def first(self):
            return company

    svc.db = SimpleNamespace(query=lambda *a, **k: _Q())
    return svc


def test_an_unknown_company_code_is_a_404():
    with pytest.raises(QboNotFound) as caught:
        _svc(company=None).get_company_by_code("NOPE-000")
    assert caught.value.status_code == 404


@pytest.mark.parametrize("lookup", ["by_code", "by_id"], ids=["by-code", "by-id"])
def test_a_disconnected_company_is_not_reported_as_missing(lookup):
    """It exists. Answering 404 tells a monitor the company was deleted.

    Both lookups, because only one of them is reachable. Every `/api/*` route
    takes `company_id: int` and goes through `_get_company`;
    `get_company_by_code` has no callers outside tests. Asserting only the
    by-code path would pass while no request could ever produce a 409 — the
    unfalsifiable-guard mistake this work stream has already made twice.
    """
    company = SimpleNamespace(id=1, code="FOR-138", token_status="disconnected")
    svc = _svc(company=company)

    with pytest.raises(QboCompanyDisconnected) as caught:
        if lookup == "by_code":
            svc.get_company_by_code("FOR-138")
        else:
            svc._get_company(1)

    assert caught.value.status_code == 409
    assert caught.value.status_code != 404, "a live company must not read as absent"
    assert caught.value.status_code != 503, (
        "409 must stay distinguishable from 'credentials not configured'"
    )
    assert "reconnect" in str(caught.value.detail).lower()


def test_the_reconnect_states_are_the_ones_we_meant():
    """Spelled out, not read from the constant under test.

    An earlier version parametrized over RECONNECT_REQUIRED_STATUSES itself,
    so changing the constant just changed which cases ran and stayed green —
    a test that sources its expectation from the thing it tests cannot fail.
    Found by mutation, not by reading it.

    The set is deliberately one element. `expired` and `refresh_failed` are
    excluded so a transient blip cannot strand a company; see the constant.
    """
    assert RECONNECT_REQUIRED_STATUSES == {"disconnected"}


def test_a_deliberately_disconnected_company_is_refused_before_any_qbo_call():
    """The one state that means "do not even try": the admin pressed the button."""
    company = SimpleNamespace(id=1, code="FOR-138", token_status="disconnected")

    with pytest.raises(QboCompanyDisconnected) as caught:
        _svc(company=company)._get_company(1)

    assert caught.value.status_code == 409
    assert "disconnected" in str(caught.value.detail)


@pytest.mark.parametrize("status", ["expired", "refresh_failed"])
def test_a_stale_token_state_does_not_block_the_self_heal(status):
    """Both are written by a bare `except Exception` around a refresh.

    A transient Intuit blip sets them, and nothing automatic clears either —
    the scheduler refreshes only `active`, refresh_all_now only `active` and
    `refresh_failed`. Gating on them here would turn one bad network moment
    into a permanent 409, destroying the recovery the company used to have:
    the next request reaches _get_client, finds the token stale, refreshes it
    and sets `active` again.

    This test exists because an earlier pass added `expired` to the gate on
    the reasoning that it "arises automatically so it must be terminal" —
    exactly backwards. Arising automatically is why it must NOT be.
    """
    company = SimpleNamespace(id=1, code="FOR-138", token_status=status)

    assert _svc(company=company)._get_company(1) is company, (
        f"{status} must reach the refresh path, not be refused up front"
    )


def test_an_active_company_is_not_blocked():
    """The gate must not refuse the companies that are working."""
    company = SimpleNamespace(id=1, code="FOR-138", token_status="active")
    assert _svc(company=company)._get_company(1) is company


def test_a_failed_refresh_is_503_and_above_all_is_not_a_404(monkeypatch):
    """The status a real token expiry produces, which nothing covered before.

    503, not 409. A review pass changed this to 409 "reconnect this company"
    because the message says so, then a later pass established why that is
    wrong: the `except Exception` catches ConnectionError, Timeout and Intuit
    5xx alongside a genuinely dead grant, so 409 would page a human to
    re-authorise a company whose authorization is fine.

    Telling the two apart needs `_is_transient_qbo_error` at the raise site
    and is filed separately. What matters here, and what this PR is for, is
    that it is no longer a 404 claiming the company does not exist.
    """
    company = SimpleNamespace(
        id=1, code="FOR-138", region="US", is_sandbox=False,
        token_status="active", access_token="a", refresh_token="r", realm_id="1",
    )
    svc = _svc(company=company)

    class _Boom:
        def __init__(self, *a, **k):
            pass

        def refresh(self):
            raise RuntimeError("invalid_grant")

    monkeypatch.setattr("app.services.qbo_service.AuthClient", _Boom)
    monkeypatch.setattr(
        "app.services.qbo_service.settings",
        SimpleNamespace(
            get_qbo_credentials=lambda region, is_sandbox=False: ("id", "sec"),
            qbo_callback_url="https://example.invalid/callback",
        ),
    )
    svc.db = SimpleNamespace(
        query=svc.db.query, commit=lambda: None, rollback=lambda: None,
        refresh=lambda obj: None, dirty=(), new=(),
    )

    with pytest.raises(QboUnavailable) as caught:
        svc._refresh_token(company)

    assert caught.value.status_code == 503
    assert caught.value.status_code != 404, (
        "the defect this PR exists to fix: a broken token reading as a "
        "company that does not exist"
    )
    assert "reconnect" in str(caught.value.detail).lower()


def test_a_transient_refresh_failure_does_not_brick_the_company():
    """`refresh_failed` is deliberately not a terminal state.

    `_refresh_token` sets it on ANY exception, including a transient Intuit
    blip. Treating it as terminal would let one bad network moment lock a
    company out until a human intervened, so these companies still get a
    refresh attempt; only if that attempt fails do they get the 409.
    """
    assert "refresh_failed" not in RECONNECT_REQUIRED_STATUSES
    company = SimpleNamespace(id=1, code="FOR-138", token_status="refresh_failed")
    assert _svc(company=company)._get_company(1) is company


@pytest.mark.parametrize(
    "exc",
    [QboNotFound("x"), QboCompanyDisconnected("x"), QboUnavailable("x")],
    ids=["not-found", "disconnected", "unavailable"],
)
def test_none_of_the_typed_exceptions_is_retried(exc):
    """They are all deterministic — retrying wastes ~3.4s of backoff per call
    and cannot change the answer. True today only because no branch in
    `_is_transient_qbo_error` matches them, which is worth pinning."""
    from app.services.qbo_service import _is_transient_qbo_error

    assert _is_transient_qbo_error(exc) is False


def test_a_disconnected_company_reaches_the_caller_as_409_through_a_route():
    """End to end on the path the API actually takes.

    Before `_get_company` learned the check, a disconnected company fell
    through to `_refresh_token`, failed there, and surfaced as a 503 that read
    identically to a misconfigured service.
    """

    class _Disconnected:
        async def get_vendors(self, **kwargs):
            company = SimpleNamespace(id=1, code="FOR-138", token_status="disconnected")
            return _svc(company=company)._get_company(1)

    res = _client(_Disconnected()).get("/vendors/", params={"company_id": 1})

    assert res.status_code == 409
    assert "reconnect" in res.json()["detail"].lower()


def test_missing_credentials_are_not_reported_as_a_missing_company(monkeypatch):
    """The company is fine; this service is misconfigured.

    This is the case that motivated the change — a credentials outage told
    every caller the company did not exist.
    """
    svc = _svc()
    company = SimpleNamespace(
        id=1, code="FOR-138", region="US", is_sandbox=False,
        token_status="active", access_token="a", refresh_token="r",
        realm_id="1", token_expires_at=None,
    )
    # The Settings instance is a frozen pydantic model, so the module-level
    # name is replaced rather than the method patched onto it.
    monkeypatch.setattr(
        "app.services.qbo_service.settings",
        SimpleNamespace(get_qbo_credentials=lambda region, is_sandbox=False: None),
    )
    monkeypatch.setattr(QBOService, "_needs_refresh", lambda self, c: False)

    with pytest.raises(QboUnavailable) as caught:
        svc._get_client(company)

    assert caught.value.status_code == 503
    assert caught.value.status_code != 404, (
        "broken credentials must not read as a missing company"
    )


# ---------------------------------------------------------------------------
# End to end through a real handler
# ---------------------------------------------------------------------------


def _client(raiser):
    app = FastAPI()
    app.include_router(vendors.router)
    app.dependency_overrides[verify_api_key] = lambda: None
    app.dependency_overrides[vendors._get_service] = lambda: raiser
    return TestClient(app, raise_server_exceptions=False)


class _Raises:
    def __init__(self, exc):
        self.exc = exc

    def __getattr__(self, name):
        async def _call(**kwargs):
            raise self.exc

        return _call


@pytest.mark.parametrize(
    "exc,status",
    [
        (QboNotFound("QBO company not found: 99"), 404),
        (QboCompanyDisconnected("FOR-138 is disconnected"), 409),
        (QboUnavailable("QBO credentials not configured for: US"), 503),
    ],
    ids=["404", "409", "503"],
)
def test_the_status_survives_the_handler(exc, status):
    """The handler's `except Exception` must not rewrap these into a 500.

    Forty-one handlers lacked the `except HTTPException: raise` guard before
    this change, so a deliberate 409 or 503 would have been reported as
    "QBO API error" with a 500.
    """
    res = _client(_Raises(exc)).get("/vendors/", params={"company_id": 1})

    assert res.status_code == status
    assert "QBO API error" not in res.json()["detail"], (
        "the catch-all relabelled a deliberate status as an Intuit fault"
    )


def test_a_real_bug_is_still_a_500_and_still_says_so():
    """Narrowing the not-found channel must not swallow genuine faults."""
    res = _client(_Raises(AttributeError("'NoneType' has no attribute 'Id'"))).get(
        "/vendors/", params={"company_id": 1}
    )

    assert res.status_code == 500
    assert res.status_code != 404, "a local bug must not read as a missing record"


def test_a_write_endpoint_reports_a_missing_company_the_same_way_a_read_does():
    """The verb-dependent half of the same defect.

    `run_qbo_write` mapped every ValueError to 400, so POST /api/vendors/ with
    an unknown company answered 400 while GET answered 404 — one missing
    record, two status codes, decided by the HTTP method. The typed exception
    passes through the helper's HTTPException branch, so both now agree.
    """
    from app.routers._qbo_write import run_qbo_write

    async def _raise():
        raise QboNotFound("QBO company not found: 99")

    with pytest.raises(QboNotFound) as caught:
        _run(run_qbo_write(_raise(), entity="vendor"))

    assert caught.value.status_code == 404
    assert caught.value.status_code != 400, (
        "a write must not report a missing company differently from a read"
    )


def test_a_write_endpoint_still_calls_a_bad_payload_a_400():
    """Narrowing the write path must not stop payload errors being 4xx."""
    from app.routers._qbo_write import run_qbo_write

    async def _raise():
        raise KeyError("value")

    with pytest.raises(HTTPException) as caught:
        _run(run_qbo_write(_raise(), entity="vendor"))

    assert caught.value.status_code == 400


def test_an_incidental_value_error_is_no_longer_a_missing_record():
    """The reason the `except ValueError -> 404` clauses were removed.

    Nothing raises ValueError as a not-found signal any more, so a clause
    catching it could only relabel an accident. Reproduced before the removal:
    a JSONDecodeError from QuickBooks returning an HTML error body answered
    `404 "Expecting value: line 1 column 1 (char 0)"` — a parse failure
    reported as a missing company.
    """
    res = _client(_Raises(ValueError("Expecting value: line 1 column 1 (char 0)"))).get(
        "/vendors/", params={"company_id": 1}
    )

    assert res.status_code == 500
    assert res.status_code != 404, "a parse failure must not read as a missing record"


# ---------------------------------------------------------------------------
# Structural: the guard has to be on every handler that can see these types
# ---------------------------------------------------------------------------


def test_every_catch_all_router_handler_lets_a_deliberate_status_through():
    """Parsed, not grepped — a regex is what let this through the first time.

    The guard was inserted across 26 files by a pattern requiring the raise to
    sit immediately after `except Exception as e:`. `update_bill` has a
    logger.error in between, so the insertion skipped it AND the scan meant to
    verify the insertion skipped it too, being the same pattern. It shipped
    returning 500 for every one of these types.

    Walking the AST is the version that cannot share a blind spot with the
    edit that produced it.
    """
    import ast
    import importlib
    import pathlib

    routers = pathlib.Path(__file__).resolve().parents[1] / "app" / "routers"
    assert routers.is_dir(), routers

    unguarded, misordered, unresolvable = [], [], []
    for path in sorted(routers.glob("*.py")):
        src = path.read_text()
        tree = ast.parse(src)

        # A guard naming a type the module never imported is worse than no
        # guard: it raises NameError while handling an error, taking out the
        # recovery path with it. The first version of this test asserted only
        # that the string appeared as a handler, so it mandated exactly that
        # in two OAuth modules and then passed.
        if "except HTTPException:" in src:
            module = importlib.import_module(f"app.routers.{path.stem}")
            if not hasattr(module, "HTTPException"):
                unresolvable.append(path.name)

        # Only modules that can actually receive the typed exceptions need the
        # guard — it arrives through QBOService. Globbing every router is what
        # pulled the OAuth modules in. _qbo_write.py names neither symbol yet
        # wraps every write endpoint's call, so it is included explicitly
        # rather than left to the substring test.
        touches_service = (
            "QBOService" in src or "qbo_service" in src or path.name == "_qbo_write.py"
        )
        if not touches_service:
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            names = [
                "bare" if h.type is None
                else h.type.id if isinstance(h.type, ast.Name)
                else "tuple" if isinstance(h.type, ast.Tuple)
                else ast.unparse(h.type)
                for h in node.handlers
            ]
            if not any(n in ("Exception", "bare") for n in names):
                continue
            if "HTTPException" not in names:
                unguarded.append(f"{path.name}:{node.lineno} {names}")
                continue
            # Position matters. A guard sitting after the catch-all is dead —
            # verified by moving reports.py's four below theirs, which broke
            # every report endpoint while the membership-only check stayed green.
            catch_all = min(
                i for i, n in enumerate(names) if n in ("Exception", "bare")
            )
            if names.index("HTTPException") > catch_all:
                misordered.append(f"{path.name}:{node.lineno} {names}")

    assert not unresolvable, (
        "these modules catch HTTPException without importing it — the handler "
        "raises NameError and destroys the recovery path:\n  "
        + "\n  ".join(unresolvable)
    )
    assert not unguarded, (
        "these handlers rewrap a deliberate 404/409/503 as a 500:\n  "
        + "\n  ".join(unguarded)
    )
    assert not misordered, (
        "the guard is unreachable behind the catch-all in:\n  "
        + "\n  ".join(misordered)
    )


def test_the_not_found_channel_has_no_producers_left_outside_the_types():
    """`except ValueError -> 404` was removed everywhere, so nothing may
    reintroduce a ValueError meaning "missing record" in the service."""
    import pathlib

    svc = pathlib.Path(__file__).resolve().parents[1] / "app" / "services" / "qbo_service.py"
    assert "raise ValueError" not in svc.read_text(), (
        "qbo_service raises ValueError again — either route it through the "
        "typed exceptions or the 404 channel is ambiguous once more"
    )
