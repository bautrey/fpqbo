"""#89: a failure after QuickBooks accepted a create is ours, so it answers 500.

`run_qbo_write` maps KeyError/TypeError/ValueError to 400 because they mean a
malformed payload while the service builds the QBO object. They used to be
able to come from after the save too (converting QuickBooks' answer with
`to_dict()`), so a caller was told 400, "your request was wrong", for a record
that exists. payouts reads a 4xx as "nothing created".

Each case lets the build pass and the save return, then breaks the conversion.
`saved` proves the save ran, so a payload that fails to build cannot make the
test pass for the wrong reason.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers._qbo_write import run_qbo_write
from app.services import qbo_service as qbo_service_module
from app.services.qbo_service import QBOService

REF = {"value": "1", "name": "x"}

# (service method, SDK class whose save() runs, payload that builds cleanly)
CREATES = [
    ("create_customer", "Customer", {"DisplayName": "Acme"}),
    ("create_account", "Account", {"Name": "Cash", "AccountType": "Bank"}),
    ("create_item", "Item", {"Name": "Widget", "Type": "Service", "IncomeAccountRef": REF}),
    ("create_vendor", "Vendor", {"DisplayName": "Acme"}),
    ("create_bill", "Bill", {"VendorRef": REF, "Line": [{"Amount": 1}]}),
    (
        "create_payment",
        "Payment",
        {
            "CustomerRef": REF,
            "TotalAmt": 1,
            "DepositToAccountRef": REF,
            "Line": [{"Amount": 1, "LinkedTxn": [{"TxnId": "5", "TxnType": "Invoice"}]}],
        },
    ),
    (
        "create_bill_payment",
        "BillPayment",
        {
            "VendorRef": REF,
            "PayType": "Check",
            "TotalAmt": 1,
            "CheckPayment": {"BankAccountRef": REF},
            "Line": [{"Amount": 1, "LinkedTxn": [{"TxnId": "5", "TxnType": "Bill"}]}],
        },
    ),
    (
        "create_journal_entry",
        "JournalEntry",
        {
            "Line": [
                {"Amount": 1, "JournalEntryLineDetail": {"PostingType": "Debit", "AccountRef": REF}},
                {"Amount": 1, "JournalEntryLineDetail": {"PostingType": "Credit", "AccountRef": REF}},
            ]
        },
    ),
    ("create_vendor_credit", "VendorCredit", {"VendorRef": REF, "Line": [{"Amount": 1}]}),
    ("create_class", "TrackingClass", {"Name": "ZRG"}),
]


def _service(monkeypatch):
    svc = QBOService.__new__(QBOService)
    svc.db = None
    svc._clients = {}
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1", code="T-1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())
    return svc


class _Unconvertible:
    """What save() hands back when QuickBooks' answer is not what we expect."""

    Id = "9999"

    def __init__(self, exc):
        self._exc = exc

    def to_dict(self):
        raise self._exc


def _call(monkeypatch, method, cls_name, payload, save):
    svc = _service(monkeypatch)
    monkeypatch.setattr(getattr(qbo_service_module, cls_name), "save", save, raising=True)

    async def go():
        return await run_qbo_write(getattr(svc, method)(1, payload), entity="thing")

    with pytest.raises(HTTPException) as info:
        asyncio.run(go())
    return info.value


@pytest.mark.parametrize("method,cls_name,payload", CREATES, ids=[c[0] for c in CREATES])
@pytest.mark.parametrize("exc", [TypeError("bad"), KeyError("Id"), ValueError("bad")], ids=type)
def test_conversion_failure_after_save_is_a_500(monkeypatch, method, cls_name, payload, exc):
    saved = []

    def save(self, qb=None, request_id=None):
        saved.append(self)
        return _Unconvertible(exc)

    err = _call(monkeypatch, method, cls_name, payload, save)

    assert saved, f"{method}: the payload never reached save(), so this case proves nothing"
    assert err.status_code == 500, err.detail
    assert "may exist" in err.detail and "Re-read before retrying" in err.detail


@pytest.mark.parametrize("method,cls_name,payload", CREATES, ids=[c[0] for c in CREATES])
def test_failure_inside_save_after_the_request_is_a_500(monkeypatch, method, cls_name, payload):
    # The SDK's save() posts, then runs from_json on the answer. A KeyError
    # from that second half is just as much "the record may exist".
    def save(self, qb=None, request_id=None):
        raise KeyError(type(self).__name__)

    err = _call(monkeypatch, method, cls_name, payload, save)

    assert err.status_code == 500, err.detail


@pytest.mark.parametrize("code", [10000, 0])
def test_sdk_error_with_no_fault_read_is_unconfirmed(monkeypatch, code):
    # The SDK raises the bare class with 10000 for an HTTP error page or
    # unreadable JSON, and with 0 for its own local errors. No Fault was
    # read, so the create may have booked: the caller must re-read, not retry.
    from quickbooks.exceptions import QuickbooksException

    def save(self, qb=None, request_id=None):
        raise QuickbooksException("Error reading json response", code, "502")

    err = _call(monkeypatch, "create_bill", "Bill", {"VendorRef": REF, "Line": [{"Amount": 1}]}, save)

    assert err.status_code == 500
    assert "Re-read before retrying" in err.detail


def test_fault_that_is_not_a_refusal_keeps_its_500(monkeypatch):
    # A Fault QBO did return, outside the refusal range (here an auth fault),
    # means QBO answered and nothing booked. It keeps the plain 500.
    from quickbooks.exceptions import AuthorizationException

    def save(self, qb=None, request_id=None):
        raise AuthorizationException("AuthenticationFailed", 100, "token")

    err = _call(monkeypatch, "create_bill", "Bill", {"VendorRef": REF, "Line": [{"Amount": 1}]}, save)

    assert err.status_code == 500
    assert "Re-read" not in err.detail


def test_malformed_payload_before_save_is_still_a_400(monkeypatch):
    saved = []

    def save(self, qb=None, request_id=None):
        saved.append(self)
        return self

    # A Ref without its "value" key fails while the Bill is being built.
    err = _call(monkeypatch, "create_bill", "Bill", {"VendorRef": {"name": "x"}}, save)

    assert not saved
    assert err.status_code == 400
    assert "Invalid or missing field" in err.detail


def test_quickbooks_refusal_on_save_is_still_a_400(monkeypatch):
    from quickbooks.exceptions import QuickbooksException

    def save(self, qb=None, request_id=None):
        raise QuickbooksException("Duplicate Name Exists Error", 6240, "dup")

    err = _call(monkeypatch, "create_vendor", "Vendor", {"DisplayName": "Acme"}, save)

    assert err.status_code == 400
    assert err.detail.startswith("QBO refused:")
