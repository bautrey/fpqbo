"""`GET /api/changes` and `QBOService.get_changes` (#33, TRD-006/007).

A sync built on the list endpoints never sees a deletion. CDC reports them,
and this route hands them over as rows a caller can upsert by entity and id.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from quickbooks.exceptions import (
    AuthorizationException,
    QuickbooksException,
    ValidationException,
)

from app.database import get_db
from app.dependencies.api_auth import verify_api_key
from app.exceptions import QboUnavailable
from app.routers import changes
from app.services.qbo_service import (
    CDC_DEFAULT_ENTITIES,
    CDC_RESPONSE_CAP,
    CDC_SUPPORTED_ENTITIES,
    QBOService,
)

_CST = timezone(timedelta(hours=-5))
T = datetime(2026, 9, 18, 14, 0, 0, tzinfo=_CST)
T_TEXT = "2026-09-18T14:00:00-05:00"


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class _FakeClient:
    """Records what reaches QuickBooks' CDC call and answers as told."""

    def __init__(self, answer=None, raises=None):
        self.answer = answer
        self.raises = raises
        self.calls: list[tuple[str, str]] = []

    def change_data_capture(self, entity_string, changed_since):
        self.calls.append((entity_string, changed_since))
        if self.raises is not None:
            raise self.raises
        return self.answer


def _svc(monkeypatch, client):
    svc = QBOService.__new__(QBOService)
    svc.db = None
    svc._clients = {}
    monkeypatch.setattr(QBOService, "_get_company", lambda self, cid: object())
    monkeypatch.setattr(QBOService, "_get_client", lambda self, company: client)
    return svc


def _cdc(**groups):
    """A CDC answer in QuickBooks' shape, one QueryResponse group per entity."""
    return {
        "CDCResponse": [
            {
                "QueryResponse": [
                    {name: objs, "startPosition": 1, "maxResults": len(objs)}
                    for name, objs in groups.items()
                ]
            }
        ],
        "time": "2026-09-18T12:30:00-07:00",
    }


EDITED_INVOICE = {"Id": "142", "TotalAmt": 100.0, "MetaData": {}}
DELETED_BILL = {"Id": "77", "status": "Deleted", "domain": "QBO", "MetaData": {}}


def test_one_edited_invoice_and_one_deleted_bill(monkeypatch):
    client = _FakeClient(_cdc(Invoice=[EDITED_INVOICE], Bill=[DELETED_BILL]))
    rows = asyncio.run(_svc(monkeypatch, client).get_changes(1, T))

    assert rows == [
        {"entity": "Invoice", "id": "142", "deleted": False, "record": EDITED_INVOICE},
        {"entity": "Bill", "id": "77", "deleted": True, "record": DELETED_BILL},
    ]


def test_since_reaches_quickbooks_with_its_offset(monkeypatch):
    """The SDK's qb_datetime_format drops the offset; this call must not."""
    client = _FakeClient(_cdc())
    asyncio.run(_svc(monkeypatch, client).get_changes(1, T))

    assert client.calls[0][1] == T_TEXT


def test_default_entities_are_asked_for_when_none_named(monkeypatch):
    client = _FakeClient(_cdc())
    asyncio.run(_svc(monkeypatch, client).get_changes(1, T))

    assert client.calls[0][0] == ",".join(CDC_DEFAULT_ENTITIES)


def test_named_entities_are_asked_for_exactly(monkeypatch):
    client = _FakeClient(_cdc())
    asyncio.run(_svc(monkeypatch, client).get_changes(1, T, ["Invoice", "Bill"]))

    assert client.calls[0][0] == "Invoice,Bill"


def test_a_group_at_the_cap_is_refused_not_returned(monkeypatch):
    full = [{"Id": str(i)} for i in range(CDC_RESPONSE_CAP)]
    client = _FakeClient(_cdc(Invoice=[EDITED_INVOICE], Bill=full))

    with pytest.raises(QboUnavailable) as info:
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert "Bill" in info.value.detail


