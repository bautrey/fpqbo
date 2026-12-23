"""Deletes and voids answer from what QuickBooks holds afterwards (#130, #30, #133).

The bill and invoice routes built their own {"status": "Deleted"} answer whatever the SDK
returned, so a delete whose answer was lost read as a success. They also
answered 500 for a record that is not there, and logged no refusal. The journal
entry void showed that even a 200 proves nothing: the entry stayed posted.
"""

import logging
from types import SimpleNamespace

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from quickbooks.exceptions import (
    ObjectNotFoundException,
    QuickbooksException,
    ValidationException,
)

from app.dependencies.api_auth import verify_api_key
from app.routers import (
    bill_payments,
    bills,
    invoices,
    journal_entries,
    payments,
    vendor_credits,
)
from app.services import qbo_service as mod
from app.services.qbo_service import QBOService

ROUTES = [
    pytest.param(bills, "Bill", "/bills/71903", id="bill"),
    pytest.param(invoices, "Invoice", "/invoices/71903", id="invoice"),
    pytest.param(journal_entries, "JournalEntry", "/journal-entries/71903", id="journal-entry"),
]


class _Client:
    """The two SDK client calls a delete makes. An exception is raised, anything else returned.

    `after` is what a read finds once the delete was sent; by default the record
    is still there.
    """

    def __init__(self, entity, read=None, delete=None, after=None):
        read = read or {entity: {"Id": "71903", "SyncToken": "3", "TotalAmt": 5}}
        self.answers = {"read": read, "delete": delete}
        self.after = after or read
        self.calls = []

    def _answer(self, call):
        self.calls.append(call)
        answer = self.answers[call]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get_single_object(self, *args, **kwargs):
        return self._answer("read")

    def delete_object(self, *args, **kwargs):
        self.answers["read"] = self.after
        return self._answer("delete")

    # A bill update posts for itself, and so does a void.
    api_url, company_id = "https://qbo.test/v3", "r1"
    post = delete_object


GONE = ObjectNotFoundException("Object Not Found", 610, "")
UNREADABLE = QuickbooksException("Error reading json response", 10000)
CUT_OFF = requests.exceptions.ChunkedEncodingError("Connection broken")


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(mod, "QBO_RETRY_BACKOFF_SECONDS", (0, 0))


def _send(monkeypatch, module, path, client, method="DELETE", body=None):
    svc = QBOService(db=None)
    monkeypatch.setattr(svc, "_get_company", lambda cid: SimpleNamespace(id=cid, code="T"))
    monkeypatch.setattr(svc, "_get_client", lambda company: client)
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[verify_api_key] = lambda: None
    app.dependency_overrides[module._get_service] = lambda: svc
    return TestClient(app).request(method, path, params={"company_id": 1}, json=body)


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_confirmed_delete_keeps_its_answer(monkeypatch, module, entity, path):
    client = _Client(entity, delete={entity: {"Id": "71903", "status": "Deleted"}}, after=GONE)

    res = _send(monkeypatch, module, path, client)

    assert (res.status_code, res.json()) == (200, {"Id": "71903", "status": "Deleted"})


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_lost_answer_is_never_reported_as_deleted(monkeypatch, module, entity, path):
    """The SDK returns None when QuickBooks sent a Fault with no errors in it."""
    client = _Client(entity, delete=None)

    res = _send(monkeypatch, module, path, client)

    assert res.status_code == 503, res.text
    assert "71903 is still in QuickBooks" in res.json()["detail"]
    assert client.calls == ["read", "delete", "read"]


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_delete_quickbooks_acknowledged_but_did_not_make_is_a_503(
    monkeypatch, caplog, module, entity, path
):
    client = _Client(entity, delete={entity: {"Id": "71903", "status": "Deleted"}})

    with caplog.at_level(logging.ERROR, logger=mod.__name__):
        res = _send(monkeypatch, module, path, client)

    assert res.status_code == 503, res.text
    assert "still there after a delete" in caplog.text


@pytest.mark.parametrize(
    "answer",
    [None, UNREADABLE, CUT_OFF, GONE],
    ids=["empty-fault", "unreadable", "cut-off", "someone-else-deleted-it"],
)
@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_lost_answer_is_settled_by_the_re_read(monkeypatch, module, entity, path, answer):
    client = _Client(entity, delete=answer, after=GONE)

    res = _send(monkeypatch, module, path, client)

    assert (res.status_code, res.json()) == (200, {"Id": "71903", "status": "Deleted"})
    assert client.calls == ["read", "delete", "read"]


