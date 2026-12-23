"""Invoice writes: create, EmailStatus patch, PDF download, void (#113 batch A).

PartnerConnect still creates and sends invoices through Make: 564801 creates
them (modules 37 and 80), and 564800 downloads the PDF (module 11) and marks
the invoice EmailSent (module 46). These endpoints replace those modules.

Create sends a plain dict, never `Invoice().to_json()`. The SDK object starts
with TotalAmt "", GlobalTaxCalculation "TaxExcluded", ExchangeRate 1,
AllowIPNPayment true and empty dates, and sends them all (the #112 class).
"""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from quickbooks.exceptions import ObjectNotFoundException, QuickbooksException, SevereException

from app.dependencies.api_auth import verify_api_key
from app.exceptions import QboBadPayload, QboNotFound
from app.routers import invoices
from app.services import qbo_service as qs
from app.services.qbo_service import QBOService, QboWriteUnconfirmed, build_invoice_payload


def _run(coro):
    return asyncio.run(coro)


# Make 564801 module 37's shape: three SalesItemLineDetail lines, Qty 1.
MAKE_BODY = {
    "CustomerRef": {"value": "58"},
    "TxnDate": "2026-12-01",
    "DueDate": "2026-12-31",
    "SalesTermRef": {"value": "3"},
    "BillEmail": {"Address": "invoices@example.com"},
    "CustomField": [{"DefinitionId": "3", "StringValue": "PO-1234"}],
    "CustomerMemo": {"value": "Pay by ACH"},
    "AllowOnlineACHPayment": True,
    "AllowOnlineCreditCardPayment": False,
    "Line": [
        {
            "DetailType": "SalesItemLineDetail",
            "Amount": 12500.0,
            "Description": "Services",
            "SalesItemLineDetail": {
                "ItemRef": {"value": "20"}, "Qty": 1, "UnitPrice": 12500.0,
                "ServiceDate": "2026-11-30",
            },
        },
        {
            "DetailType": "SalesItemLineDetail",
            "Amount": 0,
            "Description": "Expenses for this period: None",
            "SalesItemLineDetail": {"ItemRef": {"value": "14"}, "Qty": 1, "UnitPrice": 0},
        },
        {"DetailType": "DescriptionOnly", "Description": "Thank you"},
    ],
}


# ---------------------------------------------------------------------------
# build_invoice_payload
# ---------------------------------------------------------------------------


def test_the_payload_carries_only_what_the_caller_gave():
    payload = build_invoice_payload(MAKE_BODY)

    # None of the SDK's Invoice() defaults appear.
    for leaked in (
        "TotalAmt", "GlobalTaxCalculation", "ExchangeRate", "AllowIPNPayment",
        "EmailStatus", "PrintStatus", "Deposit", "ShipDate", "TrackingNum",
        "ApplyTaxAfterDiscount", "sparse", "SyncToken", "domain",
    ):
        assert leaked not in payload, leaked
    assert payload["CustomerRef"] == {"value": "58"}
    assert payload["AllowOnlineACHPayment"] is True
    assert payload["CustomField"] == [
        {"Type": "StringType", "DefinitionId": "3", "StringValue": "PO-1234"}
    ]
    assert payload["Line"][0]["SalesItemLineDetail"]["ItemRef"] == {"value": "20"}
    assert payload["Line"][2] == {
        "DetailType": "DescriptionOnly", "Description": "Thank you", "DescriptionLineDetail": {},
    }


def test_ref_ids_are_sent_as_strings():
    body = {**MAKE_BODY, "CustomerRef": {"value": 58}}
    assert build_invoice_payload(body)["CustomerRef"] == {"value": "58"}