def test_groups_that_reach_the_cap_together_are_refused(monkeypatch):
    """Intuit's 1,000 is for the whole answer, not each entity, so two groups
    of 500 may already be a cut-short answer."""
    half = CDC_RESPONSE_CAP // 2
    client = _FakeClient(
        _cdc(
            Invoice=[{"Id": str(i)} for i in range(half)],
            Bill=[{"Id": str(i)} for i in range(CDC_RESPONSE_CAP - half)],
        )
    )

    with pytest.raises(QboUnavailable) as info:
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert f"Invoice {half}" in info.value.detail


def test_groups_just_under_the_cap_together_are_returned(monkeypatch):
    half = CDC_RESPONSE_CAP // 2
    client = _FakeClient(
        _cdc(
            Invoice=[{"Id": str(i)} for i in range(half)],
            Bill=[{"Id": str(i)} for i in range(CDC_RESPONSE_CAP - half - 1)],
        )
    )

    rows = asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert len(rows) == CDC_RESPONSE_CAP - 1


def test_the_cap_refusal_never_advises_moving_since_forward(monkeypatch):
    """A later `since` skips the changes in between, so the advice must be to
    split `entities`, and it must say a list endpoint shows no deletions."""
    full = [{"Id": str(i)} for i in range(CDC_RESPONSE_CAP)]
    client = _FakeClient(_cdc(Bill=full))

    with pytest.raises(QboUnavailable) as info:
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    detail = info.value.detail
    assert "later" not in detail
    assert "entities" in detail
    assert "deletions" in detail


@pytest.mark.parametrize(
    "answer",
    [
        {"CDCResponse": [{"Fault": {"Error": [{"code": "10000"}]}}]},
        {"CDCResponse": [{}]},
        {
            "CDCResponse": [
                {
                    "QueryResponse": [
                        {"Invoice": [EDITED_INVOICE]},
                        {"Fault": {"Error": [{"code": "5000"}], "type": "ValidationFault"}},
                    ]
                }
            ]
        },
        {"CDCResponse": [{"QueryResponse": ["not a group"]}]},
        # CodeRabbit on #101: a Fault beside a QueryResponse in one element.
        {
            "CDCResponse": [
                {
                    "QueryResponse": [{"Invoice": [EDITED_INVOICE]}],
                    "Fault": {"Error": [{"code": "10000"}]},
                }
            ]
        },
        # CodeRabbit on #101: an entity payload that is not a list was dropped
        # while the other groups returned with a watermark.
        {"CDCResponse": [{"QueryResponse": [{"Invoice": [EDITED_INVOICE]}, {"Bill": {"Id": "77"}}]}]},
        {"CDCResponse": [{"QueryResponse": [{"Invoice": [EDITED_INVOICE]}, {"Bill": None}]}]},
        {"CDCResponse": "not a list"},
        {"CDCResponse": None},
        {"CDCResponse": 5},
        {"CDCResponse": [None]},
        {"CDCResponse": {"QueryResponse": []}},
        {"CDCResponse": [{"QueryResponse": {"Invoice": [EDITED_INVOICE]}}]},
    ],
    ids=["fault-in-element", "no-queryresponse", "fault-in-group", "group-not-a-dict",
         "fault-beside-queryresponse", "entity-payload-dict", "entity-payload-null",
         "cdcresponse-not-a-list", "queryresponse-not-a-list",
         "cdcresponse-null", "cdcresponse-int", "element-null", "cdcresponse-dict"],
)
def test_an_element_without_a_queryresponse_is_unavailable_not_empty(
    monkeypatch, answer
):
    client = _FakeClient(answer=answer)

    with pytest.raises(QboUnavailable):
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))


def test_an_unknown_scalar_beside_an_entity_list_is_tolerated(monkeypatch):
    # Only a known entity whose payload is not a list fails the answer; a
    # scalar QuickBooks adds later must not take the feed down.
    answer = _cdc(Invoice=[EDITED_INVOICE])
    answer["CDCResponse"][0]["QueryResponse"][0]["moreResults"] = False
    client = _FakeClient(answer)

    rows = asyncio.run(_svc(monkeypatch, client).get_changes(1, T))

    assert [r["id"] for r in rows] == ["142"]


