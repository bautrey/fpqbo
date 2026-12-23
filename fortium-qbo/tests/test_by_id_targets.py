"""Every by-id route touches the record and the company the caller named (#38).

Most fakes in this suite return the same row whatever id they are asked for,
so replacing the caller's id with a literal, on a delete or a void included,
left the suite green. A change that deleted a different bill would have passed.

These tests run the real app, router, service and SDK and replace only the
network call, `QuickBooks.process_request`. Each row of the table lists every
request a route may send, in order, so a wrong id, a wrong company, a wrong
record type, an extra write or a missing one all fail.
"""

import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from quickbooks.client import QuickBooks

from app.database import get_db
from app.dependencies.api_auth import verify_api_key
from app.main import app
from app.services import qbo_service as mod
from app.services.qbo_service import QBOService

COMPANY = 4
RECORD = 71903
LINKED_PAYMENT = "55021"

READS = {
    "/api/accounts/{account_id}": "Account",
    "/api/attachments/{entity_id}": "Attachable",
    "/api/bill-payments/{entity_id}": "BillPayment",
    "/api/bills/{bill_id}": "Bill",
    "/api/credit-memos/{entity_id}": "CreditMemo",
    "/api/customers/{customer_id}": "Customer",
    "/api/departments/{entity_id}": "Department",
    "/api/deposits/{entity_id}": "Deposit",
    "/api/employees/{entity_id}": "Employee",
    "/api/estimates/{entity_id}": "Estimate",
    "/api/invoices/{invoice_id}": "Invoice",
    "/api/items/{entity_id}": "Item",
    "/api/journal-entries/{entity_id}": "JournalEntry",
    "/api/payments/{payment_id}": "Payment",
    "/api/purchase-orders/{entity_id}": "PurchaseOrder",
    "/api/purchases/{entity_id}": "Purchase",
    "/api/recurring-transactions/{entity_id}": "RecurringTransaction",
    "/api/reference/classes/{entity_id}": "Class",
    "/api/reference/currencies/{entity_id}": "CompanyCurrency",
    "/api/reference/customer-types/{entity_id}": "CustomerType",
    "/api/reference/payment-methods/{entity_id}": "PaymentMethod",
    "/api/reference/terms/{entity_id}": "Term",
    "/api/refund-receipts/{entity_id}": "RefundReceipt",
    "/api/sales-receipts/{entity_id}": "SalesReceipt",
    "/api/tax/agencies/{entity_id}": "TaxAgency",
    "/api/tax/codes/{entity_id}": "TaxCode",
    "/api/tax/rates/{entity_id}": "TaxRate",
    "/api/time-activities/{entity_id}": "TimeActivity",
    "/api/transfers/{entity_id}": "Transfer",
    "/api/vendor-credits/{entity_id}": "VendorCredit",
    "/api/vendors/{vendor_id}": "Vendor",
}

# (method, path) -> (request body, record type, what is done to it, in order)
OTHERS = {
    ("DELETE", "/api/bills/{bill_id}"): (None, "Bill", ["read", "delete", "read"]),
    ("DELETE", "/api/invoices/{invoice_id}"): (None, "Invoice", ["read", "delete", "read"]),
    ("DELETE", "/api/journal-entries/{entity_id}"): (
        None, "JournalEntry", ["read", "delete", "read"]),
    ("DELETE", "/api/vendor-credits/{entity_id}"): (
        None, "VendorCredit", ["read", "delete", "read"]),
    ("POST", "/api/bill-payments/{entity_id}/void"): (
        None, "BillPayment", ["read", "update+void", "read"]),
    ("POST", "/api/invoices/{invoice_id}/void"): (None, "Invoice", ["read", "void", "read"]),
    ("POST", "/api/payments/{entity_id}/void"): (
        None, "Payment", ["read", "update+void", "read"]),
    ("POST", "/api/accounts/{account_id}/activate"): (None, "Account", ["read", "update"]),
    ("POST", "/api/accounts/{account_id}/deactivate"): (None, "Account", ["read", "update"]),
    ("POST", "/api/vendors/{vendor_id}/activate"): (None, "Vendor", ["read", "update"]),
    ("POST", "/api/vendors/{vendor_id}/deactivate"): (None, "Vendor", ["read", "update"]),
    ("PATCH", "/api/vendors/{vendor_id}"): ({"Vendor1099": True}, "Vendor", ["read", "update"]),
    ("PATCH", "/api/customers/{customer_id}"): (
        {"DisplayName": "Renamed"}, "Customer", ["read", "update"]),
    ("PATCH", "/api/invoices/{invoice_id}"): (
        {"EmailStatus": "EmailSent"}, "Invoice", ["read", "update"]),
    # The body's own Id must lose to the one in the path.
    ("POST", "/api/bills/{bill_id}"): (
        {"Id": "1", "SyncToken": "7", "PrivateNote": "x"}, "Bill", ["update"]),
    ("GET", "/api/invoices/{invoice_id}/pdf"): (None, "Invoice", ["pdf"]),
}

