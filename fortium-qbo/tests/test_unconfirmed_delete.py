"""DELETE on a bill or an invoice says "Deleted" only when QuickBooks did (#130, #30).

Both routes built their own {"status": "Deleted"} answer whatever the SDK
returned, so a delete whose answer was lost read as a success. They also
answered 500 for a record that is not there, and logged no refusal.
"""

import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from quickbooks.exceptions import ObjectNotFoundException, QuickbooksException

from app.dependencies.api_auth import verify_api_key
from app.routers import bills, invoices, journal_entries, vendor_credits
from app.services import qbo_service as mod
from app.services.qbo_service import QBOService

ROUTES = [
    pytest.param(bills, "Bill", "/bills/71903", id="bill"),
    pytest.param(invoices, "Invoice", "/invoices/71903", id="invoice"),
]


class _Client:
    """The two SDK client calls a delete makes. An exception is raised, anything else returned."""

    def __init__(self, entity, read=None, delete=None):
        self.answers = {
            "read": read or {entity: {"Id": "71903", "SyncToken": "3"}},
            "delete": delete,
        }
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
        return self._answer("delete")

    # A journal entry void posts for itself.
    api_url, company_id = "https://qbo.test/v3", "r1"
    post = delete_object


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
    client = _Client(entity, delete={entity: {"Id": "71903", "status": "Deleted"}})

    res = _send(monkeypatch, module, path, client)

    assert (res.status_code, res.json()) == (200, {"Id": "71903", "status": "Deleted"})


@pytest.mark.parametrize("module,entity,path", ROUTES)
def test_a_lost_answer_is_never_reported_as_deleted(monkeypatch, module, entity, path):
    """The SDK returns None when QuickBooks sent a Fault with no errors in it."""
    client = _Client(entity, delete=None)

    res = _send(monkeypatch, module, path, client)

    assert res.status_code == 503, res.text
    assert "71903" in res.json()["detail"]
    assert "unknown" in res.json()["detail"]
    assert client.calls == ["read", "delete"]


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
    """10000 is a reply the SDK could not read, so the delete may have happened."""
    client = _Client(entity, delete=QuickbooksException("Error reading json response", 10000))

    with caplog.at_level(logging.ERROR):
        res = _send(monkeypatch, module, path, client)

    assert res.status_code == 500, res.text
    assert client.calls == ["read", "delete"]
    assert "Error reading json response" in caplog.text


@pytest.mark.parametrize(
    "module,entity,path,method,body",
    [
        (bills, "Bill", "/bills/71903", "POST", {"SyncToken": "3"}),
        (journal_entries, "JournalEntry", "/journal-entries/71903/void", "POST", None),
        (vendor_credits, "VendorCredit", "/vendor-credits/71903", "DELETE", None),
    ],
    ids=["bill-update", "journal-entry-void", "vendor-credit-delete"],
)
def test_every_lost_answer_is_a_503_and_is_logged(
    monkeypatch, caplog, module, entity, path, method, body
):
    """#60: the bill update answered 200 "Updated". The other two logged nothing."""
    with caplog.at_level(logging.ERROR, logger=mod.__name__):
        res = _send(monkeypatch, module, path, _Client(entity), method, body)

    assert res.status_code == 503, res.text
    assert "unknown" in res.json()["detail"]
    assert "71903" in caplog.text and "outcome unknown" in caplog.text


@pytest.mark.parametrize(
    "answers,status,calls",
    [
        ({"read": ObjectNotFoundException("Object Not Found", 610, "")}, 404, ["read"]),
        ({"delete": QuickbooksException("Account Period Closed", 6200, "")}, 400, ["read", "delete"]),
        ({"delete": None}, 503, ["read", "delete"]),
    ],
    ids=["missing", "refused", "lost-answer"],
)
def test_a_journal_entry_void_answers_the_same_way(monkeypatch, answers, status, calls):
    """#86: its own handler answered a refusal and a missing entry with 500."""
    client = _Client("JournalEntry", **answers)

    res = _send(monkeypatch, journal_entries, "/journal-entries/71903/void", client, "POST")

    assert res.status_code == status, res.text
    assert client.calls == calls