@pytest.mark.parametrize(
    "body, fragment",
    [
        ({**MAKE_BODY, "Id": "5"}, "not accepted: Id"),
        ({**MAKE_BODY, "SyncToken": "0"}, "not accepted: SyncToken"),
        ({**MAKE_BODY, "CustomerRefs": {"value": "1"}}, "not accepted: CustomerRefs"),
        ({k: v for k, v in MAKE_BODY.items() if k != "CustomerRef"}, "requires: CustomerRef"),
        ({**MAKE_BODY, "Line": []}, "requires: Line"),
        ({**MAKE_BODY, "Line": "x"}, "Line must be a list"),
        ({**MAKE_BODY, "CustomerRef": {"id": "1"}}, "CustomerRef must be"),
        ({**MAKE_BODY, "EmailStatus": "Sent"}, "EmailStatus must be one of"),
        ({**MAKE_BODY, "AllowOnlineACHPayment": "true"}, "AllowOnlineACHPayment has the wrong type"),
        ({**MAKE_BODY, "ExchangeRate": True}, "ExchangeRate has the wrong type"),
        ({**MAKE_BODY, "BillEmail": "a@b.c"}, "BillEmail must be"),
        ({**MAKE_BODY, "CustomerMemo": "hi"}, "CustomerMemo must be"),
        ({**MAKE_BODY, "CustomField": [{"StringValue": "x"}]}, "CustomField[0] must be"),
        ({**MAKE_BODY, "CustomField": [{"DefinitionId": "3"}]}, "CustomField[0] must be"),
        ({**MAKE_BODY, "Line": [{"DetailType": "GroupLineDetail"}]}, "DetailType must be"),
        ({**MAKE_BODY, "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 1,
                                 "SalesItemLineDetail": {}}]}, "ItemRef is required"),
        ({**MAKE_BODY, "Line": [{"DetailType": "SalesItemLineDetail", "Amount": "1",
                                 "SalesItemLineDetail": {"ItemRef": {"value": "1"}}}]},
         "Amount must be a number"),
        ({**MAKE_BODY, "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 1,
                                 "SalesItemLineDetail": {"ItemRef": {"value": "1"}, "Qtty": 1}}]},
         "fields not accepted: Qtty"),
        ({**MAKE_BODY, "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 1, "Bogus": 1,
                                 "SalesItemLineDetail": {"ItemRef": {"value": "1"}}}]},
         "Line[0] fields not accepted: Bogus"),
        ({**MAKE_BODY, "Line": [{"DetailType": "DescriptionOnly", "Amount": 5}]},
         "carries only Description"),
    ],
)
def test_a_bad_body_is_refused_before_anything_is_sent(body, fragment):
    with pytest.raises(QboBadPayload) as caught:
        build_invoice_payload(body)
    assert caught.value.status_code == 400
    assert fragment in caught.value.detail


# ---------------------------------------------------------------------------
# create_invoice (service)
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, response=None, raises=None):
        self.created = []
        self.response = response
        self.raises = raises
        self.pdf_calls = []

    def create_object(self, qbbo, request_body, request_id=None):
        self.created.append((qbbo, json.loads(request_body), request_id))
        if self.raises:
            raise self.raises
        return self.response

    def download_pdf(self, qbbo, item_id):
        self.pdf_calls.append((qbbo, item_id))
        if self.raises:
            raise self.raises
        return b"%PDF-1.4 fake"


def _svc(monkeypatch, client):
    svc = QBOService.__new__(QBOService)
    svc.db = None
    svc._clients = {}
    monkeypatch.setattr(QBOService, "_get_company", lambda self, cid: object())
    monkeypatch.setattr(QBOService, "_get_client", lambda self, c: client)
    return svc


def test_create_posts_the_built_payload_and_the_request_id(monkeypatch):
    client = _FakeClient(response={"Invoice": {"Id": "901", "DocNumber": "10050", "TotalAmt": 12500}})
    svc = _svc(monkeypatch, client)

    result = _run(svc.create_invoice(1, MAKE_BODY, request_id="rid-1"))

    assert len(client.created) == 1
    qbbo, sent, rid = client.created[0]
    assert qbbo == "Invoice" and rid == "rid-1"
    assert sent == build_invoice_payload(MAKE_BODY)
    assert result["Id"] == "901" and result["DocNumber"] == "10050"