def test_a_group_under_the_cap_is_returned(monkeypatch):
    under = [{"Id": str(i)} for i in range(CDC_RESPONSE_CAP - 1)]
    client = _FakeClient(_cdc(Bill=under))

    rows = asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert len(rows) == CDC_RESPONSE_CAP - 1


def test_a_quickbooks_refusal_is_raised_with_its_text(monkeypatch):
    """A `since` outside the window is QuickBooks' refusal, never an empty 200."""
    refusal = ValidationException("changedSince is too far in the past", 2020)
    client = _FakeClient(raises=refusal)

    with pytest.raises(HTTPException) as info:
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert info.value.status_code == 400
    assert "changedSince is too far in the past" in info.value.detail


def test_an_unmapped_sdk_exception_propagates_unchanged(monkeypatch):
    original = AuthorizationException("token expired", 401)
    client = _FakeClient(raises=original)

    with pytest.raises(AuthorizationException) as info:
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert info.value is original


def test_a_bare_quickbooks_exception_outside_the_fault_range_propagates(monkeypatch):
    original = QuickbooksException("unreadable JSON", 0)
    client = _FakeClient(raises=original)

    with pytest.raises(QuickbooksException) as info:
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))
    assert info.value is original


def test_a_swallowed_fault_is_unavailable_not_empty(monkeypatch):
    """make_request returns None for a Fault with an empty Error list."""
    client = _FakeClient(answer=None)

    with pytest.raises(QboUnavailable):
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))


def test_an_answer_without_cdcresponse_is_unavailable_not_empty(monkeypatch):
    client = _FakeClient(answer={"time": "2026-09-18T12:30:00-07:00"})

    with pytest.raises(QboUnavailable):
        asyncio.run(_svc(monkeypatch, client).get_changes(1, T))


# Each default entity's list route, so a CDC row can be re-read through this
# API. Changing CDC_DEFAULT_ENTITIES means changing this map too.
DEFAULT_ENTITY_LIST_ROUTES = {
    "Account": "/api/accounts/",
    "Bill": "/api/bills/",
    "BillPayment": "/api/bill-payments/",
    "Class": "/api/reference/classes",
    "CreditMemo": "/api/credit-memos/",
    "Customer": "/api/customers/",
    "Department": "/api/departments/",
    "Deposit": "/api/deposits/",
    "Employee": "/api/employees/",
    "Estimate": "/api/estimates/",
    "Invoice": "/api/invoices/",
    "Item": "/api/items/",
    "JournalEntry": "/api/journal-entries/",
    "Payment": "/api/payments/",
    "PaymentMethod": "/api/reference/payment-methods",
    "Purchase": "/api/purchases/",
    "PurchaseOrder": "/api/purchase-orders/",
    "RefundReceipt": "/api/refund-receipts/",
    "SalesReceipt": "/api/sales-receipts/",
    "Term": "/api/reference/terms",
    "Transfer": "/api/transfers/",
    "Vendor": "/api/vendors/",
    "VendorCredit": "/api/vendor-credits/",
}


def test_every_default_entity_has_a_list_route():
    from tests.test_result_paging import _api_list_routes

    paths = {r.path for r in _api_list_routes()}
    assert set(DEFAULT_ENTITY_LIST_ROUTES) == set(CDC_DEFAULT_ENTITIES)
    missing = {e: p for e, p in DEFAULT_ENTITY_LIST_ROUTES.items() if p not in paths}
    assert missing == {}
    assert set(CDC_DEFAULT_ENTITIES) <= CDC_SUPPORTED_ENTITIES


# Intuit's CDC guide names these as not supported by CDC. Asking for one is
# a 422 here, never a QuickBooks refusal later.
CDC_EXCLUDED_BY_INTUIT = {"JournalCode", "TaxAgency", "TimeActivity", "TaxCode", "TaxRate"}