def test_a_lost_vendor_credit_answer_is_settled_by_the_re_read(monkeypatch):
    client = _Client("VendorCredit", after=GONE)

    res = _send(monkeypatch, vendor_credits, "/vendor-credits/71903", client)

    assert (res.status_code, res.json()) == (
        200, {"VendorCredit": {"Id": "71903", "status": "Deleted"}}
    )


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_an_unreadable_record_after_a_delete_is_an_unknown_outcome(monkeypatch, module, entity, path):
    client = _Client(entity, delete={entity: {"status": "Deleted"}}, after=UNREADABLE)

    res = _send(monkeypatch, module, path, client)

    assert res.status_code == 503, res.text
    assert "outcome is unknown" in res.json()["detail"]
    assert client.calls.count("delete") == 1


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_only_a_missing_record_reads_as_missing(monkeypatch, module, entity, path):
    """A caller takes a 404 as "already gone", so no other fault may produce one."""
    client = _Client(entity, read=ValidationException("Authorization Failure", 3100, ""))

    res = _send(monkeypatch, module, path, client)

    assert res.status_code != 404, res.text
    assert client.calls == ["read"]


VOIDS = [
    pytest.param(invoices, "Invoice", "/invoices/71903/void", id="invoice"),
    pytest.param(payments, "Payment", "/payments/71903/void", id="payment"),
    pytest.param(bill_payments, "BillPayment", "/bill-payments/71903/void", id="bill-payment"),
]


@pytest.mark.parametrize("module,entity,path", VOIDS)
def test_a_void_quickbooks_acknowledged_but_did_not_make_is_a_503(
    monkeypatch, caplog, module, entity, path
):
    """What the journal entry void did on the sandbox: 200, and the entry unchanged."""
    client = _Client(entity, delete={entity: {"Id": "71903"}})

    with caplog.at_level(logging.ERROR, logger=mod.__name__):
        res = _send(monkeypatch, module, path, client, "POST")

    assert res.status_code == 503, res.text
    assert "does not read as voided" in res.json()["detail"]
    assert "does not read as voided" in caplog.text


@pytest.mark.parametrize("answer", [None, UNREADABLE], ids=["empty-fault", "unreadable"])
@pytest.mark.parametrize("module,entity,path", VOIDS)
def test_a_lost_void_answer_is_settled_by_the_re_read(monkeypatch, module, entity, path, answer):
    voided = {entity: {"Id": "71903", "TotalAmt": 0, "Line": [], "PrivateNote": "Voided"}}
    client = _Client(entity, delete=answer, after=voided)

    res = _send(monkeypatch, module, path, client, "POST")

    assert res.status_code == 200, res.text
    assert res.json()["already_voided"] is False
    assert client.calls == ["read", "delete", "read"]


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_missing_record_is_a_404_and_nothing_is_deleted(monkeypatch, module, entity, path):
    client = _Client(entity, read=ObjectNotFoundException("Object Not Found", 610, ""))

    res = _send(monkeypatch, module, path, client)

    assert res.status_code == 404, res.text
    assert client.calls == ["read"]


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_refusal_is_a_400_and_is_logged(monkeypatch, caplog, module, entity, path):
    refusal = QuickbooksException("Account Period Closed", 6200, "closed through 2025-12-31")
    client = _Client(entity, delete=refusal)

    with caplog.at_level(logging.WARNING, logger=mod.__name__):
        res = _send(monkeypatch, module, path, client)

    assert res.status_code == 400, res.text
    assert res.json()["detail"].startswith("QBO refused:")
    assert "closed through 2025-12-31" in res.json()["detail"]
    assert "code 6200: Account Period Closed" in caplog.text


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_delete_that_fails_in_transit_is_sent_once_and_logged(
    monkeypatch, caplog, module, entity, path
):
    """10000 is a reply the SDK could not read. Here the record is still there."""
    client = _Client(entity, delete=UNREADABLE)

    with caplog.at_level(logging.ERROR):
        res = _send(monkeypatch, module, path, client)

    assert res.status_code == 503, res.text
    assert client.calls == ["read", "delete", "read"]
    assert "Error reading json response" in caplog.text


@pytest.mark.parametrize(
    "module,entity,path,method,body",
    [
        (bills, "Bill", "/bills/71903", "POST", {"SyncToken": "3"}),
        (vendor_credits, "VendorCredit", "/vendor-credits/71903", "DELETE", None),
    ],
    ids=["bill-update", "vendor-credit-delete"],
)
def test_every_lost_answer_is_a_503_and_is_logged(
    monkeypatch, caplog, module, entity, path, method, body
):
    """#60: the bill update answered 200 "Updated". The vendor credit delete logged nothing."""
    with caplog.at_level(logging.ERROR, logger=mod.__name__):
        res = _send(monkeypatch, module, path, _Client(entity), method, body)

    assert res.status_code == 503, res.text
    assert "71903" in res.json()["detail"]
    assert "71903" in caplog.text


def test_a_journal_entry_void_is_refused_and_sends_nothing(monkeypatch):
    """#133: it answered 200 and QuickBooks left the entry posted."""
    client = _Client("JournalEntry", delete={"JournalEntry": {"Id": "71903"}})

    res = _send(monkeypatch, journal_entries, "/journal-entries/71903/void", client, "POST")

    assert res.status_code == 400, res.text
    assert "DELETE /api/journal-entries/71903" in res.json()["detail"]
    assert client.calls == []