def test_a_bad_body_never_reaches_quickbooks(monkeypatch):
    client = _FakeClient(response={"Invoice": {"Id": "1"}})
    svc = _svc(monkeypatch, client)

    with pytest.raises(QboBadPayload):
        _run(svc.create_invoice(1, {**MAKE_BODY, "Id": "7"}))
    assert client.created == []


def test_a_lost_answer_is_unconfirmed_not_a_plain_failure(monkeypatch):
    # The SDK raises the bare class with 10000 for an HTTP error or unreadable
    # JSON: no Fault was read, so the invoice may exist.
    client = _FakeClient(raises=QuickbooksException("boom", error_code=10000))
    svc = _svc(monkeypatch, client)

    with pytest.raises(QboWriteUnconfirmed):
        _run(svc.create_invoice(1, MAKE_BODY))
    assert len(client.created) == 1, "a create is never retried"


# ---------------------------------------------------------------------------
# EmailStatus / PDF (service)
# ---------------------------------------------------------------------------


def test_email_status_goes_through_set_field(monkeypatch):
    seen = {}

    async def _fake_set_field(self, entity, company_id, entity_id, field, value, *, label):
        seen.update(entity=entity, company_id=company_id, entity_id=entity_id,
                    field=field, value=value, label=label)
        return {"Id": str(entity_id), field: value}

    monkeypatch.setattr(QBOService, "_set_field", _fake_set_field)
    svc = _svc(monkeypatch, _FakeClient())

    result = _run(svc.set_invoice_email_status(1, 77, "EmailSent"))

    assert seen == {"entity": qs.Invoice, "company_id": 1, "entity_id": 77,
                    "field": "EmailStatus", "value": "EmailSent", "label": "Invoice"}
    assert result["EmailStatus"] == "EmailSent"


def test_pdf_downloads_the_named_invoice(monkeypatch):
    client = _FakeClient()
    svc = _svc(monkeypatch, client)

    assert _run(svc.get_invoice_pdf(1, 81272)) == b"%PDF-1.4 fake"
    assert client.pdf_calls == [("Invoice", 81272)]


def test_pdf_of_an_unknown_invoice_is_a_404(monkeypatch):
    client = _FakeClient(raises=ObjectNotFoundException("gone", error_code=610))
    svc = _svc(monkeypatch, client)

    with pytest.raises(QboNotFound) as caught:
        _run(svc.get_invoice_pdf(1, 5))
    assert caught.value.detail == "Invoice 5 not found"


# ---------------------------------------------------------------------------
# void_invoice (service)
# ---------------------------------------------------------------------------


class _Line:
    def __init__(self, amount):
        self.Amount = amount


class _FakeInvoice:
    calls: list[str] = []

    def __init__(self, entity_id="81272"):
        self.Id = entity_id
        self.SyncToken = "0"
        self.TotalAmt = 300.0
        self.Line = [_Line(200.0), _Line(100.0), _Line(300.0)]
        self.PrivateNote = None

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.existing = True
        cls.fetched_ids = []
        cls._instance = _FakeInvoice()

    @classmethod
    def get(cls, entity_id, qb=None):
        cls.calls.append("get")
        cls.fetched_ids.append(entity_id)
        if not cls.existing:
            raise ObjectNotFoundException("QB Object Not Found Exception", error_code=610)
        fresh = _FakeInvoice(cls._instance.Id)
        fresh.__dict__.update(cls._instance.__dict__)
        fresh.Line = [_Line(line.Amount) for line in cls._instance.Line]
        return fresh

    ack_lost = False

    def void(self, qb=None):
        type(self).calls.append("void")
        if type(self).ack_lost:
            # SDK 0.9.12: a Fault with an empty Error list makes make_request
            # return None; the books are unchanged as far as anyone knows.
            return None
        server = type(self)._instance
        # Measured shape, FOR-138 invoice 81272: lines kept, all zero.
        server.TotalAmt = 0
        server.Line = [_Line(0) for _ in server.Line]
        server.PrivateNote = "Voided"
        server.SyncToken = str(int(server.SyncToken) + 1)
        return {"Invoice": {"Id": self.Id}}

    def to_dict(self):
        return {"Id": self.Id, "TotalAmt": self.TotalAmt, "PrivateNote": self.PrivateNote,
                "Line": [line.Amount for line in self.Line], "SyncToken": self.SyncToken}