def test_entities_intuit_excludes_from_cdc_are_not_accepted():
    assert CDC_SUPPORTED_ENTITIES & CDC_EXCLUDED_BY_INTUIT == set()
    assert set(CDC_DEFAULT_ENTITIES) & CDC_EXCLUDED_BY_INTUIT == set()


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class _ChangesService:
    """Answers get_changes from a list of (entity, id, last_updated) records."""

    def __init__(self, records=None, on_call=None):
        self.records = records if records is not None else []
        self.on_call = on_call
        self.calls: list[dict] = []

    async def get_changes(self, **kwargs):
        self.calls.append(kwargs)
        rows = [
            {"entity": e, "id": i, "deleted": False, "record": {"Id": i}}
            for e, i, updated in self.records
            if updated >= kwargs["since"]
        ]
        if self.on_call is not None:
            self.on_call(self)
        return rows


@pytest.fixture(autouse=True)
def _clock_near_t(monkeypatch):
    # T is a fixed instant; keep the route's clock a day after it so the
    # 30-day window check sees T as recent. Tests that set their own clock
    # override this.
    monkeypatch.setattr(changes, "utcnow", lambda: T + timedelta(days=1))


@pytest.mark.parametrize(
    "age, status",
    [
        (timedelta(days=29), 200),
        (timedelta(days=30) - timedelta(hours=1, minutes=1), 200),
        # At the edge QuickBooks reads the request a moment later, by which
        # time the `since` is past 30 days and would come back clipped.
        (timedelta(days=30) - timedelta(minutes=30), 422),
        (timedelta(days=30), 422),
        (timedelta(days=31), 422),
        (timedelta(days=35), 422),
    ],
)
def test_since_beyond_the_30_day_window_is_422_and_reaches_no_service(
    monkeypatch, age, status
):
    # Measured 2026-12-11 on sandbox 5: QuickBooks answers 31 and 35 days with
    # the same rows as 30, silently clipping the window.
    now = datetime(2026, 12, 11, 13, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(changes, "utcnow", lambda: now)
    service = _ChangesService()
    since = (now - age).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = _app(service).get("/api/changes", params={"company_id": 1, "since": since})

    assert res.status_code == status, res.text
    if status == 422:
        (err,) = res.json()["detail"]
        assert err["loc"] == ["query", "since"]
        assert "30 days" in err["msg"]
        assert "full rebuild" in err["msg"]
        assert service.calls == []
    else:
        assert len(service.calls) == 1


def test_default_entities_are_the_measured_list():
    # TRD-008: each name was sent alone to /api/changes on sandbox 5 on
    # 2026-12-11 and QuickBooks answered 200 for every one. Changing the
    # defaults means measuring again.
    from app.services.qbo_service import CDC_DEFAULT_ENTITIES

    assert sorted(CDC_DEFAULT_ENTITIES) == sorted([
        "Account", "Bill", "BillPayment", "Class", "CreditMemo", "Customer",
        "Department", "Deposit", "Employee", "Estimate", "Invoice", "Item",
        "JournalEntry", "Payment", "PaymentMethod", "Purchase", "PurchaseOrder",
        "RefundReceipt", "SalesReceipt", "Term", "Transfer", "Vendor",
        "VendorCredit",
    ])


def _app(service, *, verify=None, db=None):
    app = FastAPI()
    app.include_router(changes.router, prefix="/api")
    if verify is None:
        app.dependency_overrides[verify_api_key] = lambda: None
    if db is not None:
        app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[changes._get_service] = lambda: service
    return TestClient(app)


def test_entities_are_passed_down_exactly():
    service = _ChangesService()
    res = _app(service).get(
        "/api/changes",
        params={"company_id": 1, "since": T_TEXT, "entities": "Invoice,Bill"},
    )

    assert res.status_code == 200, res.text
    assert service.calls[0]["entities"] == ["Invoice", "Bill"]
    assert service.calls[0]["since"] == T


def test_no_entities_means_the_default_set():
    service = _ChangesService()
    _app(service).get("/api/changes", params={"company_id": 1, "since": T_TEXT})

    assert service.calls[0]["entities"] is None


@pytest.mark.parametrize(
    "entities", ["Invoice,Widget", "Invoice,", "invoice", "Invoice,TimeActivity"]
)
def test_an_unknown_entity_is_422_and_reaches_no_service(entities):
    service = _ChangesService()
    res = _app(service).get(
        "/api/changes",
        params={"company_id": 1, "since": T_TEXT, "entities": entities},
    )

    assert res.status_code == 422, res.text
    (err,) = res.json()["detail"]
    assert err["loc"] == ["query", "entities"]
    assert service.calls == []


def test_a_naive_since_is_422_and_reaches_no_service():
    service = _ChangesService()
    res = _app(service).get(
        "/api/changes", params={"company_id": 1, "since": "2026-09-18T14:00:00"}
    )

    assert res.status_code == 422, res.text
    (err,) = res.json()["detail"]
    assert err["loc"] == ["query", "since"]
    assert "offset" in err["msg"]
    assert service.calls == []


def test_since_is_required():
    service = _ChangesService()
    res = _app(service).get("/api/changes", params={"company_id": 1})

    assert res.status_code == 422
    assert service.calls == []


def test_the_body_is_a_bare_array_of_rows():
    service = _ChangesService([("Invoice", "142", T)])
    res = _app(service).get("/api/changes", params={"company_id": 1, "since": T_TEXT})

    assert res.json() == [
        {"entity": "Invoice", "id": "142", "deleted": False, "record": {"Id": "142"}}
    ]


def test_watermark_is_utc_and_before_the_request_started(monkeypatch):
    start = datetime(2026, 9, 18, 19, 30, 0, 500000, tzinfo=timezone.utc)
    monkeypatch.setattr(changes, "utcnow", lambda: start)
    res = _app(_ChangesService()).get(
        "/api/changes", params={"company_id": 1, "since": T_TEXT}
    )

    mark = res.headers[changes.WATERMARK_HEADER]
    assert mark == "2026-09-18T19:28:00Z"
    assert datetime.fromisoformat(mark.replace("Z", "+00:00")) <= start


def test_watermark_leaves_no_gap_for_an_edit_during_the_call(monkeypatch):
    """A record edited while the first call runs comes back on the second."""
    start = datetime(2026, 9, 18, 19, 30, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(changes, "utcnow", lambda: start)

    def edit_mid_call(service):
        if len(service.calls) == 1:
            service.records.append(("Invoice", "900", start + timedelta(seconds=5)))

    service = _ChangesService([("Bill", "1", start - timedelta(minutes=10))], edit_mid_call)
    client = _app(service)

    first = client.get("/api/changes", params={"company_id": 1, "since": T_TEXT})
    assert [r["id"] for r in first.json()] == ["1"]

    mark = first.headers[changes.WATERMARK_HEADER]
    second = client.get("/api/changes", params={"company_id": 1, "since": mark})
    assert "900" in [r["id"] for r in second.json()]


def test_a_reused_watermark_overlaps_and_never_returns_fewer(monkeypatch):
    start = datetime(2026, 9, 18, 19, 30, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(changes, "utcnow", lambda: start)
    near = start - timedelta(seconds=30)
    service = _ChangesService([("Invoice", "5", near)])
    client = _app(service)

    first = client.get("/api/changes", params={"company_id": 1, "since": T_TEXT})
    mark = first.headers[changes.WATERMARK_HEADER]
    again = client.get("/api/changes", params={"company_id": 1, "since": mark})
    once_more = client.get("/api/changes", params={"company_id": 1, "since": mark})

    assert [r["id"] for r in again.json()] == ["5"]
    assert once_more.json() == again.json()


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDB:
    def __init__(self, api_key):
        self._api_key = api_key

    def execute(self, *a, **k):
        return _FakeResult(self._api_key)

    def commit(self):
        pass


def test_a_key_for_another_company_is_403_before_any_quickbooks_call():
    key = SimpleNamespace(
        id=1, company_id=1, is_active=True, can_write=False, last_used_at=None
    )
    service = _ChangesService()
    client = _app(service, verify=True, db=_FakeDB(key))

    res = client.get(
        "/api/changes",
        params={"company_id": 5, "since": T_TEXT},
        headers={"X-API-Key": "fqbo_test"},
    )

    assert res.status_code == 403, res.text
    assert service.calls == []