BY_BILL = ("GET", "/api/bill-payments/by-bill/{bill_id}")
# QuickBooks has no journal entry void, so this refuses without sending anything.
VOID_JOURNAL_ENTRY = ("POST", "/api/journal-entries/{entity_id}/void")

CASES = {("GET", path): (None, entity, ["read"]) for path, entity in READS.items()} | OTHERS


def _realm(company_id):
    return f"realm-{company_id}"


@pytest.fixture
def wire(monkeypatch):
    """The app with QuickBooks replaced at the network call. Yields the requests sent."""
    sent = []
    done = {}  # record -> the delete or void it has had
    names = {name.lower(): name for name in QuickBooks._BUSINESS_OBJECTS}

    def process_request(self, request_type, url, headers="", params="", data=""):
        # /v3/company/{realm}/{entity}[/{id}[/pdf]]
        realm, kind, *rest = urlsplit(url).path.split("/")[3:]
        if kind == "query":
            sent.append(("query", realm, data))
            rows = {"BillPayment": [{"Id": LINKED_PAYMENT}]}
            return _answer({"QueryResponse": rows})
        if request_type == "GET":
            record_id = rest[0]
            action = "pdf" if rest[1:] == ["pdf"] else "read"
        else:
            record_id = json.loads(data)["Id"]
            action = "+".join(params[k] for k in ("operation", "include") if k in params)
        record = (realm, names[kind], record_id)
        sent.append((action, *record))
        if action == "read" and done.get(record) == "delete":
            return _answer({"Fault": {"type": "ValidationFault", "Error": [
                {"Message": "Object Not Found", "Detail": "gone", "code": "610"}]}})
        if action == "delete" or action.endswith("void"):
            done[record] = action
        voided = {"TotalAmt": 0, "PrivateNote": "Voided"} if record in done else {}
        # The record answers with the id it was asked for, so a write built
        # from a wrongly fetched record carries the wrong id too. Active is
        # neither True nor False, so no update is skipped as already done.
        return _answer({names[kind]: {
            "Id": record_id, "SyncToken": "7", "TotalAmt": 10, "Active": "unset",
            "LinkedTxn": [{"TxnId": LINKED_PAYMENT, "TxnType": "BillPaymentCheck"}], **voided,
        }})

    def _answer(body):
        return SimpleNamespace(status_code=200, text=json.dumps(body), content=b"%PDF")

    def company(_model, company_id):
        # Every id resolves, so a wrong company shows up as a wrong realm
        # rather than as a 404.
        return SimpleNamespace(
            id=company_id, realm_id=_realm(company_id), code=f"T-{company_id}", region="US",
            is_sandbox=False, token_status="active", token_expires_at=None,
            access_token="test", refresh_token="test",
        )

    monkeypatch.setattr(QuickBooks, "process_request", process_request)
    monkeypatch.setattr(mod, "AuthClient", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(type(mod.settings), "get_qbo_credentials", lambda *a, **k: ("id", "secret"))
    monkeypatch.setattr(QBOService, "_needs_refresh", lambda self, company: False)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: SimpleNamespace(get=company))
    monkeypatch.setitem(app.dependency_overrides, verify_api_key, lambda: None)
    return sent


def _call(method, path, body=None, status=200):
    url = path[: path.index("{")] + str(RECORD) + path[path.index("}") + 1 :]
    response = TestClient(app).request(method, url, params={"company_id": COMPANY}, json=body)
    assert response.status_code == status, response.text


@pytest.mark.parametrize("route", CASES, ids=" ".join)
def test_only_the_named_record_in_the_named_company_is_touched(wire, route):
    body, entity, actions = CASES[route]

    _call(*route, body)

    assert wire == [(action, _realm(COMPANY), entity, str(RECORD)) for action in actions]


def test_payments_by_bill_reads_the_named_bill_and_only_its_payments(wire):
    _call(*BY_BILL)

    read, query = wire
    assert read == ("read", _realm(COMPANY), "Bill", str(RECORD))
    assert query[:2] == ("query", _realm(COMPANY))
    assert f"Id in ('{LINKED_PAYMENT}')" in query[2]


def test_voiding_a_journal_entry_sends_nothing(wire):
    _call(*VOID_JOURNAL_ENTRY, status=400)

    assert wire == []


def test_every_by_id_route_is_in_the_table():
    """A new by-id route has to say which requests it sends."""
    served = {
        (method, route.path)
        for route in iter_route_contexts(app.routes)
        for method in getattr(route, "methods", None) or ()
        # /api/qbo is the admin's connect/disconnect, not a QuickBooks record.
        if (route.path or "").startswith("/api/")
        and not route.path.startswith("/api/qbo/")
        and "_id}" in route.path
    }

    assert served == set(CASES) | {BY_BILL, VOID_JOURNAL_ENTRY}