def _void_svc(monkeypatch):
    _FakeInvoice.reset()
    monkeypatch.setattr(_FakeInvoice, "ack_lost", False)
    monkeypatch.setattr("app.services.qbo_service.Invoice", _FakeInvoice)
    return _svc(monkeypatch, object())


def test_voiding_returns_the_re_read_voided_invoice(monkeypatch):
    svc = _void_svc(monkeypatch)

    result = _run(svc.void_invoice(1, 81272))

    assert _FakeInvoice.calls.count("void") == 1
    assert _FakeInvoice.fetched_ids == [81272, 81272]
    assert result["TotalAmt"] == 0 and result["PrivateNote"] == "Voided"
    assert result["already_voided"] is False


def test_a_lost_void_acknowledgement_is_never_reported_as_success(monkeypatch):
    # CodeRabbit on #117: void() returning None means the SDK swallowed a
    # Fault, so the outcome is unknown. Answer that, once, with no retry.
    from app.exceptions import QboUnavailable
    svc = _void_svc(monkeypatch)
    monkeypatch.setattr(_FakeInvoice, "ack_lost", True)

    with pytest.raises(QboUnavailable):
        _run(svc.void_invoice(1, 81272))
    assert _FakeInvoice.calls.count("void") == 1


def test_voiding_an_already_voided_invoice_is_a_no_op(monkeypatch):
    svc = _void_svc(monkeypatch)
    inv = _FakeInvoice._instance
    inv.TotalAmt, inv.Line, inv.PrivateNote = 0, [_Line(0), _Line(0), _Line(0)], "Voided"

    result = _run(svc.void_invoice(1, 81272))

    assert result["already_voided"] is True
    assert "void" not in _FakeInvoice.calls


def test_a_live_zero_dollar_invoice_is_still_voided(monkeypatch):
    """A $0 invoice nobody voided has no "Voided" note: the zero alone must
    not read as already voided, or the endpoint answers 200 and does nothing."""
    svc = _void_svc(monkeypatch)
    inv = _FakeInvoice._instance
    inv.TotalAmt, inv.Line = 0, [_Line(0)]

    result = _run(svc.void_invoice(1, 81272))

    assert "void" in _FakeInvoice.calls
    assert result["already_voided"] is False


def test_a_note_saying_voided_on_a_live_invoice_is_not_a_void(monkeypatch):
    svc = _void_svc(monkeypatch)
    _FakeInvoice._instance.PrivateNote = "Voided the old one, this replaces it"

    _run(svc.void_invoice(1, 81272))

    assert "void" in _FakeInvoice.calls


def test_an_unknown_invoice_is_a_404_and_nothing_is_voided(monkeypatch):
    svc = _void_svc(monkeypatch)
    _FakeInvoice.existing = False

    with pytest.raises(QboNotFound) as caught:
        _run(svc.void_invoice(1, 999999))

    assert caught.value.detail == "Invoice 999999 not found"
    assert "void" not in _FakeInvoice.calls


