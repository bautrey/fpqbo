"""Tests for the new Bill and VendorCredit create service methods.

These tests stub out the QBO SDK's network-touching surface (the per-class
``.save`` method and the ``QBOService._get_company`` / ``_get_client`` helpers)
and verify that the constructed QBO domain object carries exactly the fields
we expect from the request payload.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from quickbooks.exceptions import ObjectNotFoundException

from app.services import qbo_service as qbo_service_module
from app.services.qbo_service import QBOService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(coro):
    return asyncio.run(coro)


def _make_service():
    """Build a QBOService whose company/client lookups are no-ops."""
    svc = QBOService.__new__(QBOService)
    svc.db = None
    svc._clients = {}
    return svc


class _Sentinel:
    """Captures the QBO domain object passed to ``.save()``."""

    def __init__(self):
        self.captured = None

    def __call__(self, obj):
        self.captured = obj
        # Mimic what python-quickbooks's save() returns (the saved object with
        # an Id assigned by QBO).
        obj.Id = "9999"
        return obj


# ---------------------------------------------------------------------------
# create_bill
# ---------------------------------------------------------------------------


def test_create_bill_builds_payload_with_all_fields(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()

    def _fake_save(self, qb=None):
        return sentinel(self)

    monkeypatch.setattr(qbo_service_module.Bill, "save", _fake_save, raising=True)

    payload = {
        "VendorRef": {"value": "123", "name": "Acme"},
        "TxnDate": "2026-04-30",
        "DueDate": "2026-05-30",
        "DocNumber": "INV-001-456-Doe",
        "PrivateNote": "Memo here",
        "APAccountRef": {"value": "81"},
        "Line": [
            {
                "Amount": 1000.00,
                "Description": "Consulting",
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "60"},
                    "ClassRef": {"value": "5000000000000123456"},
                    "CustomerRef": {"value": "42"},
                },
            },
            {
                "Amount": 250.50,
                "Description": "Reimbursable expenses",
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "61"},
                },
            },
        ],
    }

    result = _run(svc.create_bill(1, payload))

    bill = sentinel.captured
    assert bill is not None, "Bill.save() was never called"
    assert bill.TxnDate == "2026-04-30"
    assert bill.DueDate == "2026-05-30"
    assert bill.DocNumber == "INV-001-456-Doe"
    assert bill.PrivateNote == "Memo here"
    assert bill.VendorRef.value == "123"
    assert bill.VendorRef.name == "Acme"
    assert bill.APAccountRef.value == "81"

    assert len(bill.Line) == 2
    line0 = bill.Line[0]
    assert line0.Amount == 1000.00
    assert line0.Description == "Consulting"
    assert line0.DetailType == "AccountBasedExpenseLineDetail"
    detail0 = line0.AccountBasedExpenseLineDetail
    assert detail0.AccountRef.value == "60"
    assert detail0.ClassRef.value == "5000000000000123456"
    assert detail0.CustomerRef.value == "42"

    line1 = bill.Line[1]
    assert line1.Amount == 250.50
    assert line1.AccountBasedExpenseLineDetail.AccountRef.value == "61"
    # Optional refs not provided -> stay None
    assert line1.AccountBasedExpenseLineDetail.ClassRef is None
    assert line1.AccountBasedExpenseLineDetail.CustomerRef is None

    # The result is the dict form of the saved Bill (with Id set by save())
    assert result["Id"] == "9999"


def test_create_bill_minimal_payload(monkeypatch):
    """Only required fields — no APAccountRef, no Description on lines."""
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.Bill, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "123"},
        "TxnDate": "2026-04-30",
        "DueDate": "2026-05-30",
        "DocNumber": "DOC-1",
        "Line": [
            {
                "Amount": 500.00,
                "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "60"}},
            },
        ],
    }

    _run(svc.create_bill(1, payload))

    bill = sentinel.captured
    assert bill.VendorRef.value == "123"
    assert bill.APAccountRef is None
    assert len(bill.Line) == 1
    assert bill.Line[0].Description is None
    assert bill.Line[0].AccountBasedExpenseLineDetail.AccountRef.value == "60"


def test_create_bill_sends_global_tax_calculation(monkeypatch):
    """A CA bill with per-line TaxCodeRef needs TaxExcluded to reach QuickBooks.

    payouts' credit-and-regenerate sends it, and dropping it lands the bill with
    the company's default tax treatment instead. Asserted on the JSON the SDK
    sends, not only the attribute, so the field has to survive serialisation.
    """
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.Bill, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "123"},
        "GlobalTaxCalculation": "TaxExcluded",
        "Line": [
            {
                "Amount": 100.00,
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "60"},
                    "TaxCodeRef": {"value": "5"},
                },
            },
        ],
    }

    _run(svc.create_bill(1, payload))

    sent = json.loads(sentinel.captured.to_json())
    assert sent["GlobalTaxCalculation"] == "TaxExcluded"
    assert sent["Line"][0]["AccountBasedExpenseLineDetail"]["TaxCodeRef"]["value"] == "5"


def test_create_bill_omits_global_tax_calculation_when_absent(monkeypatch):
    """No field from the caller means QuickBooks applies the company default."""
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.Bill, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    _run(svc.create_bill(1, {
        "VendorRef": {"value": "123"},
        "Line": [{"Amount": 1.0, "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "60"}}}],
    }))

    assert "GlobalTaxCalculation" not in json.loads(sentinel.captured.to_json())


# ---------------------------------------------------------------------------
# create_vendor_credit
# ---------------------------------------------------------------------------


def test_create_vendor_credit_builds_payload_with_all_fields(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.VendorCredit, "save",
        lambda self, qb=None, request_id=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "123", "name": "Acme"},
        "TxnDate": "2026-04-30",
        "DocNumber": "VC-001",
        "PrivateNote": "Refund for overbilling",
        "TotalAmt": 250.00,
        "APAccountRef": {"value": "81"},
        "Line": [
            {
                "Amount": 250.00,
                "Description": "Credit memo",
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "60"},
                    "ClassRef": {"value": "5000000000000123456"},
                },
            },
        ],
    }

    result = _run(svc.create_vendor_credit(2, payload))

    vc = sentinel.captured
    assert vc is not None, "VendorCredit.save() was never called"
    assert vc.TxnDate == "2026-04-30"
    assert vc.DocNumber == "VC-001"
    assert vc.PrivateNote == "Refund for overbilling"
    assert vc.TotalAmt == 250.00
    assert vc.VendorRef.value == "123"
    assert vc.APAccountRef.value == "81"

    assert len(vc.Line) == 1
    line = vc.Line[0]
    assert line.Amount == 250.00
    assert line.Description == "Credit memo"
    assert line.DetailType == "AccountBasedExpenseLineDetail"
    detail = line.AccountBasedExpenseLineDetail
    assert detail.AccountRef.value == "60"
    assert detail.ClassRef.value == "5000000000000123456"
    assert detail.CustomerRef is None

    assert result["Id"] == "9999"


def test_create_vendor_credit_omits_optional_ap_account(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.VendorCredit, "save",
        lambda self, qb=None, request_id=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "123"},
        "TxnDate": "2026-04-30",
        "DocNumber": "VC-002",
        "TotalAmt": 100.00,
        "Line": [
            {
                "Amount": 100.00,
                "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "60"}},
            },
        ],
    }

    _run(svc.create_vendor_credit(2, payload))

    vc = sentinel.captured
    # APAccountRef isn't set in VendorCredit.__init__, so when omitted it
    # simply doesn't exist on the object (won't be serialized to QBO).
    assert not hasattr(vc, "APAccountRef")
    assert vc.PrivateNote == ""  # default from python-quickbooks model
    assert len(vc.Line) == 1


# ---------------------------------------------------------------------------
# Router wiring (smoke tests — confirm routes exist & require auth)
# ---------------------------------------------------------------------------


def test_create_bill_payment_handles_null_refs(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.BillPayment, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "1047"},
        "TxnDate": "2026-05-02",
        "PrivateNote": "Apply VC 91653 to Bill 90458",
        "TotalAmt": 0,
        "PayType": "Check",
        "CheckPayment": {"PrintStatus": "NotSet", "BankAccountRef": None},
        "APAccountRef": None,
        "DepartmentRef": None,
        "CurrencyRef": {"value": "USD"},
        "Line": [
            {"Amount": 95.76, "LinkedTxn": [{"TxnId": "90458", "TxnType": "Bill", "TxnLineId": 0}]},
            {"Amount": 95.76, "LinkedTxn": [{"TxnId": "91653", "TxnType": "VendorCredit", "TxnLineId": 0}]},
        ],
    }

    _run(svc.create_bill_payment(1, payload))

    bp = sentinel.captured
    assert bp is not None, "BillPayment.save() was never called"
    # VendorRef was provided -> populated
    assert bp.VendorRef is not None
    assert bp.VendorRef.value == "1047"
    # Null-valued refs are silently skipped, not crashed on
    assert bp.APAccountRef is None
    assert bp.DepartmentRef is None
    # CheckPayment object is built (PayType=Check + dict present), but its
    # BankAccountRef stays None because the payload sent null.
    assert bp.CheckPayment is not None
    assert bp.CheckPayment.BankAccountRef is None
    assert bp.CheckPayment.PrintStatus == "NotSet"
    assert len(bp.Line) == 2


def test_create_bill_payment_omits_check_payment_when_null(monkeypatch):
    """PayType=Check but the whole CheckPayment block is null -> skip it."""
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.BillPayment, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "1047"},
        "TotalAmt": 0,
        "PayType": "Check",
        "CheckPayment": None,
        "Line": [],
    }

    _run(svc.create_bill_payment(1, payload))

    bp = sentinel.captured
    assert bp.CheckPayment is None


def test_create_bill_payment_keeps_the_callers_txn_date(monkeypatch):
    """#50: a payment recorded after the fact keeps the date it was paid.

    payouts posted TxnDate 2026-09-11 and QuickBooks stored BillPayment 96471
    on 2026-09-23, the day it was created, because TxnDate never reached the
    request. Asserted on the serialized body, since that is what QBO receives.
    """
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.BillPayment, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "1047"},
        "TxnDate": "2026-09-11",
        "TotalAmt": 95.76,
        "PayType": "Check",
        "Line": [],
    }

    _run(svc.create_bill_payment(1, payload))

    sent = json.loads(sentinel.captured.to_json())
    assert sent.get("TxnDate") == "2026-09-11"


def test_bills_router_has_post_route():
    from app.routers import bills

    methods_paths = {
        (frozenset(r.methods), r.path)
        for r in bills.router.routes
        if hasattr(r, "methods")
    }
    assert (frozenset({"POST"}), "/bills/") in methods_paths


def test_vendor_credits_router_has_post_route():
    from app.routers import vendor_credits

    methods_paths = {
        (frozenset(r.methods), r.path)
        for r in vendor_credits.router.routes
        if hasattr(r, "methods")
    }
    assert (frozenset({"POST"}), "/vendor-credits/") in methods_paths


def test_bills_router_enforces_api_key_dependency():
    from app.dependencies import verify_api_key
    from app.routers import bills

    dep_callables = [d.dependency for d in bills.router.dependencies]
    assert verify_api_key in dep_callables


def test_vendor_credits_router_enforces_api_key_dependency():
    from app.dependencies import verify_api_key
    from app.routers import vendor_credits

    dep_callables = [d.dependency for d in vendor_credits.router.dependencies]
    assert verify_api_key in dep_callables


# ---------------------------------------------------------------------------
# Null-valued ref regression tests for the rest of the create_* family.
#
# Mirrors the test_create_bill_payment_handles_null_refs pattern: send a
# payload where one or more ref keys are present-but-null, and assert no
# TypeError ('NoneType' object is not subscriptable) bubbles up.
# ---------------------------------------------------------------------------


def test_create_customer_handles_null_refs(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.Customer, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "DisplayName": "Null Ref Co.",
        "SalesTermRef": None,
        "CurrencyRef": {"value": "USD"},
        "PaymentMethodRef": None,
        "ParentRef": None,
    }

    _run(svc.create_customer(1, payload))

    cust = sentinel.captured
    assert cust is not None, "Customer.save() was never called"
    assert cust.DisplayName == "Null Ref Co."
    # Provided ref -> populated
    assert cust.CurrencyRef is not None
    assert cust.CurrencyRef.value == "USD"
    # Null-valued refs -> silently skipped (stay at the model's default)
    assert cust.SalesTermRef is None
    assert cust.PaymentMethodRef is None
    assert cust.ParentRef is None


def test_create_vendor_handles_null_refs(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.Vendor, "save",
        lambda self, qb=None, request_id=None: sentinel(self),
        raising=True,
    )

    payload = {
        "DisplayName": "Null Ref Vendor",
        "TermRef": None,
        "CurrencyRef": None,
    }

    _run(svc.create_vendor(2, payload))

    vnd = sentinel.captured
    assert vnd is not None, "Vendor.save() was never called"
    assert vnd.DisplayName == "Null Ref Vendor"
    assert vnd.TermRef is None
    assert vnd.CurrencyRef is None


def test_create_bill_handles_null_refs(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.Bill, "save",
        lambda self, qb=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "123"},
        "TxnDate": "2026-04-30",
        "DueDate": "2026-05-30",
        "DocNumber": "BILL-NULL",
        # Both top-level refs and per-line detail refs sent as null
        "APAccountRef": None,
        "DepartmentRef": None,
        "CurrencyRef": None,
        "SalesTermRef": None,
        "Line": [
            {
                "Amount": 100.00,
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "60"},
                    "ClassRef": None,
                    "CustomerRef": None,
                    "TaxCodeRef": None,
                },
            },
        ],
    }

    _run(svc.create_bill(1, payload))

    bill = sentinel.captured
    assert bill is not None, "Bill.save() was never called"
    assert bill.VendorRef.value == "123"
    # Null top-level refs -> skipped
    assert bill.APAccountRef is None
    assert bill.DepartmentRef is None
    # CurrencyRef has a default empty Ref() in python-quickbooks, so
    # confirm the .value didn't get clobbered to a null subscript crash.
    assert bill.SalesTermRef is None

    # Null per-line refs -> skipped, but the populated AccountRef survives
    detail = bill.Line[0].AccountBasedExpenseLineDetail
    assert detail.AccountRef.value == "60"
    assert detail.ClassRef is None
    assert detail.CustomerRef is None
    assert detail.TaxCodeRef is None


def test_create_vendor_credit_handles_null_refs(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    sentinel = _Sentinel()
    monkeypatch.setattr(
        qbo_service_module.VendorCredit, "save",
        lambda self, qb=None, request_id=None: sentinel(self),
        raising=True,
    )

    payload = {
        "VendorRef": {"value": "123"},
        "TxnDate": "2026-04-30",
        "DocNumber": "VC-NULL",
        "TotalAmt": 100.00,
        "APAccountRef": None,
        "DepartmentRef": None,
        "CurrencyRef": None,
        "Line": [
            {
                "Amount": 100.00,
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "60"},
                    "ClassRef": None,
                    "CustomerRef": None,
                    "TaxCodeRef": None,
                },
            },
        ],
    }

    _run(svc.create_vendor_credit(2, payload))

    vc = sentinel.captured
    assert vc is not None, "VendorCredit.save() was never called"
    assert vc.VendorRef.value == "123"
    # Null top-level refs -> skipped. APAccountRef and DepartmentRef are not
    # part of the VendorCredit base model in python-quickbooks, so they simply
    # don't exist on the object when the inputs are null (no setattr happens).
    assert not hasattr(vc, "APAccountRef") or vc.APAccountRef is None
    assert not hasattr(vc, "DepartmentRef") or vc.DepartmentRef is None

    # Null per-line refs -> skipped, populated AccountRef survives
    detail = vc.Line[0].AccountBasedExpenseLineDetail
    assert detail.AccountRef.value == "60"
    assert detail.ClassRef is None
    assert detail.CustomerRef is None
    assert detail.TaxCodeRef is None


# ---------------------------------------------------------------------------
# delete_invoice
# ---------------------------------------------------------------------------


def test_delete_invoice_success(monkeypatch):
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())

    held = {}

    def _delete(qb=None):
        held.clear()
        return {"Invoice": {"status": "Deleted"}}

    held["91390"] = SimpleNamespace(delete=_delete)

    def _get(cls, entity_id, qb=None):
        if str(entity_id) not in held:
            raise ObjectNotFoundException("Object Not Found", 610, "")
        return held[str(entity_id)]

    monkeypatch.setattr(qbo_service_module.Invoice, "get", classmethod(_get), raising=True)

    result = _run(svc.delete_invoice(1, 91390))

    assert result == {"Id": "91390", "status": "Deleted"}


def test_delete_invoice_router_has_delete_route():
    from app.routers import invoices

    methods_paths = {
        (frozenset(r.methods), r.path)
        for r in invoices.router.routes
        if hasattr(r, "methods")
    }
    assert (frozenset({"DELETE"}), "/invoices/{invoice_id}") in methods_paths


def test_delete_invoice_router_enforces_api_key_dependency():
    from app.dependencies import verify_api_key
    from app.routers import invoices

    dep_callables = [d.dependency for d in invoices.router.dependencies]
    assert verify_api_key in dep_callables


# ---------------------------------------------------------------------------
# update_bill (sparse update)
# ---------------------------------------------------------------------------


def test_update_bill_success(monkeypatch):
    """Sparse update posts to /bill?operation=update with Id+sparse injected."""
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1", code="FOR-TEST"))

    captured = {}

    def _fake_post(url, data, params=None):
        captured["url"] = url
        captured["data"] = data
        captured["params"] = params
        return {
            "Bill": {
                "Id": "90458",
                "SyncToken": "2",
                "PrivateNote": "Updated memo",
            }
        }

    fake_client = SimpleNamespace(
        api_url="https://quickbooks.api.intuit.com/v3",
        company_id="9130000000000",
        post=_fake_post,
    )
    monkeypatch.setattr(svc, "_get_client", lambda _co: fake_client)

    sparse_payload = {
        "SyncToken": "1",
        "PrivateNote": "Updated memo",
    }
    result = _run(svc.update_bill(1, "90458", sparse_payload))

    # URL is /v3/company/{realm}/bill
    assert captured["url"] == "https://quickbooks.api.intuit.com/v3/company/9130000000000/bill"
    # Operation=update (minorversion is added by the SDK, not by us)
    assert captured["params"] == {"operation": "update"}

    # Body has Id and sparse:true injected, plus the client's fields
    import json
    body = json.loads(captured["data"])
    assert body["Id"] == "90458"
    assert body["sparse"] is True
    assert body["SyncToken"] == "1"
    assert body["PrivateNote"] == "Updated memo"

    # Result is the updated Bill (rebuilt by Bill.from_json, then to_dict)
    assert result["Id"] == "90458"


def test_update_bill_does_not_mutate_caller_payload(monkeypatch):
    """Ensure we don't add Id/sparse onto the caller's dict in place."""
    svc = _make_service()
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1", code="FOR-TEST"))

    fake_client = SimpleNamespace(
        api_url="https://quickbooks.api.intuit.com/v3",
        company_id="9130000000000",
        post=lambda url, data, params=None: {"Bill": {"Id": "90458"}},
    )
    monkeypatch.setattr(svc, "_get_client", lambda _co: fake_client)

    sparse_payload = {"SyncToken": "1", "PrivateNote": "x"}
    _run(svc.update_bill(1, "90458", sparse_payload))

    assert "Id" not in sparse_payload
    assert "sparse" not in sparse_payload


def test_update_bill_synctoken_mismatch_raises_409(monkeypatch):
    """QBO code 5310 -> router translates to HTTP 409."""
    from fastapi import HTTPException
    from quickbooks.exceptions import ValidationException

    from app.routers import bills as bills_router

    async def _fake_update(company_id, bill_id, sparse_payload):
        raise ValidationException(
            "Stale Object Error",
            error_code=5310,
            detail="Stale object detected. Object: Bill, Id=90458, supplied SyncToken=0",
        )

    fake_svc = SimpleNamespace(update_bill=_fake_update)

    with pytest.raises(HTTPException) as exc_info:
        _run(bills_router.update_bill(
            bill_id=90458,
            company_id=1,
            sparse_payload={"SyncToken": "0", "PrivateNote": "x"},
            qbo=fake_svc,
        ))

    assert exc_info.value.status_code == 409
    assert "SyncToken mismatch" in exc_info.value.detail
    assert "Stale Object Error" in exc_info.value.detail


def test_update_bill_synctoken_mismatch_as_the_sdk_raises_it_is_409(monkeypatch):
    """The SDK raises 5310 as the bare QuickbooksException (codes 5000-9999), not ValidationException."""
    from fastapi import HTTPException
    from quickbooks.exceptions import QuickbooksException

    from app.routers import bills as bills_router

    async def _fake_update(company_id, bill_id, sparse_payload):
        raise QuickbooksException(
            "Stale Object Error", error_code=5310,
            detail="Stale object detected. Object: Bill, Id=90458, supplied SyncToken=0",
        )

    with pytest.raises(HTTPException) as exc_info:
        _run(bills_router.update_bill(
            bill_id=90458, company_id=1,
            sparse_payload={"SyncToken": "0", "PrivateNote": "x"},
            qbo=SimpleNamespace(update_bill=_fake_update),
        ))
    assert exc_info.value.status_code == 409
    assert "SyncToken mismatch" in exc_info.value.detail


def test_update_bill_other_validation_error_raises_400(monkeypatch):
    """Non-5310 ValidationException -> 400, not 409."""
    from fastapi import HTTPException
    from quickbooks.exceptions import ValidationException

    from app.routers import bills as bills_router

    async def _fake_update(company_id, bill_id, sparse_payload):
        raise ValidationException(
            "Required field missing",
            error_code=2010,
            detail="Required param missing",
        )

    fake_svc = SimpleNamespace(update_bill=_fake_update)

    with pytest.raises(HTTPException) as exc_info:
        _run(bills_router.update_bill(
            bill_id=90458,
            company_id=1,
            sparse_payload={"SyncToken": "1"},
            qbo=fake_svc,
        ))

    assert exc_info.value.status_code == 400


def test_update_bill_throttle_is_503_like_every_other_write():
    """The SDK raises 3001 as a ValidationException, but it is a retry, not a bad request (#86)."""
    from fastapi import HTTPException
    from quickbooks.exceptions import ValidationException

    from app.routers import bills as bills_router

    async def _fake_update(company_id, bill_id, sparse_payload):
        raise ValidationException("ThrottleExceeded", error_code=3001, detail="")

    with pytest.raises(HTTPException) as exc_info:
        _run(bills_router.update_bill(
            bill_id=90458, company_id=1, sparse_payload={"SyncToken": "1"},
            qbo=SimpleNamespace(update_bill=_fake_update),
        ))

    assert exc_info.value.status_code == 503


def test_update_bill_refusal_is_logged_without_detail(monkeypatch, caplog):
    """A refused bill update leaves a WARNING with the code, not the detail (#108)."""
    import logging

    from fastapi import HTTPException
    from quickbooks.exceptions import ValidationException

    from app.routers import bills as bills_router

    async def _fake_update(company_id, bill_id, sparse_payload):
        raise ValidationException(
            "Required field missing", error_code=2010, detail="Vendor: Jane Doe"
        )

    with caplog.at_level(logging.WARNING, logger="app.routers.bills"):
        with pytest.raises(HTTPException):
            _run(bills_router.update_bill(
                bill_id=90458, company_id=1, sparse_payload={"SyncToken": "1"},
                qbo=SimpleNamespace(update_bill=_fake_update),
            ))
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("2010" in m for m in lines), lines
    assert not any("Jane Doe" in m for m in lines), lines


def test_update_bill_bare_sdk_refusal_is_400_and_logs_no_detail(monkeypatch, caplog):
    """Codes 5000-9999 arrive as the bare QuickbooksException.

    They answer 400 through qbo_refusal, not a 500, and no log line at any
    level carries the detail (which can echo submitted values).
    """
    import logging

    from fastapi import HTTPException
    from quickbooks.exceptions import QuickbooksException

    from app.routers import bills as bills_router

    async def _fake_update(company_id, bill_id, sparse_payload):
        raise QuickbooksException(
            "Duplicate Document Number Error", error_code=6140, detail="DocNumber INV-Jane Doe"
        )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as exc_info:
            _run(bills_router.update_bill(
                bill_id=90458, company_id=1, sparse_payload={"SyncToken": "1"},
                qbo=SimpleNamespace(update_bill=_fake_update),
            ))
    assert exc_info.value.status_code == 400
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("6140" in m for m in lines), lines
    assert not any("Jane Doe" in m for m in lines), lines


def test_update_bill_router_has_post_route():
    from app.routers import bills

    methods_paths = {
        (frozenset(r.methods), r.path)
        for r in bills.router.routes
        if hasattr(r, "methods")
    }
    assert (frozenset({"POST"}), "/bills/{bill_id}") in methods_paths


def test_update_bill_router_enforces_api_key_dependency():
    """The router-level dependency covers all bills routes including update."""
    from app.dependencies import verify_api_key
    from app.routers import bills

    dep_callables = [d.dependency for d in bills.router.dependencies]
    assert verify_api_key in dep_callables