def test_the_void_is_not_retried_after_a_transient_fault(monkeypatch):
    svc = _void_svc(monkeypatch)
    calls = {"n": 0}
    real_get = _FakeInvoice.get.__func__

    def _flaky_get(cls, entity_id, qb=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise SevereException("QB Severe Exception", error_code=10000)
        return real_get(cls, entity_id, qb=qb)

    monkeypatch.setattr(_FakeInvoice, "get", classmethod(_flaky_get))

    # The re-read is a read, so it is retried; the void is not.
    monkeypatch.setattr("app.services.qbo_service.QBO_RETRY_BACKOFF_SECONDS", (0, 0))
    assert _run(svc.void_invoice(1, 81272))["TotalAmt"] == 0
    assert _FakeInvoice.calls.count("void") == 1


def test_a_610_after_the_void_is_not_reported_as_not_found(monkeypatch):
    svc = _void_svc(monkeypatch)
    seen = {"n": 0}
    real_get = _FakeInvoice.get.__func__

    def _vanishing_get(cls, entity_id, qb=None):
        seen["n"] += 1
        if seen["n"] == 2:
            raise ObjectNotFoundException("gone", error_code=610)
        return real_get(cls, entity_id, qb=qb)

    monkeypatch.setattr(_FakeInvoice, "get", classmethod(_vanishing_get))

    from app.exceptions import QboUnavailable

    with pytest.raises(QboUnavailable) as caught:
        _run(svc.void_invoice(1, 81272))
    assert not isinstance(caught.value, QboNotFound)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class _RouteService:
    def __init__(self):
        self.calls = []

    async def create_invoice(self, company_id, data, request_id=None):
        self.calls.append(("create", company_id, request_id))
        build_invoice_payload(data)
        return {"Id": "901"}

    async def set_invoice_email_status(self, company_id, invoice_id, value):
        self.calls.append(("email", company_id, invoice_id, value))
        return {"Id": str(invoice_id), "EmailStatus": value}

    async def get_invoice_pdf(self, company_id, invoice_id):
        self.calls.append(("pdf", company_id, invoice_id))
        return b"%PDF-1.4 fake"

    async def void_invoice(self, company_id, invoice_id):
        self.calls.append(("void", company_id, invoice_id))
        return {"Id": str(invoice_id), "already_voided": False}


def _client(service):
    app = FastAPI()
    app.include_router(invoices.router)
    app.dependency_overrides[verify_api_key] = lambda: None
    app.dependency_overrides[invoices._get_service] = lambda: service
    return TestClient(app, raise_server_exceptions=False)


def test_create_route_answers_201_and_passes_the_request_id():
    svc = _RouteService()
    r = _client(svc).post("/invoices/?company_id=1", json=MAKE_BODY, headers={"Request-Id": "abc"})
    assert r.status_code == 201, r.text
    assert svc.calls == [("create", 1, "abc")]


def test_create_route_refuses_a_bad_body_with_400():
    r = _client(_RouteService()).post("/invoices/?company_id=1", json={**MAKE_BODY, "Id": "1"})
    assert r.status_code == 400
    assert "not accepted: Id" in r.json()["detail"]


def test_patch_route_sets_email_status():
    svc = _RouteService()
    r = _client(svc).patch("/invoices/77?company_id=1", json={"EmailStatus": "EmailSent"})
    assert r.status_code == 200, r.text
    assert svc.calls == [("email", 1, 77, "EmailSent")]


@pytest.mark.parametrize(
    "body", [{}, {"EmailStatus": "Sent"}, {"DocNumber": "1"},
             {"EmailStatus": "EmailSent", "PrivateNote": "x"}, {"EmailStatus": True}],
)
def test_patch_route_refuses_anything_else(body):
    svc = _RouteService()
    r = _client(svc).patch("/invoices/77?company_id=1", json=body)
    assert r.status_code == 400
    assert svc.calls == []


def test_pdf_route_returns_pdf_bytes():
    svc = _RouteService()
    r = _client(svc).get("/invoices/81272/pdf?company_id=1")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF")
    assert svc.calls == [("pdf", 1, 81272)]


def test_void_route_calls_the_service():
    svc = _RouteService()
    r = _client(svc).post("/invoices/81272/void?company_id=1")
    assert r.status_code == 200
    assert svc.calls == [("void", 1, 81272)]
