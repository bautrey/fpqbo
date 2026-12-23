"""QuickBooks Online service using python-quickbooks SDK."""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Callable

import httpx
import requests.exceptions as requests_exceptions
from intuitlib.enums import Scopes
from quickbooks import QuickBooks
from quickbooks.exceptions import (
    GeneralException,
    ObjectNotFoundException,
    QuickbooksException,
    SevereException,
    UnsupportedException,
    ValidationException,
)
from quickbooks.objects.account import Account
from quickbooks.objects.attachable import Attachable
from quickbooks.objects.bill import Bill
from quickbooks.objects.billpayment import BillPayment, BillPaymentLine, CheckPayment
from quickbooks.objects.base import Address, EmailAddress, LinkedTxn, PhoneNumber, Ref
from quickbooks.objects.company_info import CompanyInfo
from quickbooks.objects.companycurrency import CompanyCurrency
from quickbooks.objects.creditmemo import CreditMemo
from quickbooks.objects.detailline import (
    AccountBasedExpenseLine,
    AccountBasedExpenseLineDetail,
)
from quickbooks.objects.customer import Customer
from quickbooks.objects.customertype import CustomerType
from quickbooks.objects.department import Department
from quickbooks.objects.deposit import Deposit
from quickbooks.objects.employee import Employee
from quickbooks.objects.estimate import Estimate
from quickbooks.objects.exchangerate import ExchangeRate
from quickbooks.objects.invoice import Invoice
from quickbooks.objects.item import Item
from quickbooks.objects.journalentry import (
    Entity as JournalEntryEntity,
    JournalEntry,
    JournalEntryLine,
    JournalEntryLineDetail,
)
from quickbooks.objects.payment import Payment, PaymentLine
from quickbooks.objects.paymentmethod import PaymentMethod
from quickbooks.objects.preferences import Preferences
from quickbooks.objects.purchase import Purchase
from quickbooks.objects.purchaseorder import PurchaseOrder
from quickbooks.objects.recurringtransaction import RecurringTransaction
from quickbooks.objects.refundreceipt import RefundReceipt
from quickbooks.objects.salesreceipt import SalesReceipt
from quickbooks.objects.taxagency import TaxAgency
from quickbooks.objects.taxcode import TaxCode
from quickbooks.objects.taxrate import TaxRate
from quickbooks.objects.term import Term
from quickbooks.objects.timeactivity import TimeActivity
from quickbooks.objects.trackingclass import Class as TrackingClass
from quickbooks.objects.transfer import Transfer
from quickbooks.objects.vendor import Vendor
from quickbooks.objects.vendorcredit import VendorCredit
from sqlalchemy.orm import Session

from app.config import settings
from app.models.qbo_company import QboCompany
from fastapi import HTTPException

from app.exceptions import QboBadPayload, QboCompanyDisconnected, QboNotFound, QboUnavailable
from app.services.intuit_auth import AuthClient, refresh_lock
from app.utils.paging import QBO_MAX_PAGE_SIZE, PagedResult
from app.utils.qbo_query import (
    all_of,
    boolean_equals,
    date_bound,
    id_in,
    string_equals,
    timestamp_bound,
    timestamp_literal,
)
from app.utils.token_status import apply_token_expiries
from app.utils.clock import as_utc, utcnow

logger = logging.getLogger(__name__)

# QBO API minor version (69 is latest stable as of 2025)
QBO_MINOR_VERSION = 69

# Token refresh buffer - refresh if expiring within this time
TOKEN_REFRESH_BUFFER = timedelta(minutes=5)

# How long to wait for another refresh of the same company. Waiters hold a pool
# connection and a worker thread, so a hung Intuit must not keep them for long.
REFRESH_WAIT_SECONDS = 10

# Bounded retry for transient QBO faults (e.g. the intermittent
# "QB Severe Exception 10000" 500s QBO returns on entity reads).
# 1 initial attempt + 2 retries, backing off 1s then 2s.
QBO_RETRY_ATTEMPTS = 3
QBO_RETRY_BACKOFF_SECONDS = (1, 2)

# Page budget for the endpoints that aggregate server-side and therefore have
# to read the whole result set. 20 pages is 20,000 rows — comfortably past the
# ~27,000-row bill ledger's largest realistic window and small enough that a
# runaway query cannot sit on a QBO connection indefinitely.
QBO_MAX_PAGES_PER_WALK = 20

# Rate limiting. QuickBooks answers a throttled request with HTTP 429 and
# `code=3001, message=ThrottleExceeded`, and 3001 lands inside the SDK's
# 2000-4999 band, so `handle_exceptions` renders it as a ValidationException
# alongside the genuine "this id is wrong" faults. It is the one member of that
# band on a by-id read that says nothing about the request's contents, so it is
# named here rather than left to be caught by shape.
#
# Documented, not measured: reproducing it means deliberately exceeding Intuit's
# rate limit against live books, which is not a read this repository will make.
QBO_THROTTLE_EXCEEDED = 3001

# Sort key every paged query is ordered by. STARTPOSITION indexes into an
# ordering, so the ordering has to be one where a row written during a walk
# cannot land in front of the cursor. Id is ascending and assigned at creation;
# QBO's default order is neither Id nor TxnDate and is not documented at all.
QBO_PAGE_ORDER_BY = "Id"

# QBO writes the payment side of a bill/payment link onto the bill as a
# LinkedTxn whose TxnType is BillPaymentCheck or BillPaymentCreditCard. A bill
# also links to PurchaseOrders, VendorCredits and ReimburseCharges, which are
# not payments, so the type is matched rather than assumed.
BILL_PAYMENT_LINK_PREFIX = "BillPayment"

# Change data capture (#33). The entity names QuickBooks' CDC endpoint
# accepts. Intuit's CDC guide (developer.intuit.com, "Change data capture
# operation", read 2026-12-08) excludes JournalCode, TaxAgency,
# TimeActivity, TaxCode and TaxRate; TRD-008 measures the rest on sandbox.
CDC_SUPPORTED_ENTITIES = frozenset({
    "Account", "Bill", "BillPayment", "Budget", "Class", "CreditMemo",
    "Customer", "Department", "Deposit", "Employee", "Estimate", "Invoice",
    "Item", "JournalEntry", "Payment", "PaymentMethod", "Purchase",
    "PurchaseOrder", "RefundReceipt", "SalesReceipt", "Term", "Transfer",
    "Vendor", "VendorCredit",
})

# What `/api/changes` asks for when the caller names nothing: the supported
# types that also have a list endpoint here, so every row can be re-read
# through this API (PRD REQ-002). Budget has none.
CDC_DEFAULT_ENTITIES = (
    "Account", "Bill", "BillPayment", "Class", "CreditMemo", "Customer",
    "Department", "Deposit", "Employee", "Estimate", "Invoice", "Item",
    "JournalEntry", "Payment", "PaymentMethod", "Purchase", "PurchaseOrder",
    "RefundReceipt", "SalesReceipt", "Term", "Transfer", "Vendor",
    "VendorCredit",
)

# Intuit caps one CDC response at 1,000 objects in total, across every
# entity asked for, and says so nowhere in the response. An answer of that
# size may be cut short, so it is refused rather than returned as if it were
# whole (Article II).
CDC_RESPONSE_CAP = 1000

# Raw transport-level errors that indicate a transient network blip rather
# than a deterministic client error. The SDK transports over `requests`
# (OAuth2Session), so requests errors surface unwrapped; the httpx errors
# cover the direct-API report path (_fetch_report), which is retried via
# _with_retry. Report HTTP 5xx surfaces as httpx.HTTPStatusError and is
# classified transient in _is_transient_qbo_error below.
_TRANSIENT_NETWORK_ERRORS = (
    requests_exceptions.ConnectionError,
    requests_exceptions.Timeout,
    httpx.ConnectError,
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
)


def _txn_date_clause(
    start_date: datetime | None, end_date: datetime | None
) -> str | None:
    """Build the TxnDate portion of a QBO query, or None when unbounded.

    Either bound on its own produces a one-sided filter. Requiring both would
    mean a caller who sends only `start_date` gets every row back with a 200
    and no indication the bound was dropped.

    The bounds are `datetime` objects rather than strings, and `date_bound`
    refuses anything that is not one, so the only text that reaches the query
    is a serialised date.
    """
    clauses = []
    if start_date:
        clauses.append(date_bound("TxnDate", ">=", start_date))
    if end_date:
        clauses.append(date_bound("TxnDate", "<=", end_date))
    return " AND ".join(clauses) if clauses else None


def _changed_since_clause(changed_since: datetime | None) -> str | None:
    """Build the `changed_since` bound on MetaData.LastUpdatedTime (#33).

    Separate from `_txn_date_clause`: TxnDate is the date a transaction is
    dated, LastUpdatedTime the instant it was last edited, and an invoice
    dated 2014 and corrected yesterday is in one window and not the other.
    """
    if changed_since is None:
        return None
    return timestamp_bound("MetaData.LastUpdatedTime", ">=", changed_since)


def _require_void_ack(ack: Any, label: str, entity_id: Any) -> None:
    """Refuse a void whose answer the SDK lost.

    python-quickbooks 0.9.12's void() returns whatever make_request returns,
    and make_request returns None when QuickBooks sent a Fault with an empty
    Error list: nothing raised, and whether the void applied is unknown. The
    re-read after it can show the still-live record, which would be reported
    as a fresh void. Never retried: a void is not idempotent.
    """
    if not ack:
        raise QboUnavailable(
            f"QuickBooks answered the {label} {entity_id} void with a fault it "
            "did not describe, so whether it is voided is unknown. Re-read it "
            "before retrying."
        )


def _flatten_cdc(result: Any) -> list[dict[str, Any]]:
    """Turn QuickBooks' CDC answer into `{entity, id, deleted, record}` rows.

    The answer nests groups as `CDCResponse[*].QueryResponse[*].<Entity>`,
    each group a list beside scalar keys (`startPosition`, `maxResults`).
    A deletion arrives as a stub carrying `status: "Deleted"`; `record` keeps
    whatever QuickBooks sent, stub or entity.

    Raises:
        QboUnavailable: the answer has no `CDCResponse`, or it holds
            `CDC_RESPONSE_CAP` objects in total and may be cut short. No rows
            are returned.
    """
    if not isinstance(result, dict) or not isinstance(result.get("CDCResponse"), list):
        raise QboUnavailable(
            "QuickBooks answered the change query without a CDCResponse list, "
            "so what changed is unknown; retry."
        )
    groups: list[tuple[str, list]] = []
    for response in result["CDCResponse"]:
        # An element holding a Fault, or nothing, describes no changes; an
        # empty list from it would be read as "nothing changed". A Fault
        # beside a QueryResponse fails the element too.
        if (
            not isinstance(response, dict)
            or not isinstance(response.get("QueryResponse"), list)
            or "Fault" in response
        ):
            shape = ", ".join(response) if isinstance(response, dict) else repr(response)
            raise QboUnavailable(
                "QuickBooks answered part of the change query without results "
                f"({shape or 'empty'}), so what changed is unknown; retry."
            )
        for group in response["QueryResponse"]:
            # A group can carry its own Fault for one entity while the others
            # answer; skipping it would read that entity as unchanged.
            if not isinstance(group, dict) or "Fault" in group:
                raise QboUnavailable(
                    "QuickBooks failed part of the change query "
                    f"({group.get('Fault') if isinstance(group, dict) else group!r}), "
                    "so what changed is unknown; retry."
                )
            for entity, objects in group.items():
                if isinstance(objects, list):
                    groups.append((entity, objects))
                elif entity in CDC_SUPPORTED_ENTITIES:
                    # An entity whose payload is not a list would be read as
                    # unchanged while the rest return with a watermark. Other
                    # scalars (startPosition, maxResults, anything added
                    # later) describe the page and are ignored.
                    raise QboUnavailable(
                        f"QuickBooks answered {entity} in the change query "
                        f"with {type(objects).__name__}, not a list, so what "
                        "changed is unknown; retry."
                    )
    total = sum(len(objects) for _, objects in groups)
    if total >= CDC_RESPONSE_CAP:
        counts = ", ".join(f"{entity} {len(objects)}" for entity, objects in groups)
        raise QboUnavailable(
            f"QuickBooks returned {total} changed records ({counts}), its "
            f"limit for one answer, so the answer may be cut short and nothing "
            f"was returned. Ask again with `entities` split across several "
            f"calls. A type that reaches the limit on its own can be paged "
            f"with `changed_since` on its list endpoint where one exists; "
            f"deletions do not appear there."
        )
    return [
        {
            "entity": entity,
            "id": obj.get("Id"),
            "deleted": obj.get("status") == "Deleted",
            "record": obj,
        }
        for entity, objects in groups
        for obj in objects
    ]


# token_status values meaning "do not even try this company" — a human has
# deliberately taken it out of service. Only `disconnected`, which the admin
# Disconnect button writes.
#
# `expired` and `refresh_failed` are deliberately NOT here, and the reason is
# worth keeping because the obvious change is wrong. Both are written by a bare
# `except Exception` around a refresh — qbo_oauth.py's manual-refresh handler
# and _refresh_token respectively — so a single transient Intuit blip sets
# them. Nothing automatic clears either one: the scheduler only refreshes
# `active`, and refresh_all_now only `active` and `refresh_failed`. Gating here
# on `expired` therefore converts one bad network moment into a permanent 409
# for that company, destroying the self-heal it used to have — a request would
# reach _get_client, find the token stale, refresh it, and set `active` again.
#
# Leaving them out costs nothing in signal. A company whose token really is
# dead still attempts the refresh, that refresh still fails, and the raise site
# answers QboCompanyDisconnected (409) with the reason. The status arrives from
# where the evidence is, rather than from a flag that may be stale.
RECONNECT_REQUIRED_STATUSES = frozenset({"disconnected"})


ACTIVE_ANY_CLAUSE = "Active IN (true, false)"


# GeneralException codes that QuickBooks has used to refuse a request body.
# 700 "Parent Reference Invalid ... Select a category." (sandbox 5, 2026-12-13,
# a sub-item under a Service item). Add a code here only with such evidence.
GENERAL_REFUSAL_CODES = frozenset({700})


def qbo_refusal(e: QuickbooksException) -> HTTPException | None:
    """`_map_refusal`, logging each refusal at WARNING.

    Every site that answers a refusal calls this, so the log line lives here:
    Talent's first account create got a 400 whose QuickBooks text neither
    side kept. Code and message only, never the payload.
    """
    refusal = _map_refusal(e)
    if refusal is not None:
        # Code and message only: e.detail can echo submitted values (a
        # duplicate name, an account title carrying a person's name).
        logger.warning(
            "QBO refused (%d): code %s: %s",
            refusal.status_code, e.error_code, e.message,
        )
    return refusal


def _map_refusal(e: QuickbooksException) -> HTTPException | None:
    """Map a QBO business-rule refusal to the caller's HTTP error, else None.

    The SDK raises the bare QuickbooksException for codes 5000-9999 and
    ValidationException for 2000-4999. Both are the caller's request being
    refused, so they are 4xx: 5010 (stale SyncToken) is 409, 3001 (throttle) is
    503, anything else is 400. GeneralException (600-1999 other than 610) is
    400 only for the codes in GENERAL_REFUSAL_CODES, each seen refusing a
    request body; the rest of that range is not known to be the caller's fault
    and keeps its 500 (#120). The SDK's other subclasses (auth, severe,
    unsupported, not found) are not the caller's fault: None, so the caller
    keeps its own handling. Exact types, not isinstance, so those subclasses
    are never swept in.
    """
    if type(e) is GeneralException:
        if e.error_code in GENERAL_REFUSAL_CODES:
            return HTTPException(status_code=400, detail=f"QBO refused: {e}")
        return None
    if type(e) not in (QuickbooksException, ValidationException):
        return None
    # Only a Fault QBO actually returned (handle_exceptions, codes 2000-9999)
    # is a refusal. The SDK also raises the bare class with 10000 for an HTTP
    # error or unreadable JSON, and with 0 for its own local errors: no Fault
    # was read, so the write may have booked, and that stays a 500.
    if not 2000 <= e.error_code <= 9999:
        return None
    if e.error_code == QBO_THROTTLE_EXCEEDED:
        # 3001 arrives as a ValidationException but is transient.
        return QboUnavailable(f"QBO throttled the request; retry: {e}")
    status = 409 if e.error_code == 5010 else 400
    return HTTPException(status_code=status, detail=f"QBO refused: {e}")


class QboWriteUnconfirmed(Exception):
    """A create reached save() and then failed on our side, so it may exist (#89).

    Deliberately not a KeyError, TypeError or ValueError: run_qbo_write answers
    those 400 as a malformed payload, which tells the caller nothing was
    created. This one falls through to its logged 500.
    """


async def _save_new(save: Callable[[], Any], label: str) -> dict[str, Any]:
    """Run a create's save() and convert QuickBooks' answer, in one thread hop.

    Callers build the QBO object first, outside this, so a bad payload still
    surfaces as KeyError/TypeError and answers 400. From save() on, the
    request may have reached QuickBooks. A Fault QBO returned (any SDK
    subclass, or the bare class with a code qbo_refusal maps) is QBO's own
    answer and passes through. The bare class with any other code (10000 for
    an HTTP error or unreadable JSON, 0 for a local error) carries no Fault,
    so it is unconfirmed like everything else.

    asyncio.to_thread, not _to_thread_with_retry: a create is not idempotent.
    """
    def _save_and_convert() -> dict[str, Any]:
        return save().to_dict()

    try:
        return await asyncio.to_thread(_save_and_convert)
    except QuickbooksException as e:
        # _map_refusal, not qbo_refusal: this only decides whether to pass the
        # fault on; run_qbo_write answers it and logs it once.
        if type(e) is not QuickbooksException or _map_refusal(e) is not None:
            raise
        cause = e
    except Exception as e:
        cause = e
    raise QboWriteUnconfirmed(
        f"The {label} create may have reached QuickBooks, so the {label} may "
        f"exist, but the call failed ({type(cause).__name__}: {cause}). "
        "Re-read before retrying."
    ) from cause


INVOICE_EMAIL_STATUSES = ("NotSet", "NeedToSend", "EmailSent")

_INVOICE_SCALARS = {
    "TxnDate": str, "DueDate": str, "DocNumber": str, "PrivateNote": str,
    "GlobalTaxCalculation": str, "EmailStatus": str,
    "ExchangeRate": (int, float),
    "AllowOnlineACHPayment": bool, "AllowOnlineCreditCardPayment": bool,
}
_INVOICE_REFS = ("CustomerRef", "SalesTermRef", "ClassRef", "DepartmentRef", "CurrencyRef")
_SALES_LINE_DETAIL = {
    "ItemRef": "ref", "ClassRef": "ref", "TaxCodeRef": "ref",
    "Qty": (int, float), "UnitPrice": (int, float), "ServiceDate": str,
}


def _invoice_ref(value: Any, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or value.get("value") in (None, ""):
        raise QboBadPayload(f'{where} must be {{"value": "<id>"}}')
    unknown = sorted(set(value) - {"value", "name"})
    if unknown:
        raise QboBadPayload(f"{where} fields not accepted: {', '.join(unknown)}")
    ref = {"value": str(value["value"])}
    if value.get("name") is not None:
        ref["name"] = str(value["name"])
    return ref


def _invoice_line(line: Any, n: int) -> dict[str, Any]:
    where = f"Line[{n}]"
    if not isinstance(line, dict):
        raise QboBadPayload(f"{where} must be an object")
    kind = line.get("DetailType")
    detail_key = {
        "SalesItemLineDetail": "SalesItemLineDetail",
        "DescriptionOnly": "DescriptionLineDetail",
    }.get(kind)
    if detail_key is None:
        raise QboBadPayload(f"{where}.DetailType must be SalesItemLineDetail or DescriptionOnly")
    unknown = sorted(set(line) - {"DetailType", "Amount", "Description", detail_key})
    if unknown:
        raise QboBadPayload(f"{where} fields not accepted: {', '.join(unknown)}")
    out: dict[str, Any] = {"DetailType": kind}
    if "Description" in line:
        if not isinstance(line["Description"], str):
            raise QboBadPayload(f"{where}.Description must be a string")
        out["Description"] = line["Description"]
    if kind == "DescriptionOnly":
        if "Amount" in line or line.get(detail_key):
            raise QboBadPayload(f"{where}: a DescriptionOnly line carries only Description")
        out[detail_key] = {}
        return out
    amount = line.get("Amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        raise QboBadPayload(f"{where}.Amount must be a number")
    out["Amount"] = amount
    detail = line.get(detail_key)
    if not isinstance(detail, dict) or not detail.get("ItemRef"):
        raise QboBadPayload(f"{where}.SalesItemLineDetail.ItemRef is required")
    unknown = sorted(set(detail) - set(_SALES_LINE_DETAIL))
    if unknown:
        raise QboBadPayload(f"{where}.SalesItemLineDetail fields not accepted: {', '.join(unknown)}")
    built: dict[str, Any] = {}
    for key, kind_of in _SALES_LINE_DETAIL.items():
        if key not in detail:
            continue
        value = detail[key]
        if kind_of == "ref":
            built[key] = _invoice_ref(value, f"{where}.SalesItemLineDetail.{key}")
        elif isinstance(value, bool) or not isinstance(value, kind_of):
            raise QboBadPayload(f"{where}.SalesItemLineDetail.{key} has the wrong type")
        else:
            built[key] = value
    out[detail_key] = built
    return out


def build_invoice_payload(data: Any) -> dict[str, Any]:
    """The JSON QuickBooks receives for an invoice create, or QboBadPayload.

    Closed field list, checked before anything is sent: an unknown key is
    refused rather than dropped, so a misspelling never becomes a 201 on an
    invoice missing what the caller meant to set. `Id` and `SyncToken` are
    refused because they would make a create into an update. Covers every
    field Make 564801 sets (modules 37 and 80) plus DocNumber, PrivateNote,
    ClassRef, DepartmentRef, CurrencyRef, ExchangeRate, GlobalTaxCalculation
    and EmailStatus. Only what the caller gave is sent.
    """
    if not isinstance(data, dict):
        raise QboBadPayload("Invoice body must be an object")
    accepted = set(_INVOICE_SCALARS) | set(_INVOICE_REFS) | {
        "BillEmail", "CustomerMemo", "CustomField", "Line",
    }
    unknown = sorted(set(data) - accepted)
    if unknown:
        raise QboBadPayload(f"Invoice fields not accepted: {', '.join(unknown)}")
    missing = [f for f in ("CustomerRef", "Line") if not data.get(f)]
    if missing:
        raise QboBadPayload(f"Invoice requires: {', '.join(missing)}")
    if not isinstance(data["Line"], list):
        raise QboBadPayload("Line must be a list")

    payload: dict[str, Any] = {}
    for key, kind_of in _INVOICE_SCALARS.items():
        if key not in data:
            continue
        value = data[key]
        if (kind_of is not bool and isinstance(value, bool)) or not isinstance(value, kind_of):
            raise QboBadPayload(f"{key} has the wrong type")
        payload[key] = value
    if "EmailStatus" in payload and payload["EmailStatus"] not in INVOICE_EMAIL_STATUSES:
        raise QboBadPayload(f"EmailStatus must be one of {', '.join(INVOICE_EMAIL_STATUSES)}")
    for key in _INVOICE_REFS:
        if key in data:
            payload[key] = _invoice_ref(data[key], key)

    if "BillEmail" in data:
        email = data["BillEmail"]
        if not isinstance(email, dict) or set(email) != {"Address"} or not isinstance(email["Address"], str):
            raise QboBadPayload('BillEmail must be {"Address": "<email>"}')
        payload["BillEmail"] = {"Address": email["Address"]}
    if "CustomerMemo" in data:
        memo = data["CustomerMemo"]
        if not isinstance(memo, dict) or set(memo) != {"value"} or not isinstance(memo["value"], str):
            raise QboBadPayload('CustomerMemo must be {"value": "<text>"}')
        payload["CustomerMemo"] = {"value": memo["value"]}
    if "CustomField" in data:
        fields = data["CustomField"]
        if not isinstance(fields, list):
            raise QboBadPayload("CustomField must be a list")
        built = []
        for n, field in enumerate(fields):
            if (
                not isinstance(field, dict)
                or not field.get("DefinitionId")
                or not set(field) <= {"DefinitionId", "Name", "Type", "StringValue"}
                or not isinstance(field.get("StringValue"), str)
            ):
                raise QboBadPayload(
                    f"CustomField[{n}] must be {{DefinitionId, StringValue[, Name, Type]}}"
                )
            built.append({"Type": "StringType", **{k: str(v) for k, v in field.items()}})
        payload["CustomField"] = built

    payload["Line"] = [_invoice_line(line, n) for n, line in enumerate(data["Line"])]
    return payload


# Customer fields a caller may change (PartnerConnect #906). Strings are sent
# as given; nested objects replace QuickBooks' copy whole, as a sparse update
# does. CurrencyRef is left out on purpose: QuickBooks refuses a currency change
# once the customer has transactions. ParentRef and Job are left out because a
# change of hierarchy is not a field edit.
_CUSTOMER_PATCH_STRINGS = (
    "DisplayName", "CompanyName", "GivenName", "MiddleName", "FamilyName",
    "Title", "Suffix", "Notes", "PrintOnCheckName",
)
_CUSTOMER_PATCH_OBJECTS = {
    "PrimaryEmailAddr": ("Address",),
    "PrimaryPhone": ("FreeFormNumber",),
    "Mobile": ("FreeFormNumber",),
    "BillAddr": ("Line1", "Line2", "Line3", "Line4", "Line5", "City",
                 "CountrySubDivisionCode", "PostalCode", "Country"),
    "ShipAddr": ("Line1", "Line2", "Line3", "Line4", "Line5", "City",
                 "CountrySubDivisionCode", "PostalCode", "Country"),
    "SalesTermRef": ("value",),
}


def build_customer_patch(changes: Any) -> dict[str, Any]:
    """Check a customer PATCH body against the closed field list.

    Raises QboBadPayload (400) for an empty body, an unknown key, a wrong type,
    or an unknown key inside a nested object, so nothing reaches QuickBooks
    that the caller did not mean and QuickBooks would not take.
    """
    if not isinstance(changes, dict) or not changes:
        raise QboBadPayload("Customer update needs at least one field.")
    allowed = set(_CUSTOMER_PATCH_STRINGS) | set(_CUSTOMER_PATCH_OBJECTS) | {"Active"}
    unknown = sorted(set(changes) - allowed)
    if unknown:
        raise QboBadPayload(
            f"Customer fields not accepted: {', '.join(unknown)}. "
            f"Accepted: {', '.join(sorted(allowed))}."
        )
    patch: dict[str, Any] = {}
    for key, value in changes.items():
        if key == "Active":
            if not isinstance(value, bool):
                raise QboBadPayload("Active must be true or false.")
            patch[key] = value
        elif key in _CUSTOMER_PATCH_STRINGS:
            if not isinstance(value, str):
                raise QboBadPayload(f"{key} must be a string.")
            patch[key] = value
        else:
            keys = _CUSTOMER_PATCH_OBJECTS[key]
            if not isinstance(value, dict) or not value:
                raise QboBadPayload(f"{key} must be an object with {', '.join(keys)}.")
            bad = sorted(set(value) - set(keys))
            if bad:
                raise QboBadPayload(f"{key} fields not accepted: {', '.join(bad)}.")
            if any(not isinstance(v, str) for v in value.values()):
                raise QboBadPayload(f"{key} values must be strings.")
            patch[key] = dict(value)
    return patch


def _active_clause(active_only: bool) -> str:
    """Build the Active portion of a QBO query.

    `boolean_equals` is called before the branch rather than inside it. Testing
    `if active_only` first would hand the gate a literal `True` and let the
    caller's own value through unexamined: `_active_clause("false")` built
    `Active = true`, and `_active_clause(0)` dropped the filter and returned
    every inactive row. Unreachable over HTTP, where FastAPI coerces the query
    param to `bool` before it arrives — but a type gate its only call site
    steps around is not a gate.

    These endpoints used to reach QuickBooks through `Entity.filter(...)`,
    which does go through `where()` but builds its clause with the SDK's
    `build_where_clause` — the helper `qbo_query` exists to replace, since it
    escapes a quote and leaves a backslash alone. The unfiltered branch used
    `all()`, whose ORDERBY spelling differs from `where()`'s. One clause
    builder and one dialect now.
    """
    clause = boolean_equals("Active", active_only)
    # QBO returns only active name-list rows unless the WHERE names `Active`,
    # so "everything" has to say so. A bare None left inactive rows hidden
    # (measured on FOR-138, 2026-11-24: 0 inactive across 2,292 rows).
    return clause if active_only else ACTIVE_ANY_CLAUSE


def _is_transient_qbo_error(exc: Exception) -> bool:
    """Return True if `exc` is a transient QBO/network fault worth retrying.

    Transient (retry):
      - SevereException (QBO error_code >= 10000 — the "Severe Exception 10000")
      - UnsupportedException (QBO error_code 500-599)
      - Any QuickbooksException whose error_code is a 5xx HTTP status or
        >= 10000 (covers the SDK's bare `QuickbooksException(..., 10000)` raised
        on unparseable / non-OK responses in client.make_request)
      - Raw network connect/read timeouts
      - Direct-API report 5xx (httpx.HTTPStatusError with a 500-599 status,
        raised by response.raise_for_status() in _fetch_report)

    Deterministic (do NOT retry — must surface immediately):
      - AuthorizationException (1-499, incl. HTTP 401), ValidationException
        (2000-4999), ObjectNotFoundException (610), other GeneralException,
        ValueError, and report 4xx (httpx.HTTPStatusError < 500). None of
        these match the checks below.
    """
    if isinstance(exc, _TRANSIENT_NETWORK_ERRORS):
        return True
    # Direct-API report path: a 5xx surfaces as httpx.HTTPStatusError via
    # response.raise_for_status(); retry 5xx, but not deterministic 4xx.
    if isinstance(exc, httpx.HTTPStatusError):
        return 500 <= exc.response.status_code <= 599
    if isinstance(exc, (SevereException, UnsupportedException)):
        return True
    if isinstance(exc, QuickbooksException):
        code = exc.error_code
        if isinstance(code, int) and (code >= 10000 or 500 <= code <= 599):
            return True
    return False


class QBOService:
    """
    QuickBooks Online service providing SDK-based entity access.

    Handles:
    - Token management with auto-refresh
    - Entity queries (Invoice, Customer, Vendor, Account, Bill, Payment)
    - Report fetching (Trial Balance, Balance Sheet, P&L) via direct API
    """

    def __init__(self, db: Session):
        self.db = db
        self._clients: dict[str, QuickBooks] = {}

    def _get_company(self, company_id: int) -> QboCompany:
        """Get QBO company by ID, refusing one whose authorization is gone.

        The disconnected check lives here as well as in `get_company_by_code`
        because this is the path the API actually takes: every `/api/*` route
        takes `company_id: int` and arrives here, while `get_company_by_code`
        has no callers outside tests. Without it, `QboCompanyDisconnected` is
        a status nothing can produce — a disconnected company would instead
        fall through to `_refresh_token`, fail there, and come back as a 503
        that reads identically to "credentials not configured".

        Those are different problems. 503 says this service is misconfigured;
        409 says one company needs reconnecting at /admin/companies and the
        other three are fine.
        """
        # `get`, not a query: once the request has loaded the row it comes from
        # the session with no SQL. Many methods reach here again after
        # `_get_client`, and an in-request token refresh commits, handing the
        # connection back; a query then would check one out on the event loop
        # and, under pool contention, freeze it (2026-12-10 outage).
        company = self.db.get(QboCompany, company_id)
        if not company:
            raise QboNotFound(f"QBO company not found: {company_id}")
        if company.token_status in RECONNECT_REQUIRED_STATUSES:
            # Logged for the same reason the QboUnavailable sites are: a sync
            # job that swallows the status leaves no trace that a company
            # stopped working.
            # WARNING, not ERROR: this is a steady state already reported to
            # the caller as a 409, and a sync job polling a disconnected
            # company would emit ~1440 ERROR lines a day and bury real faults.
            logger.warning(
                "QBO company %s is disconnected (token_status=%s)",
                company.code, company.token_status,
            )
            raise QboCompanyDisconnected(
                f"QBO company {company.code} needs reconnecting "
                f"(token_status={company.token_status}). "
                "Please reconnect via /admin/companies."
            )
        return company

    def _get_company_by_realm(self, realm_id: str) -> QboCompany:
        """Get QBO company by realm ID."""
        company = (
            self.db.query(QboCompany).filter(QboCompany.realm_id == realm_id).first()
        )
        if not company:
            raise QboNotFound(f"QBO company not found for realm: {realm_id}")
        return company

    def get_company_by_code(self, code: str) -> QboCompany:
        """
        Get QBO company by code.

        Args:
            code: Company code (e.g., "FOR-482")

        Returns:
            QboCompany instance

        Raises:
            QboNotFound: no company with that code (404)
            QboCompanyDisconnected: it exists, authorization revoked (409)
        """
        company = self.db.query(QboCompany).filter(QboCompany.code == code).first()
        if not company:
            raise QboNotFound(f"QBO company not found: {code}")
        if company.token_status in RECONNECT_REQUIRED_STATUSES:
            logger.warning(
                "QBO company %s is disconnected (token_status=%s)",
                code, company.token_status,
            )
            raise QboCompanyDisconnected(
                f"QBO company {code} needs reconnecting "
                f"(token_status={company.token_status}). "
                "Please reconnect via /admin/companies."
            )
        return company

    def _needs_refresh(self, company: QboCompany) -> bool:
        """Check if token needs refresh."""
        if not company.token_expires_at:
            return True
        # as_utc on the DB side: correct whether the column has been
        # migrated to timestamptz yet or not, so the code and the ALTER can
        # land in either order without a window where naive meets aware.
        return utcnow() + TOKEN_REFRESH_BUFFER >= as_utc(company.token_expires_at)

    def _refresh_token(self, company: QboCompany) -> None:
        """Refresh OAuth token and persist to database.

        IMPORTANT: Intuit rotates refresh tokens on each refresh.
        If we successfully refresh but fail to save, we lose the new token.
        """
        # Read now: a rollback below expires `company`, and reading it after
        # that would reload the row.
        code = company.code
        credentials = settings.get_qbo_credentials(
            company.region, is_sandbox=company.is_sandbox
        )
        if not credentials:
            env_label = "sandbox" if company.is_sandbox else company.region
            # Logged as well as raised: a missing environment variable is not a
            # caller mistake, and a sync job that swallows the 503 would leave no
            # server-side trace. The sibling refresh-failure site already logs.
            logger.error("QBO credentials not configured for: %s", env_label)
            raise QboUnavailable(f"QBO credentials not configured for: {env_label}")

        client_id, client_secret = credentials
        environment = "sandbox" if company.is_sandbox else "production"

        auth_client = AuthClient(
            client_id=client_id,
            client_secret=client_secret,
            access_token=company.access_token,
            refresh_token=company.refresh_token,
            environment=environment,
            redirect_uri=settings.qbo_callback_url,
        )

        saving = False
        try:
            # Refresh the token - this INVALIDATES the old refresh token!
            auth_client.refresh()
            saving = True

            # CRITICAL: Save new tokens immediately
            # If this fails, the old refresh token is already invalid
            company.access_token = auth_client.access_token
            company.refresh_token = auth_client.refresh_token
            # Intuit states both lifetimes in the response `refresh()` just
            # received; `intuitlib.utils.send_request` copies every key of it
            # onto the client, so these are read rather than assumed (#34).
            apply_token_expiries(company, auth_client)
            company.last_refreshed_at = utcnow()
            company.token_status = "active"

            self.db.commit()
            logger.info(f"Refreshed token for company {code}")

        except Exception as e:
            # Log the error with details
            logger.error(f"Token refresh failed for company {code}: {e}")

            # Try to mark the company as needing reconnection
            try:
                # Roll back only after a failed save: a failed flush leaves
                # the session needing it even with nothing dirty. When Intuit
                # itself failed nothing was written, and a rollback would hand
                # the connection back, so the write below would wait on the
                # pool while holding the company's refresh lock.
                if saving:
                    self.db.rollback()
                company.token_status = "refresh_failed"
                self.db.commit()
            except Exception as db_error:
                logger.error(f"Failed to update token_status: {db_error}")
                self.db.rollback()

            # 503, which is what this PR specified and was reviewed against.
            #
            # A pass of this review changed it to 409 "reconnect this company",
            # on the reasoning that the message already says so. That was
            # wrong, for a reason worth leaving here: the `except Exception`
            # above catches every failure, including requests.ConnectionError,
            # Timeout and an Intuit 5xx. Labelling those 409 pages a human to
            # perform an OAuth reconnect on a company whose authorization is
            # perfectly good. 503 covers the transient case honestly and is
            # still the fix that matters — before this PR all of it was a 404.
            #
            # Separating the two properly means asking _is_transient_qbo_error
            # here and answering 409 only for a genuinely dead grant. That is
            # a real improvement and it is filed, not smuggled in at the end
            # of a review with nobody left to look at it.
            raise QboUnavailable(
                f"Token refresh failed for {code}. "
                f"Please reconnect at /admin/companies. Error: {e}"
            )

    def refresh_if(
        self, company: QboCompany, due: Callable[[QboCompany], bool]
    ) -> bool:
        """Refresh `company` if `due` still holds once its lock is ours.

        Blocks on the pool, the lock and Intuit: call it in a thread. The
        connection comes before the lock (see `RefreshLock`), and the row is
        re-read inside it because another refresh or a disconnect may have
        just finished.

        Raises:
            QboUnavailable: the refresh failed, or the one this call waited for
                failed or did not finish in time.
        """
        self.db.connection()
        lock = refresh_lock(company.id)
        failures = lock.failures
        if not lock.acquire(timeout=REFRESH_WAIT_SECONDS):
            logger.error("Token refresh for company %s is still running", company.code)
            raise QboUnavailable(
                f"A token refresh for {company.code} is still running. Try again shortly."
            )
        try:
            self.db.refresh(company)
            if not due(company):
                return False
            if lock.failures != failures:
                raise QboUnavailable(
                    f"A token refresh for {company.code} just failed. Try again shortly."
                )
            try:
                self._refresh_token(company)
            except Exception:
                lock.failures += 1
                raise
            return True
        finally:
            lock.release()

    def _ensure_fresh_token(self, company: QboCompany) -> None:
        """Refresh a stale token; 409 if the company was disconnected meanwhile."""
        self.refresh_if(
            company,
            lambda c: c.token_status not in RECONNECT_REQUIRED_STATUSES
            and self._needs_refresh(c),
        )
        self._get_company(company.id)

    async def _client(self, company: QboCompany) -> QuickBooks:
        """`_get_client` in a thread: it calls Intuit and may refresh the token.

        asyncio's executor, not FastAPI's threadpool: this request holds a
        pool connection, and the threadpool can fill with auth calls waiting
        for one.
        """
        return await asyncio.to_thread(self._get_client, company)

    def _get_client(self, company: QboCompany) -> QuickBooks:
        """Get or create QuickBooks client for a company."""
        cache_key = f"{company.id}:{company.token_expires_at}"

        if cache_key not in self._clients:
            # Check if token needs refresh
            if self._needs_refresh(company):
                self._ensure_fresh_token(company)

            credentials = settings.get_qbo_credentials(
                company.region, is_sandbox=company.is_sandbox
            )
            if not credentials:
                env_label = "sandbox" if company.is_sandbox else company.region
                # Logged as well as raised: a missing environment variable is not a
                # caller mistake, and a sync job that swallows the 503 would leave no
                # server-side trace. The sibling refresh-failure site already logs.
                logger.error("QBO credentials not configured for: %s", env_label)
                raise QboUnavailable(f"QBO credentials not configured for: {env_label}")

            client_id, client_secret = credentials
            # Sandbox companies use the "sandbox" environment (Development keys);
            # the QuickBooks SDK derives the sandbox API URL from this automatically.
            environment = "sandbox" if company.is_sandbox else "production"

            auth_client = AuthClient(
                client_id=client_id,
                client_secret=client_secret,
                access_token=company.access_token,
                refresh_token=company.refresh_token,
                environment=environment,
                redirect_uri=settings.qbo_callback_url,
            )

            self._clients[cache_key] = QuickBooks(
                auth_client=auth_client,
                refresh_token=company.refresh_token,
                company_id=company.realm_id,
                minorversion=QBO_MINOR_VERSION,
            )

        return self._clients[cache_key]

    # -------------------------------------------------------------------------
    # Transient-fault retry
    # -------------------------------------------------------------------------

    async def _with_retry(self, operation, *, op: str):
        """Await ``operation()`` (an async callable) with transient-fault retry.

        Shared retry driver for READ paths. Retries up to QBO_RETRY_ATTEMPTS
        times (1 + 2) on transient faults (see `_is_transient_qbo_error`),
        backing off per QBO_RETRY_BACKOFF_SECONDS. Deterministic faults (auth,
        validation, not-found, ValueError, report 4xx) raise immediately. If
        retries are exhausted it raises QboUnavailable (503), chained to the
        last fault: a persistent QBO outage is never masked as an
        empty/success result, and never reported as a 500, which reads as
        this service being broken and made a caller page support over an
        Intuit-side blip (#108).

        Must NOT be used on mutation/create paths: retrying a non-idempotent
        write could double-post to QBO.
        """
        last_exc: Exception | None = None
        for attempt in range(1, QBO_RETRY_ATTEMPTS + 1):
            try:
                return await operation()
            except Exception as exc:
                if not _is_transient_qbo_error(exc):
                    raise
                last_exc = exc
                if attempt == QBO_RETRY_ATTEMPTS:
                    logger.warning(
                        "QBO transient fault on %s: exhausted %d attempts, "
                        "answering 503: %s",
                        op,
                        QBO_RETRY_ATTEMPTS,
                        exc,
                    )
                    raise QboUnavailable(
                        f"QuickBooks unavailable: {op} failed {QBO_RETRY_ATTEMPTS} "
                        f"times with a transient fault; retry later. Last: {exc}"
                    ) from exc
                # Clamp to the last backoff so bumping QBO_RETRY_ATTEMPTS beyond
                # the tuple length reuses the final delay instead of IndexError.
                backoff = QBO_RETRY_BACKOFF_SECONDS[
                    min(attempt - 1, len(QBO_RETRY_BACKOFF_SECONDS) - 1)
                ]
                logger.warning(
                    "QBO transient fault on %s (attempt %d/%d), retrying in "
                    "%ds: %s",
                    op,
                    attempt,
                    QBO_RETRY_ATTEMPTS,
                    backoff,
                    exc,
                )
                await asyncio.sleep(backoff)
        # Unreachable: loop either returns or raises. Guard for type-checkers.
        raise last_exc  # type: ignore[misc]

    async def _to_thread_with_retry(self, fn, *, op: str):
        """Run a blocking SDK call in a thread, retrying transient QBO faults.

        Thin wrapper over `_with_retry` for the SDK read methods: runs the
        blocking `fn` via asyncio.to_thread on each attempt. See `_with_retry`
        for retry/backoff/re-raise semantics. READ paths only — never wrap a
        non-idempotent mutation (double-post risk).
        """
        return await self._with_retry(lambda: asyncio.to_thread(fn), op=op)

    # -------------------------------------------------------------------------
    # Result paging
    #
    # QBO answers a query with at most QBO_MAX_PAGE_SIZE rows no matter what
    # MAXRESULTS asks for, so a list endpoint cannot return a complete set by
    # raising a limit — it pages with STARTPOSITION, and it has to say when a
    # page is not the whole answer.
    # -------------------------------------------------------------------------

    async def _query_page(
        self,
        entity,
        *,
        client,
        clause: str | None,
        offset: int,
        limit: int,
        op: str,
    ) -> list[dict[str, Any]]:
        """Run one QBO query, ordered by Id, and return its rows as dicts.

        The ordering is load-bearing. QBO's default order is neither Id nor
        TxnDate — an unfiltered invoice query answers 94670, 93743, 94659,
        94679, 94678 — and STARTPOSITION indexes into whatever that order is.
        It is stable for a set nothing is writing to, which is why a walk looks
        correct in a quiet moment, but a row inserted mid-walk lands wherever
        that undocumented order puts it. Land it before the cursor and one row
        shifts across the page boundary: returned twice, or never returned at
        all. A walk of the bill ledger is ~28 pages and several minutes against
        a live AP ledger, and `/invoices/trailing-12m/summary` sums TotalAmt
        across its walk, so the skew reads as a wrong dollar figure inside a
        `complete: true` response — the same defect class this paging exists to
        remove. Ordering by an ascending Id puts every insert past the cursor,
        where it can neither duplicate nor skip a row.

        A `changed_since` filter (#33) adds a second way to enter the set: an
        edit to an old, low-Id record moves it into the window mid-walk, before
        the cursor, and the boundary row comes back twice. That is a duplicate,
        never a skip. LastUpdatedTime only moves forward, so nothing leaves a
        `>=` window, and the routes return inactive rows by default under
        `changed_since`, so a deactivation cannot remove one either. The
        record that entered is missed by this walk and caught by the next,
        provided the caller's next watermark is taken before its first page.
        That contract is stated in `CHANGED_SINCE_DESCRIPTION`.

        Both the filtered and unfiltered cases go through `where()` so exactly
        one ORDERBY spelling is ever sent. The SDK is internally inconsistent
        about it — `ListMixin.where()` emits ` ORDERBY `, `ListMixin.all()`
        emits ` ORDER BY ` — and splitting on `clause` would put two query
        dialects into production, one per code path. `where("")` builds the
        same SELECT `all()` would, minus one special case: `all()` asks for
        `SELECT *, Sku` when the entity is Item.

        This docstring used to say Item therefore could not be paged, on the
        premise that "QBO leaves Sku out of `*`". That premise is wrong, and it
        was measured rather than argued. The deployed service already reaches
        QuickBooks through `where()` for `/api/items/?active_only=true` (via
        `ListMixin.filter`) and through `all()` for `active_only=false`, so
        production answers the question directly. On 2026-09-18, FOR-138:

            where() path   19 rows, 12 carrying a non-empty Sku
            all()   path   19 rows, 12 carrying a non-empty Sku
            rows where the two paths disagree on Sku:  0

        `SELECT *` returns Sku for Item. The SDK's extra column is belt and
        braces. The limit of that measurement, stated so nobody re-derives it:
        FOR-138 is the only connected company with any Sku set — FOR-336,
        AUT-691 and FOR-971 hold 14, 2 and 3 items with none between them — so
        it is one company's evidence, and it is the only company that can
        produce evidence at all.

        One condition an entity has to meet before it belongs here: a top-level
        `Id` to order by. Ordering is what makes an offset mean the same thing
        on two different requests, so an entity without an `Id` cannot be paged
        — see `_fetch_whole_with_signal`, which is how the two such entities
        report completeness without a cursor.
        """

        def _fetch():
            # QBO's STARTPOSITION is 1-based; `offset` is 0-based on the wire.
            return entity.where(
                clause or "",
                order_by=QBO_PAGE_ORDER_BY,
                start_position=offset + 1,
                max_results=limit,
                qb=client,
            )

        objects = await self._to_thread_with_retry(_fetch, op=op)
        return [obj.to_dict() for obj in objects]

    async def _count_matching(
        self, entity, *, client, clause: str | None, op: str
    ) -> int | None:
        """Count the rows a query matches in QBO, across all pages.

        Returns None when the size could not be established, whether because
        QBO answered without a `totalCount` or because the COUNT itself
        faulted. Callers treat None as "size unknown", never as "complete".

        Never raises. Both callers reach this only after QuickBooks has
        already served them rows, so a COUNT that fails leaves the size
        unknown rather than the page invalid — and letting it propagate
        discards data QBO successfully returned, turning a served page into a
        500 through the router's catch-all. In `_fetch_all_pages` that is up
        to twenty pages of rows thrown away over a failed follow-up query.

        Logged rather than swallowed. `total=None` makes `has_more` True at
        both call sites, so the caller is told the set may continue, which is
        the safe reading — but a COUNT failing every time is a real fault and
        the response is otherwise indistinguishable from QBO declining to
        count. The log line carries the same `{op}_count` label
        `_to_thread_with_retry` uses, so a degrading COUNT and its retries
        correlate.

        At ERROR, not WARNING: this branch is only reached once
        `_to_thread_with_retry` has exhausted its attempts or judged the fault
        non-transient, which is the terminal case. This module already draws
        that line — the retry loop warns per attempt, and a refresh that
        finally fails logs an error. A COUNT faulting on every request strips
        X-Total-Count from every list response indefinitely, and there is no
        error tracking in this service to catch it above the log.

        `except Exception` and not BaseException: `asyncio.CancelledError`
        derives from BaseException, so a cancelled request still unwinds
        rather than being recorded as an unknown count.
        """

        def _count():
            return entity.count(clause or "", qb=client)

        try:
            return await self._to_thread_with_retry(_count, op=f"{op}_count")
        except Exception:
            logger.error(
                "%s_count failed; serving the rows with an unknown total", op,
                exc_info=True,
            )
            return None

    async def _fetch_whole_with_signal(
        self, entity, *, client, op: str, limit: int
    ) -> PagedResult:
        """Fetch an entity that cannot be paged, and say whether it was whole.

        For the two entities with no top-level `Id`, ordering by Id is not
        available, so an offset cannot mean the same thing on two requests and
        the endpoint has no cursor to offer. What it CAN offer is the fact a
        caller actually needs: whether the rows it just received are all of
        them. That is #20's remedy, applied to both of them.

        `has_more` is False only on proof. A short page is proof — QBO had
        fewer rows than we asked for. A full page is not, so the COUNT decides,
        and an unanswered COUNT (`total` None) leaves `has_more` True: size
        unknown, may continue. `next_offset` stays None throughout because
        `has_more` is the only paging fact these two can honestly report.
        """
        def _fetch():
            return entity.all(max_results=limit, qb=client)

        items = await self._to_thread_with_retry(_fetch, op=op)
        rows = [i.to_dict() for i in items]

        if len(rows) < limit:
            return PagedResult(
                rows=rows, offset=0, total=len(rows), has_more=False, pageable=False
            )

        total = self._trustworthy_total(
            await self._count_matching(entity, client=client, clause=None, op=op),
            0,
            len(rows),
        )
        return PagedResult(
            rows=rows,
            offset=0,
            total=total,
            has_more=total is None or total > len(rows),
            pageable=False,
        )

    @staticmethod
    def _trustworthy_total(total: int | None, offset: int, row_count: int) -> int | None:
        """Drop a COUNT that contradicts the rows already in hand.

        QuickBooks does not answer COUNT meaningfully for every entity, and it
        does not say so. Measured against production on 2026-09-18, the day
        this shipped: `/api/reference/exchange-rates` returns as many rows as
        asked — 100, 500, 1000 — while `SELECT COUNT(*) FROM ExchangeRate`
        answers 100 every time. So the endpoint served 1000 rows alongside
        `X-Total-Count: 100` and `X-Has-More: false`, claiming a complete
        result set while truncating 900 rows. That is precisely the failure the
        paging work exists to remove, reintroduced through the COUNT.

        The invariant: rows were just observed at positions
        [offset, offset + row_count), so a total below `offset + row_count`
        contradicts data already in hand and cannot be believed. An unbelievable
        total becomes None, which every caller already treats as "size unknown"
        and which forces `has_more` True — the safe reading.

        No constraint when `row_count` is 0: an empty page past the end proves
        nothing about the size, and `total` legitimately sits below `offset`
        there.
        """
        if total is None or row_count == 0:
            return total
        if total < offset + row_count:
            logger.error(
                "QuickBooks COUNT returned %d but %d row(s) were served from "
                "offset %d; discarding the count as unusable and reporting the "
                "size as unknown",
                total, row_count, offset,
            )
            return None
        return total

    async def _fetch_by_id(self, entity, entity_id, *, client, op: str, label: str):
        """Read one record by id, or raise QboNotFound.

        Every by-id read in this service used to surface a missing record as a
        500 carrying QuickBooks' raw error text, because `ReadMixin.get()`
        raises rather than returning a falsy object and nothing caught it — so
        the `if not result:` guard in each router was unreachable and the
        404 it raises never fired (#37).

        **QuickBooks answers with at least THREE different errors for the same
        condition**, which is why this catches a CLASS rather than a list of
        codes. Measured against production on 2026-09-23, id 999999 on all 31
        by-id endpoints this service exposes:

            610  ObjectNotFoundException   28 endpoints
            2010 ValidationException        2 — customers and vendors
                 "Request has invalid or unsupported property"
            2500 ValidationException        1 — tax agencies
                 "Invalid Reference Id : TaxAgency element id 999999 not found"

        The first cut of this fix hardcoded 610 and 2010, because the first
        measurement covered 22 endpoints and was then applied to 31. Review
        caught the gap and the remaining nine were measured; tax agencies
        answered with a third code, so `/api/tax/agencies/{id}` would still
        have returned 500. Enumerating codes is whack-a-mole, and this is the
        evidence.

        So the rule is structural instead. A by-id GET carries exactly ONE
        caller-supplied property — the id — and FastAPI has already coerced it
        to an int before this runs, so a non-integer never reaches QuickBooks.
        A validation failure about the REQUEST is therefore about the id, and an
        id QuickBooks will not accept is a record the caller cannot have.

        **`3001 ThrottleExceeded` is the exception, and it is the dangerous
        one.** It sits in the same 2000-4999 band and arrives as the same
        ValidationException, but it is not a complaint about the request at all
        — it is a complaint about the rate of requests. Mapped to 404 it would
        tell a caller that a record which exists does not, at exactly the moment
        the service is under load, and a link validator acting on that answer
        would retire a good record. It is re-raised untouched, so a throttled
        read fails as a failure the way every other unmapped QBO error does.

        `ReadMixin.get()` fetches `/v3/company/{id}/{entity}/{pk}` directly
        rather than issuing a query, so the query-path codes (4000 parsing,
        4001 validation, 4002 processing) cannot arise here — 3001 is the whole
        of the non-request band on this path.

        A SyncToken conflict (5310) cannot occur on this path either: that is a
        write concern and this issues a GET. Guarding against it would be
        defensive code for a case that cannot arise. Validation errors on the
        WRITE paths are untouched — this helper is only reached by by-id reads.

        QuickBooks' own message rides along in the detail on ALL THREE, per the
        rule that its words reach the caller rather than being summarised away.
        The 610 arm used to drop it while the validation arm kept it, which made
        the claim true of three endpoints and false of twenty-eight. Its text is
        not always boilerplate either: tax codes and tax rates answer 610 with
        "Object Not Found : TaxCode" and "Object Not Found : TaxRate", naming
        the entity the caller asked about.
        """
        def _get():
            return entity.get(entity_id, qb=client)

        try:
            return await self._to_thread_with_retry(_get, op=op)
        except ObjectNotFoundException as exc:
            raise QboNotFound(f"{label} {entity_id} not found: {exc}") from exc
        except ValidationException as exc:
            if exc.error_code == QBO_THROTTLE_EXCEEDED:
                raise
            raise QboNotFound(f"{label} {entity_id} not found: {exc}") from exc

    async def _fetch_page(
        self,
        entity,
        *,
        client,
        clause: str | None,
        offset: int,
        limit: int,
        op: str,
    ) -> PagedResult:
        """Fetch one page and establish whether it is the whole result set.

        A short page ends the result set, so `offset + len(rows)` is the total
        and the COUNT round trip is skipped. A full page is ambiguous — it is
        equally the last page of an exactly-divisible set and the first of
        many — and that ambiguity is precisely what used to be resolved
        wrongly in silence, so it costs one COUNT query to resolve it.

        An empty page past the first proves the end of the result set — QBO
        answers a STARTPOSITION beyond the end with no rows — but it does not
        establish the size, because `offset` there is a number the caller chose
        rather than the count of anything. So `has_more` is False on the
        evidence of the empty page while `total` comes from a COUNT, and stays
        None if QBO does not answer it. That is the one place the two facts
        come from different sources.
        """
        rows = await self._query_page(
            entity, client=client, clause=clause, offset=offset, limit=limit, op=op
        )
        overshot = not rows and offset > 0
        if len(rows) < limit and not overshot:
            return PagedResult(
                rows=rows, offset=offset, total=offset + len(rows), has_more=False
            )

        # `_count_matching` never raises: a COUNT that faults comes back as
        # None, the same "size unknown" this already handles.
        total = await self._count_matching(entity, client=client, clause=clause, op=op)
        if overshot:
            # has_more stays False even when the COUNT went unanswered. The
            # empty page is itself the proof that no row exists at or past this
            # offset, so completeness here is established rather than inferred
            # from `total`. Flipping it to True on `total is None` would claim
            # rows exist past a page just proven empty, and hand back a
            # next_offset of offset + 0 — a cursor that never advances.
            return PagedResult(rows=rows, offset=offset, total=total, has_more=False)

        total = self._trustworthy_total(total, offset, len(rows))
        has_more = total is None or total > offset + len(rows)
        return PagedResult(rows=rows, offset=offset, total=total, has_more=has_more)

    async def _fetch_all_pages(
        self,
        entity,
        *,
        client,
        clause: str | None,
        op: str,
        max_pages: int = QBO_MAX_PAGES_PER_WALK,
    ) -> PagedResult:
        """Walk every page of a query, for endpoints that aggregate server-side.

        An aggregate computed over a truncated slice is a wrong number wearing
        a 200, so these walk to the end. The page budget bounds the walk at
        `max_pages * QBO_MAX_PAGE_SIZE` rows; exhausting it returns what was
        collected with `has_more` true rather than passing a prefix off as the
        whole ledger.
        """
        rows: list[dict[str, Any]] = []
        for _ in range(max_pages):
            page = await self._query_page(
                entity,
                client=client,
                clause=clause,
                offset=len(rows),
                limit=QBO_MAX_PAGE_SIZE,
                op=op,
            )
            rows.extend(page)
            if len(page) < QBO_MAX_PAGE_SIZE:
                return PagedResult(rows=rows, offset=0, total=len(rows), has_more=False)

        total = await self._count_matching(entity, client=client, clause=clause, op=op)
        return PagedResult(
            rows=rows,
            offset=0,
            total=total,
            has_more=total is None or total > len(rows),
        )

    # -------------------------------------------------------------------------
    # Entity Methods (async via to_thread)
    # -------------------------------------------------------------------------

    async def get_invoices(
        self,
        company_id: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of invoices, optionally filtered by date range."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Invoice,
            client=client,
            clause=all_of(_txn_date_clause(start_date, end_date), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_invoices",
        )

    async def get_all_invoices(
        self,
        company_id: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> PagedResult:
        """Get every invoice in a date range, paging until QBO runs out."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_all_pages(
            Invoice,
            client=client,
            clause=_txn_date_clause(start_date, end_date),
            op="get_all_invoices",
        )

    async def get_invoice_by_id(
        self, company_id: int, invoice_id: int
    ) -> dict[str, Any]:
        """Get a specific invoice by ID."""
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Invoice, invoice_id, client=client, op="get_invoice_by_id", label="Invoice"
        )
        return result.to_dict()

    async def get_invoice_by_doc_number(
        self, company_id: int, doc_number: str
    ) -> dict[str, Any] | None:
        """Get a specific invoice by DocNumber."""
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            results = Invoice.where(string_equals("DocNumber", doc_number), qb=client)
            return results[0] if results else None

        invoice = await self._to_thread_with_retry(_fetch, op="get_invoice_by_doc_number")
        return invoice.to_dict() if invoice else None

    async def get_customers(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the customer list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Customer,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_customers",
        )

    async def get_customer_by_id(
        self, company_id: int, customer_id: int
    ) -> dict[str, Any]:
        """Get a specific customer by ID."""
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Customer, customer_id, client=client, op="get_customer_by_id", label="Customer"
        )
        return result.to_dict()

    async def get_vendors(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of vendors, optionally limited to active ones."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Vendor,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_vendors",
        )

    async def get_vendor_by_id(
        self, company_id: int, vendor_id: int
    ) -> dict[str, Any]:
        """Get a specific vendor by ID."""
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Vendor, vendor_id, client=client, op="get_vendor_by_id", label="Vendor"
        )
        return result.to_dict()

    async def create_customer(
        self, company_id: int, customer_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a Customer in QBO.

        Args:
            company_id: QBO company ID
            customer_data: Dict with DisplayName, CompanyName, GivenName,
                FamilyName, Title, Suffix, PrimaryEmailAddr, PrimaryPhone,
                Mobile, BillAddr, ShipAddr, SalesTermRef, CurrencyRef,
                PaymentMethodRef, Notes, PrintOnCheckName, Taxable, Active,
                ParentRef, etc.

        Returns:
            Created Customer as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            cust = Customer()

            # Simple string/bool fields
            for field in (
                "DisplayName", "CompanyName", "GivenName", "FamilyName",
                "Title", "Suffix", "Notes", "PrintOnCheckName",
            ):
                if field in customer_data:
                    setattr(cust, field, customer_data[field])

            if "Taxable" in customer_data:
                cust.Taxable = customer_data["Taxable"]
            if "Active" in customer_data:
                cust.Active = customer_data["Active"]

            # Email
            if "PrimaryEmailAddr" in customer_data:
                email = EmailAddress()
                email.Address = customer_data["PrimaryEmailAddr"].get("Address", "")
                cust.PrimaryEmailAddr = email

            # Phone fields
            for phone_field in ("PrimaryPhone", "Mobile"):
                if phone_field in customer_data:
                    phone = PhoneNumber()
                    phone.FreeFormNumber = customer_data[phone_field].get("FreeFormNumber", "")
                    setattr(cust, phone_field, phone)

            # Address fields
            for addr_field in ("BillAddr", "ShipAddr"):
                if addr_field in customer_data:
                    addr_data = customer_data[addr_field]
                    addr = Address()
                    for key in ("Line1", "Line2", "City", "CountrySubDivisionCode", "PostalCode", "Country"):
                        if key in addr_data:
                            setattr(addr, key, addr_data[key])
                    setattr(cust, addr_field, addr)

            # Ref fields
            for ref_field in ("SalesTermRef", "CurrencyRef", "PaymentMethodRef", "ParentRef"):
                if customer_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(customer_data[ref_field]["value"])
                    ref.name = customer_data[ref_field].get("name")
                    setattr(cust, ref_field, ref)

            # Customer() starts with Job=False, which contradicts a ParentRef:
            # QuickBooks refuses that create with 2010 (#115).
            cust.Job = True if customer_data.get("ParentRef") else None

            return cust

        cust = _build()
        return await _save_new(lambda: cust.save(qb=client), "customer")

    async def create_account(
        self, company_id: int, account_data: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Create an Account (chart-of-accounts entry) in QBO.

        Useful for seeding a sandbox company with the accounts that production
        Items / transactions reference before recreating them.

        Args:
            company_id: QBO company ID
            account_data: Dict with Name (required) and AccountType (required,
                e.g. "Bank", "Expense", "Income", "Other Current Asset",
                "Accounts Payable", "Credit Card", "Equity", "Fixed Asset").
                Optional: AccountSubType, AcctNum, Description, Classification,
                Active, SubAccount, CurrencyRef, ParentRef.

        Returns:
            Created Account as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            acct = Account()

            # Simple string fields
            for field in (
                "Name", "AccountType", "AccountSubType", "AcctNum",
                "Description", "Classification",
            ):
                if field in account_data:
                    setattr(acct, field, account_data[field])

            # Bool fields
            for bool_field in ("Active", "SubAccount"):
                if bool_field in account_data:
                    setattr(acct, bool_field, account_data[bool_field])

            # Ref fields
            for ref_field in ("CurrencyRef", "ParentRef"):
                if account_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(account_data[ref_field]["value"])
                    ref.name = account_data[ref_field].get("name")
                    setattr(acct, ref_field, ref)

            # The SDK's Account() starts with "" in AccountSubType, AcctNum,
            # Description and FullyQualifiedName, and to_json sends them.
            # QuickBooks reads "" as a value: an empty AccountSubType is a 2170
            # ("Either an AccountType or an AccountSubType must be specified")
            # even when AccountType is set, and an AcctNum in a company without
            # account numbers is a 2010. Every create through this route failed
            # that way (talent's first live create, 2026-12-11). Send only what
            # the caller gave; None is left out of the JSON.
            for field in (
                "AccountSubType", "AcctNum", "Description", "FullyQualifiedName",
            ):
                if field not in account_data:
                    setattr(acct, field, None)
            # SubAccount defaults to False, which contradicts a ParentRef.
            if "SubAccount" not in account_data:
                acct.SubAccount = True if account_data.get("ParentRef") else None

            return acct

        acct = _build()
        return await _save_new(
            lambda: acct.save(qb=client, request_id=request_id), "account"
        )

    async def create_item(
        self, company_id: int, item_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create an Item (product/service) in QBO.

        Useful for recreating production Items in a sandbox for testing. Note
        that account Refs (IncomeAccountRef, etc.) must point at accounts in the
        *target* company — a production account Id won't exist in the sandbox,
        so resolve the sandbox account Id (e.g. via GET /api/accounts/) before
        creating.

        Args:
            company_id: QBO company ID
            item_data: Dict with Name (required) and Type (required: "Service",
                "NonInventory", or "Inventory"). Optional: Description,
                PurchaseDesc, Sku, UnitPrice, PurchaseCost, Taxable,
                SalesTaxIncluded, PurchaseTaxIncluded, TrackQtyOnHand, QtyOnHand,
                InvStartDate, Active, SubItem, and Ref fields IncomeAccountRef
                (required for sale-able items), ExpenseAccountRef,
                AssetAccountRef (required for Inventory), ParentRef,
                SalesTaxCodeRef, PurchaseTaxCodeRef.

        Returns:
            Created Item as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            item = Item()

            # Simple string fields
            for field in (
                "Name", "Type", "Description", "PurchaseDesc", "Sku",
                "InvStartDate",
            ):
                if field in item_data:
                    setattr(item, field, item_data[field])

            # Numeric fields
            for num_field in ("UnitPrice", "PurchaseCost", "QtyOnHand"):
                if num_field in item_data:
                    setattr(item, num_field, item_data[num_field])

            # Bool fields
            for bool_field in (
                "Active", "Taxable", "SalesTaxIncluded", "PurchaseTaxIncluded",
                "TrackQtyOnHand", "SubItem",
            ):
                if bool_field in item_data:
                    setattr(item, bool_field, item_data[bool_field])

            # Ref fields
            for ref_field in (
                "IncomeAccountRef", "ExpenseAccountRef", "AssetAccountRef",
                "ParentRef", "SalesTaxCodeRef", "PurchaseTaxCodeRef",
            ):
                if item_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(item_data[ref_field]["value"])
                    ref.name = item_data[ref_field].get("name")
                    setattr(item, ref_field, ref)

            # Item() starts with SubItem=False, which contradicts a ParentRef:
            # QuickBooks refuses that create with 6150 (#115).
            if "SubItem" not in item_data:
                item.SubItem = True if item_data.get("ParentRef") else None

            return item

        item = _build()
        return await _save_new(lambda: item.save(qb=client), "item")

    async def create_vendor(
        self, company_id: int, vendor_data: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a Vendor in QBO.

        Args:
            company_id: QBO company ID
            vendor_data: Dict with DisplayName, CompanyName, GivenName,
                FamilyName, Title, Suffix, PrimaryEmailAddr, PrimaryPhone,
                Mobile, BillAddr, TermRef, CurrencyRef, TaxIdentifier,
                AcctNum, PrintOnCheckName, Active, Notes, etc.

        Returns:
            Created Vendor as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            vnd = Vendor()

            # Simple string fields
            for field in (
                "DisplayName", "CompanyName", "GivenName", "FamilyName",
                "Title", "Suffix", "Notes", "PrintOnCheckName",
                "TaxIdentifier", "AcctNum",
            ):
                if field in vendor_data:
                    setattr(vnd, field, vendor_data[field])

            if "Active" in vendor_data:
                vnd.Active = vendor_data["Active"]

            if "Vendor1099" in vendor_data:
                vnd.Vendor1099 = vendor_data["Vendor1099"]

            # Email
            if "PrimaryEmailAddr" in vendor_data:
                email = EmailAddress()
                email.Address = vendor_data["PrimaryEmailAddr"].get("Address", "")
                vnd.PrimaryEmailAddr = email

            # Phone fields
            for phone_field in ("PrimaryPhone", "Mobile"):
                if phone_field in vendor_data:
                    phone = PhoneNumber()
                    phone.FreeFormNumber = vendor_data[phone_field].get("FreeFormNumber", "")
                    setattr(vnd, phone_field, phone)

            # Address
            if "BillAddr" in vendor_data:
                addr_data = vendor_data["BillAddr"]
                addr = Address()
                for key in ("Line1", "Line2", "City", "CountrySubDivisionCode", "PostalCode", "Country"):
                    if key in addr_data:
                        setattr(addr, key, addr_data[key])
                vnd.BillAddr = addr

            # Ref fields (Vendor uses TermRef, not SalesTermRef)
            for ref_field in ("TermRef", "CurrencyRef"):
                if vendor_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(vendor_data[ref_field]["value"])
                    ref.name = vendor_data[ref_field].get("name")
                    setattr(vnd, ref_field, ref)

            return vnd

        vnd = _build()
        return await _save_new(
            lambda: vnd.save(qb=client, request_id=request_id), "vendor"
        )

    async def get_accounts(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the chart of accounts."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Account,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_accounts",
        )

    async def get_account_by_id(
        self, company_id: int, account_id: int
    ) -> dict[str, Any]:
        """Get a specific account by ID."""
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Account, account_id, client=client, op="get_account_by_id", label="Account"
        )
        return result.to_dict()

    async def get_account_by_number(
        self, company_id: int, account_number: str
    ) -> dict[str, Any] | None:
        """Get account by account number."""
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            results = Account.where(string_equals("AcctNum", account_number), qb=client)
            return results[0] if results else None

        account = await self._to_thread_with_retry(_fetch, op="get_account_by_number")
        return account.to_dict() if account else None

    async def _lookup_all(self, entity, company_id: int, clause: str, op: str) -> list[dict[str, Any]]:
        """Walk every row matching `clause`, or 503 if the walk was cut short.

        A lookup that answers "no match" from a truncated walk would send the
        caller to create a duplicate, so truncation is an error.
        """
        company = self._get_company(company_id)
        client = await self._client(company)
        page = await self._fetch_all_pages(entity, client=client, clause=clause, op=op)
        if page.has_more:
            raise QboUnavailable(f"{op}: result set too large to search completely")
        return page.rows

    async def lookup_vendors(
        self,
        company_id: int,
        display_name: str | None = None,
        email: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find vendors, active and inactive, by exact DisplayName and/or email.

        QBO cannot filter on PrimaryEmailAddr, so an email match walks the
        vendors (narrowed by DisplayName when that is also given) and compares
        locally, case-insensitively and ignoring surrounding whitespace.
        """
        clause = _active_clause(False)
        if display_name is not None:
            clause = f"{string_equals('DisplayName', display_name)} AND {clause}"
        rows = await self._lookup_all(Vendor, company_id, clause, "lookup_vendors")
        if email is None:
            return rows
        wanted = email.strip().lower()
        return [
            r for r in rows
            if ((r.get("PrimaryEmailAddr") or {}).get("Address") or "").strip().lower() == wanted
        ]

    async def lookup_accounts(self, company_id: int, name: str) -> list[dict[str, Any]]:
        """Find accounts, active and inactive, by exact Name.

        Names repeat under different parents, so every match comes back and the
        caller reads FullyQualifiedName and ParentRef.
        """
        clause = f"{string_equals('Name', name)} AND {_active_clause(False)}"
        return await self._lookup_all(Account, company_id, clause, "lookup_accounts")

    async def _set_active(
        self,
        entity,
        company_id: int,
        entity_id: int,
        active: bool,
        *,
        label: str,
    ) -> dict[str, Any]:
        """Sparse-update `Active` on a Vendor or Account, a no-op if already there."""
        return await self._set_field(
            entity, company_id, entity_id, "Active", active, label=label
        )

    async def _set_field(
        self,
        entity,
        company_id: int,
        entity_id: int,
        field: str,
        value: Any,
        *,
        label: str,
    ) -> dict[str, Any]:
        """Sparse-update one field on a QBO record, a no-op if already there.

        No requestid: QBO replays the first answer for a repeated id, so a
        deactivate then activate sent under one id would leave the record
        inactive behind a 200. The already-in-state check is the idempotency.

        QBO's refusals of the update come back as the caller's error: 5010
        (stale SyncToken, someone edited the record between read and write) is
        409, retryable; any other validation refusal, such as 6240 when a
        reactivated name collides with an active one, is 400. The SDK raises
        the bare QuickbooksException for 5000-9999 and ValidationException for
        2000-4999; its other subclasses (auth, severe, not found) are not the
        caller's fault and propagate.
        """
        return await self._sparse_update(
            entity, company_id, entity_id, {field: value},
            label=label, op=f"set_{label.lower()}_{field.lower()}",
        )

    async def _sparse_update(
        self,
        entity,
        company_id: int,
        entity_id: int,
        fields: dict[str, Any],
        *,
        label: str,
        op: str,
        nested_keys: dict[str, tuple[str, ...]] | None = None,
    ) -> dict[str, Any]:
        """Sparse-update several fields at once; see `_set_field` for the rules.

        A no-op when every field already holds the value asked for. A nested
        object replaces QuickBooks' copy whole, so it counts as already there
        only when every key in `nested_keys[field]` matches, a key left out
        matching only an empty stored one. Without `nested_keys`, the keys sent.
        """
        import json as _json

        company = self._get_company(company_id)
        client = await self._client(company)
        record = await self._fetch_by_id(entity, entity_id, client=client, op=op, label=label)
        current = record.to_dict()

        def _holds(key: str, value: Any) -> bool:
            have = current.get(key)
            if isinstance(value, dict):
                keys = (nested_keys or {}).get(key, tuple(value))
                return isinstance(have, dict) and all(
                    (have.get(k) or None) == (value.get(k) or None) for k in keys
                )
            return have == value

        if all(_holds(k, v) for k, v in fields.items()):
            return current

        def _update():
            url = "{0}/company/{1}/{2}".format(client.api_url, client.company_id, label.lower())
            payload = {
                "Id": str(record.Id),
                "SyncToken": str(record.SyncToken),
                "sparse": True,
                **fields,
            }
            response = client.post(url, _json.dumps(payload), params={"operation": "update"})
            return entity.from_json(response[label])

        logger.info(f"Updating {label} {entity_id} {sorted(fields)} for company {company.code}")
        try:
            result = await asyncio.to_thread(_update)
        except QuickbooksException as e:
            refusal = qbo_refusal(e)
            if refusal is None:
                raise
            raise refusal from e
        return result.to_dict()

    async def set_vendor_active(
        self, company_id: int, vendor_id: int, active: bool
    ) -> dict[str, Any]:
        return await self._set_active(Vendor, company_id, vendor_id, active, label="Vendor")

    async def set_vendor_1099(
        self, company_id: int, vendor_id: int, vendor_1099: bool
    ) -> dict[str, Any]:
        """Set a vendor's Vendor1099 flag (Talent adopts only 1099 vendors)."""
        return await self._set_field(
            Vendor, company_id, vendor_id, "Vendor1099", vendor_1099, label="Vendor"
        )

    async def set_account_active(
        self, company_id: int, account_id: int, active: bool
    ) -> dict[str, Any]:
        return await self._set_active(Account, company_id, account_id, active, label="Account")

    async def update_customer(
        self, company_id: int, customer_id: int, changes: dict[str, Any]
    ) -> dict[str, Any]:
        """Sparse-update a customer's own fields (PartnerConnect #906).

        The body is checked against a closed list before anything is fetched,
        so a refused body costs no QuickBooks call. Returns the customer
        unchanged when it already holds every value sent.
        """
        fields = build_customer_patch(changes)
        return await self._sparse_update(
            Customer, company_id, customer_id, fields,
            label="Customer", op="update_customer",
            nested_keys=_CUSTOMER_PATCH_OBJECTS,
        )

    async def get_bills(
        self,
        company_id: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of bills, optionally filtered by date range."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Bill,
            client=client,
            clause=all_of(_txn_date_clause(start_date, end_date), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_bills",
        )

    async def get_bill_by_id(
        self, company_id: int, bill_id: int
    ) -> dict[str, Any]:
        """Get a specific bill by ID."""
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Bill, bill_id, client=client, op="get_bill_by_id", label="Bill"
        )
        return result.to_dict()

    async def delete_bill(
        self, company_id: int, bill_id: int
    ) -> dict[str, Any]:
        """Delete a bill in QBO.

        Args:
            company_id: QBO company ID
            bill_id: QBO Bill ID to delete

        Returns:
            Deleted Bill as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _delete():
            bill = Bill.get(bill_id, qb=client)
            if not bill:
                raise QboNotFound(f"Bill {bill_id} not found")
            return bill.delete(qb=client)

        result = await asyncio.to_thread(_delete)
        return result.to_dict() if hasattr(result, 'to_dict') else {"Id": str(bill_id), "status": "Deleted"}

    async def delete_invoice(
        self, company_id: int, invoice_id: int
    ) -> dict[str, Any]:
        """Delete an invoice in QBO.

        Args:
            company_id: QBO company ID
            invoice_id: QBO Invoice ID to delete

        Returns:
            Deleted Invoice as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _delete():
            invoice = Invoice.get(invoice_id, qb=client)
            if not invoice:
                raise QboNotFound(f"Invoice {invoice_id} not found")
            return invoice.delete(qb=client)

        result = await asyncio.to_thread(_delete)
        return result.to_dict() if hasattr(result, 'to_dict') else {"Id": str(invoice_id), "status": "Deleted"}

    async def create_invoice(
        self, company_id: int, invoice_data: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Create an Invoice in QBO from exactly the fields the caller gave.

        Sent as a plain dict, never through `Invoice()`: the SDK object starts
        with TotalAmt "", GlobalTaxCalculation "TaxExcluded", ExchangeRate 1,
        AllowIPNPayment true and empty dates, and to_json sends them all (the
        #112 class). See `build_invoice_payload` for the accepted fields.

        Raises:
            QboBadPayload: the body failed `build_invoice_payload`; nothing
                was sent to QBO.
        """
        import json as _json

        payload = build_invoice_payload(invoice_data)
        company = self._get_company(company_id)
        client = await self._client(company)

        def _create():
            response = client.create_object(
                "Invoice", _json.dumps(payload), request_id=request_id
            )
            return Invoice.from_json(response["Invoice"])

        return await _save_new(_create, "invoice")

    async def set_invoice_email_status(
        self, company_id: int, invoice_id: int, email_status: str
    ) -> dict[str, Any]:
        """Set EmailStatus on an invoice (sparse update), a no-op if already set.

        Replaces Make 564800 module 46, which marks an invoice EmailSent after
        PartnerConnect emails it through Postmark rather than QBO's send.
        """
        return await self._set_field(
            Invoice, company_id, invoice_id, "EmailStatus", email_status,
            label="Invoice",
        )

    async def get_invoice_pdf(self, company_id: int, invoice_id: int) -> bytes:
        """Download QuickBooks' PDF of an invoice. A read, so it retries."""
        company = self._get_company(company_id)
        client = await self._client(company)

        def _download():
            return client.download_pdf("Invoice", invoice_id)

        try:
            return await self._to_thread_with_retry(_download, op="get_invoice_pdf")
        except ObjectNotFoundException as exc:
            raise QboNotFound(f"Invoice {invoice_id} not found") from exc

    @staticmethod
    def _is_voided_invoice(invoice) -> bool:
        """A voided invoice totals 0, keeps its lines at 0, and is marked.

        Unlike a voided payment it keeps its lines: FOR-138 invoice 81272
        reads TotalAmt 0, Balance 0, three lines of Amount 0, and PrivateNote
        "Voided", which QuickBooks writes itself. A $0 invoice that was never
        voided has no such note, so the zero alone is not the marker.

        Measured 2026-12-13 across all 10,939 FOR-138 invoices: every one of
        the 76 voided invoices (2015 to 2026) has a PrivateNote that starts
        with "Voided", either bare or "Voided - <reason>", and all its lines
        at 0. None has the marker anywhere else in the note.
        """
        if float(invoice.TotalAmt or 0) != 0:
            return False
        if any(float(getattr(line, "Amount", 0) or 0) != 0 for line in invoice.Line or []):
            return False
        return (invoice.PrivateNote or "").startswith("Voided")

    async def void_invoice(
        self, company_id: int, invoice_id: int
    ) -> dict[str, Any]:
        """Void an invoice in QBO. QuickBooks keeps the record at zero.

        Same shape as `void_payment`: the void fires once with no retry, an
        invoice already voided is a no-op, and only the first fetch maps a
        610 to 404, so a 610 after the void is never reported as not found.

        Returns:
            The Invoice as a dict after the re-read, plus `already_voided`.
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            return Invoice.get(invoice_id, qb=client)

        try:
            existing = await asyncio.to_thread(_fetch)
        except ObjectNotFoundException as exc:
            raise QboNotFound(f"Invoice {invoice_id} not found") from exc

        if self._is_voided_invoice(existing):
            result = existing.to_dict()
            result["already_voided"] = True
            return result

        def _void():
            _require_void_ack(existing.void(qb=client), "invoice", invoice_id)
            # Re-read: QBO answers the void with a sparse object.
            return Invoice.get(invoice_id, qb=client)

        # asyncio.to_thread, not _to_thread_with_retry: a retried void after
        # QBO applied it fails as a re-void and reports 500 on correct books.
        voided = await asyncio.to_thread(_void)
        result = voided.to_dict()
        result["already_voided"] = False
        return result

    async def update_bill(
        self, company_id: int, bill_id: str, sparse_payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Sparse-update a Bill in QBO.

        Builds a POST against /v3/company/{realm}/bill?operation=update with
        ``Id`` and ``sparse: true`` injected server-side, plus whatever fields
        the caller supplied (``SyncToken`` is required by QBO). Returns the
        updated Bill as a dict.

        SyncToken mismatch (QBO error code 5310) raises ValidationException;
        the router translates that into a 409.

        Args:
            company_id: QBO company ID
            bill_id: QBO Bill ID to update
            sparse_payload: Fields to update (must include SyncToken)

        Returns:
            Updated Bill as dict
        """
        import json as _json

        company = self._get_company(company_id)
        client = await self._client(company)

        def _update():
            url = "{0}/company/{1}/bill".format(client.api_url, client.company_id)
            payload = dict(sparse_payload)
            payload["Id"] = str(bill_id)
            payload["sparse"] = True
            params = {"operation": "update"}
            response = client.post(url, _json.dumps(payload), params=params)
            if isinstance(response, dict) and "Bill" in response:
                return Bill.from_json(response["Bill"])
            return response

        logger.info(f"Updating Bill {bill_id} for company {company.code}")
        result = await asyncio.to_thread(_update)
        if hasattr(result, "to_dict"):
            return result.to_dict()
        if isinstance(result, dict):
            return result
        return {"Id": str(bill_id), "status": "Updated"}

    async def create_bill(
        self, company_id: int, bill_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a Bill in QBO.

        Args:
            company_id: QBO company ID
            bill_data: Dict with VendorRef, TxnDate, DueDate, DocNumber,
                PrivateNote, GlobalTaxCalculation (TaxExcluded,
                TaxInclusive or NotApplicable, passed to QBO as given and
                not sent when omitted), APAccountRef, DepartmentRef,
                CurrencyRef, and
                Line[] (each line: Amount, Description, plus
                AccountBasedExpenseLineDetail with AccountRef/ClassRef/
                CustomerRef/TaxCodeRef).

        Returns:
            Created Bill as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            bill = Bill()

            for field in (
                "TxnDate", "DueDate", "DocNumber", "PrivateNote", "GlobalTaxCalculation",
            ):
                if field in bill_data:
                    setattr(bill, field, bill_data[field])

            for ref_field in (
                "VendorRef", "APAccountRef", "DepartmentRef",
                "CurrencyRef", "SalesTermRef",
            ):
                if bill_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(bill_data[ref_field]["value"])
                    ref.name = bill_data[ref_field].get("name")
                    setattr(bill, ref_field, ref)

            for line_data in bill_data.get("Line", []):
                line = AccountBasedExpenseLine()
                line.Amount = line_data["Amount"]
                if "Description" in line_data:
                    line.Description = line_data["Description"]

                detail_data = line_data.get("AccountBasedExpenseLineDetail", {})
                detail = AccountBasedExpenseLineDetail()
                if "BillableStatus" in detail_data:
                    detail.BillableStatus = detail_data["BillableStatus"]
                for ref_field in ("AccountRef", "CustomerRef", "ClassRef", "TaxCodeRef"):
                    if detail_data.get(ref_field):
                        ref = Ref()
                        ref.value = str(detail_data[ref_field]["value"])
                        ref.name = detail_data[ref_field].get("name")
                        setattr(detail, ref_field, ref)
                line.AccountBasedExpenseLineDetail = detail

                bill.Line.append(line)

            return bill

        bill = _build()
        return await _save_new(lambda: bill.save(qb=client), "bill")

    async def get_payments(
        self,
        company_id: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of payments, optionally filtered by date range."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Payment,
            client=client,
            clause=all_of(_txn_date_clause(start_date, end_date), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_payments",
        )

    async def get_payment_by_id(
        self, company_id: int, payment_id: int
    ) -> dict[str, Any]:
        """Get a specific payment by ID."""
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Payment, payment_id, client=client, op="get_payment_by_id", label="Payment"
        )
        return result.to_dict()

    async def create_payment(
        self, company_id: int, payment_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a client Payment in QBO, applied to invoices via LinkedTxn.

        Only the fields below are accepted, and any other key is refused
        rather than dropped: a misspelled `DepositToAccountRef` would
        otherwise land the money in Undeposited Funds behind a 201. That
        includes `Id` and `SyncToken`, because the SDK's `save()` issues an
        UPDATE whenever `Id` is set. Every line must link at least one
        transaction; without one QBO books an unapplied customer credit and
        the invoice stays open.

        `DepositToAccountRef` must be a Bank or Other Current Asset account;
        QBO refuses any other type, and its refusal text reaches the caller.
        Omitted, QBO deposits to Undeposited Funds.

        Args:
            company_id: QBO company ID
            payment_data: Dict with CustomerRef, TotalAmt, TxnDate,
                DepositToAccountRef, PrivateNote, PaymentRefNum,
                PaymentMethodRef, ARAccountRef, ExchangeRate, and Line[]
                (each line: Amount, LinkedTxn[] of {TxnId, TxnType}).

        Returns:
            Created Payment as dict
        Raises:
            QboBadPayload: an unaccepted key, a missing CustomerRef / TotalAmt /
                Line, or a line linking no transaction. Nothing is sent to QBO.
        """
        scalar_fields = ("TotalAmt", "TxnDate", "PrivateNote", "PaymentRefNum", "ExchangeRate")
        ref_fields = ("CustomerRef", "DepositToAccountRef", "PaymentMethodRef", "ARAccountRef")
        unknown = sorted(set(payment_data) - set(scalar_fields) - set(ref_fields) - {"Line"})
        if unknown:
            raise QboBadPayload(f"Payment fields not accepted: {', '.join(unknown)}")
        # TotalAmt 0 is a real amount: a $0 payment closes an invoice against a
        # journal entry (#81). Only absent or null counts as missing for it.
        missing = [f for f in ("CustomerRef", "Line") if not payment_data.get(f)]
        if payment_data.get("TotalAmt") is None:
            missing.insert(1, "TotalAmt")
        if missing:
            raise QboBadPayload(f"Payment requires: {', '.join(missing)}")
        if any(not line.get("LinkedTxn") for line in payment_data["Line"]):
            raise QboBadPayload("Every Payment line needs a LinkedTxn naming the invoice it pays")

        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            p = Payment()
            for field in scalar_fields:
                if field in payment_data:
                    setattr(p, field, payment_data[field])

            for ref_field in ref_fields:
                if payment_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(payment_data[ref_field]["value"])
                    ref.name = payment_data[ref_field].get("name")
                    setattr(p, ref_field, ref)

            for line_data in payment_data["Line"]:
                line = PaymentLine()
                line.Amount = line_data["Amount"]
                for txn_data in line_data.get("LinkedTxn", []):
                    txn = LinkedTxn()
                    txn.TxnId = str(txn_data["TxnId"])
                    txn.TxnType = txn_data["TxnType"]
                    line.LinkedTxn.append(txn)
                p.Line.append(line)

            return p

        p = _build()
        return await _save_new(lambda: p.save(qb=client), "payment")

    async def void_payment(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        """Void a customer Payment in QBO, reopening the invoices it paid.

        Same shape as `void_bill_payment`: Payment carries the SDK's
        `VoidMixin`, the void fires once with no retry, a payment already in
        the voided state is a no-op, and only the first fetch maps a 610 to
        404. QuickBooks writes "Voided" into PrivateNote itself, so there is
        no stamp here; the SDK's save() is a full update and would replace a
        memo rather than amend it (#25).

        Voided shape, measured 2026-11-03: FOR-971 Payment 270 reads
        TotalAmt 0 with `Line: []`. FOR-138's QBO-made credit-link payments
        also total 0 but keep two lines, so `_is_voided` (zero AND no lines)
        tells them apart exactly as it does for bill payments.

        Returns:
            The Payment as a dict after the re-read, plus `already_voided`.
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            return Payment.get(entity_id, qb=client)

        try:
            existing = await asyncio.to_thread(_fetch)
        except ObjectNotFoundException as exc:
            raise QboNotFound(f"Payment {entity_id} not found") from exc

        if self._is_voided(existing):
            result = existing.to_dict()
            result["already_voided"] = True
            return result

        def _void():
            _require_void_ack(existing.void(qb=client), "payment", entity_id)
            # Re-read: QBO answers the void with a sparse object.
            return Payment.get(entity_id, qb=client)

        # asyncio.to_thread, not _to_thread_with_retry: a retried void after
        # QBO applied it fails as a re-void and reports 500 on correct books.
        voided = await asyncio.to_thread(_void)
        result = voided.to_dict()
        result["already_voided"] = False
        return result

    # -------------------------------------------------------------------------
    # BillPayment
    # -------------------------------------------------------------------------

    async def get_bill_payments(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of bill payments."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            BillPayment,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_bill_payments",
        )

    async def get_bill_payment_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            BillPayment, entity_id, client=client, op="get_bill_payment_by_id", label="BillPayment"
        )
        return result.to_dict()

    async def get_bill_payments_by_bill_id(
        self, company_id: int, bill_id: int
    ) -> list[dict[str, Any]]:
        """Get the bill payments linked to a specific bill.

        Read the link off the bill, then fetch the payments it names. The bill
        carries the payment side of the link — QBO writes a
        `BillPaymentCheck` / `BillPaymentCreditCard` LinkedTxn onto the bill
        when it is paid — so the payments are addressable by Id and this costs
        two queries whatever the age of the bill.

        It used to pull the first 1000 BillPayments in the ledger and filter
        them in Python for a link back to the bill. That window was the most
        recent few months, so a bill paid before it answered `[]` with a 200 —
        the same answer as a bill that was never paid, to a question that is
        usually asked as "has this been paid?". Measured against production on
        2026-08-03: bill 64848 (2024-01-31, $25,000, Balance 0) returned no
        payments, while its LinkedTxn named BillPayment 65852, whose own
        LinkedTxn names bill 64848. Across twelve bills recent enough for the
        old path to work, both routes returned the identical payment.

        Walking the whole BillPayment ledger instead would be correct and
        useless: ~27,000 rows is minutes per request for an answer two queries
        give.
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _read_bill():
            return Bill.get(bill_id, qb=client)

        try:
            bill = await self._to_thread_with_retry(
                _read_bill, op="get_bill_payments_by_bill_id_bill"
            )
        except ObjectNotFoundException as exc:
            # 404, not 500: the caller named a bill that does not exist. Also
            # not `[]` — that would read as "this bill has no payments".
            raise QboNotFound(f"Bill not found: {bill_id}") from exc

        payment_ids: list[str] = []
        for txn in bill.LinkedTxn:
            # BillPaymentCheck and BillPaymentCreditCard both appear here, as
            # do PurchaseOrder / VendorCredit / ReimburseCharge links, which
            # are not payments. str() because the SDK's LinkedTxn defaults
            # TxnType to 0 for a link QBO sent without one.
            if not str(txn.TxnType).startswith(BILL_PAYMENT_LINK_PREFIX):
                continue
            txn_id = str(txn.TxnId)
            if txn_id not in payment_ids:
                payment_ids.append(txn_id)

        if not payment_ids:
            return []

        def _read_payments():
            return BillPayment.where(
                id_in("Id", payment_ids),
                max_results=QBO_MAX_PAGE_SIZE,
                qb=client,
            )

        items = await self._to_thread_with_retry(
            _read_payments, op="get_bill_payments_by_bill_id"
        )
        rows = [i.to_dict() for i in items]

        # The bill named these ids; the query asked for exactly them. An id
        # that comes back short was named by the bill and could not be read —
        # QBO leaves the LinkedTxn in place on some delete paths, so the link
        # outlives the payment. Returning what did resolve answers "what paid
        # this bill?" with a subset that looks like the whole: a $25,000 bill
        # settled by $15,000 + $10,000 reads as $15,000 paid, and the 0-of-N
        # case reads as `[]`, which is the never-paid answer this lookup was
        # rewritten to stop giving. Refusing is the only answer that is not
        # quietly wrong.
        returned = {str(row.get("Id")) for row in rows}
        unresolved = [pid for pid in payment_ids if pid not in returned]
        if unresolved:
            logger.error(
                "Bill %s links %d BillPayment(s) but only %d resolved; "
                "unresolved id(s): %s",
                bill_id,
                len(payment_ids),
                len(rows),
                ", ".join(unresolved),
            )
            # RuntimeError, not ValueError or QboNotFound: this bill WAS found, so
            # answering 404 would trade one wrong answer for another. Since #15
            # not-found is QboNotFound and the `except ValueError -> 404` clauses
            # are gone, so the original hazard is retired — but the refusal still
            # must not be mistakable for a missing record.
            raise RuntimeError(
                f"Bill {bill_id} links {len(payment_ids)} BillPayment(s) but "
                f"only {len(rows)} resolved; unresolved id(s): "
                f"{', '.join(unresolved)}"
            )

        return rows

    async def create_bill_payment(
        self, company_id: int, payment_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a BillPayment in QBO.

        Args:
            company_id: QBO company ID
            payment_data: Dict with PayType, VendorRef, TotalAmt, Line, etc.

        Returns:
            Created BillPayment as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            bp = BillPayment()
            bp.PayType = payment_data.get("PayType", "Check")
            bp.TotalAmt = payment_data["TotalAmt"]
            bp.PrivateNote = payment_data.get("PrivateNote", "")
            bp.DocNumber = payment_data.get("DocNumber", "")
            # Without it QBO dates the payment the day it is created (#50).
            if "TxnDate" in payment_data:
                bp.TxnDate = payment_data["TxnDate"]

            if payment_data.get("VendorRef"):
                ref = Ref()
                ref.value = str(payment_data["VendorRef"]["value"])
                ref.name = payment_data["VendorRef"].get("name")
                bp.VendorRef = ref

            if payment_data.get("APAccountRef"):
                ref = Ref()
                ref.value = str(payment_data["APAccountRef"]["value"])
                ref.name = payment_data["APAccountRef"].get("name")
                bp.APAccountRef = ref

            if payment_data.get("DepartmentRef"):
                ref = Ref()
                ref.value = str(payment_data["DepartmentRef"]["value"])
                ref.name = payment_data["DepartmentRef"].get("name")
                bp.DepartmentRef = ref

            if payment_data.get("PayType") == "Check" and payment_data.get("CheckPayment"):
                cp = CheckPayment()
                if payment_data["CheckPayment"].get("BankAccountRef"):
                    ref = Ref()
                    ref.value = str(payment_data["CheckPayment"]["BankAccountRef"]["value"])
                    ref.name = payment_data["CheckPayment"]["BankAccountRef"].get("name")
                    cp.BankAccountRef = ref
                cp.PrintStatus = payment_data["CheckPayment"].get("PrintStatus", "NotSet")
                bp.CheckPayment = cp

            for line_data in payment_data.get("Line", []):
                line = BillPaymentLine()
                line.Amount = line_data["Amount"]
                for txn_data in line_data.get("LinkedTxn", []):
                    txn = LinkedTxn()
                    txn.TxnId = str(txn_data["TxnId"])
                    txn.TxnType = txn_data["TxnType"]
                    line.LinkedTxn.append(txn)
                bp.Line.append(line)

            return bp

        bp = _build()
        return await _save_new(lambda: bp.save(qb=client), "bill payment")

    async def void_bill_payment(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        """Void a BillPayment in QBO.

        No hand-rolled request needed, unlike `void_journal_entry`: BillPayment
        carries the SDK's `VoidMixin`, which maps it to
        `operation=update&include=void`, so `bp.void(qb=client)` is the whole
        operation.

        Voiding twice is a no-op rather than an error. QBO rejects a re-void
        as a non-transient ValidationException, and the caller here is a
        reconciler that re-runs over the same set of cancelled transfers — so
        without this check every pass after the first would answer 500 for
        books that are already correct. A zeroed `TotalAmt` is QBO's own mark
        of a voided payment.

        There is deliberately no PrivateNote parameter. See #25: the SDK's
        `save()` is a FULL update for this object (`sparse` defaults to False
        and `to_json()` ships `Line`, `TotalAmt` and `VendorRef`), so stamping
        a note is a replace, not an amend — it would overwrite any memo the
        payment already carried and cannot be verified without a live write.

        Args:
            company_id: QBO company ID
            entity_id: QBO BillPayment ID to void

        Returns:
            The BillPayment as a dict, with `TotalAmt` zeroed by QBO, plus
            `already_voided` when it was found in that state.
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            return BillPayment.get(entity_id, qb=client)

        # Only the fetch is inside the not-found mapping. A 610 raised by the
        # re-read AFTER the void has fired would otherwise be reported as
        # "BillPayment not found" — telling a reconciler that never retries a
        # 404 that a void which actually happened never did.
        try:
            existing = await asyncio.to_thread(_fetch)
        except ObjectNotFoundException as exc:
            # ReadMixin.get() returns from_json(...) or raises; it never
            # returns a falsy object, so a `if not bp` guard here would be
            # dead code and the 610 would surface as a 500. Same mapping as
            # get_bill_payments_by_bill_id.
            raise QboNotFound(f"BillPayment {entity_id} not found") from exc

        if self._is_voided(existing):
            result = existing.to_dict()
            result["already_voided"] = True
            return result

        def _void():
            _require_void_ack(existing.void(qb=client), "bill payment", entity_id)
            # Re-read rather than trusting the void's response: QBO answers a
            # sparse update with a sparse object, so the caller would get a
            # near-empty payment back instead of the zeroed one.
            return BillPayment.get(entity_id, qb=client)

        # asyncio.to_thread, NOT _to_thread_with_retry. That helper says
        # "READ paths only — never wrap a non-idempotent mutation (double-post
        # risk)" and it means it: a transient fault raised after QBO has
        # applied the void re-runs the closure and voids a second time, and
        # the re-void fails non-transiently, so the caller is told 500 for
        # books that were corrected. Every other mutation here uses to_thread.
        voided = await asyncio.to_thread(_void)
        result = voided.to_dict()
        # Present on both paths rather than only the short-circuit, so a
        # caller reads one shape and never has to tell absent from false.
        result["already_voided"] = False
        return result

    @staticmethod
    def _is_voided(payment) -> bool:
        """A voided BillPayment has a zero TotalAmt AND no lines.

        The zero alone is not enough, and assuming it was would have
        reintroduced the defect this endpoint exists to fix. A BillPayment
        that applies a VendorCredit legitimately totals zero while being
        entirely live — this service creates them, and CLAUDE.md describes
        the route as "also applies VendorCredit via LinkedTxn". Treating
        those as already-voided means answering 200, never calling void(),
        and leaving the bill falsely closed.

        Measured against production on 2026-08-23, company FOR-971: voided
        BillPayment 659 reads TotalAmt 0 with `Line: []`, while five live
        payments (35, 133, 147 among them) read TotalAmt 0 with two lines
        each. The empty Line is what QBO clears on a void; the total is
        shared by both states.

        An absent or unreadable TotalAmt answers False, not True — `or 0`
        would coerce it to zero and report the payment voided on the strength
        of a field that was never there. Note what this does and does not
        buy: `BillPayment.from_json` always sets TotalAmt (to 0 when the
        payload omits it) and Line (to []), so against a real SDK object the
        None branch never fires and the discriminator rests entirely on Line.
        It is defence for a hand-built object, not the thing keeping
        production correct — the empty Line is.

        The direction is deliberate wherever it does apply. Wrongly answering
        "already voided" skips the void silently and leaves the bill closed;
        wrongly attempting a void on something already voided draws a loud
        rejection from QBO that someone will see. When the state cannot be
        established, attempt it.
        """
        total = getattr(payment, "TotalAmt", None)
        if total is None:
            return False
        try:
            total = float(total)
        except (TypeError, ValueError):
            return False
        return total == 0.0 and not getattr(payment, "Line", None)

    # -------------------------------------------------------------------------
    # CreditMemo
    # -------------------------------------------------------------------------

    async def get_credit_memos(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of credit memos."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            CreditMemo,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_credit_memos",
        )

    async def get_credit_memo_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            CreditMemo, entity_id, client=client, op="get_credit_memo_by_id", label="CreditMemo"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Deposit
    # -------------------------------------------------------------------------

    async def get_deposits(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of deposits."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Deposit,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_deposits",
        )

    async def get_deposit_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Deposit, entity_id, client=client, op="get_deposit_by_id", label="Deposit"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Estimate
    # -------------------------------------------------------------------------

    async def get_estimates(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of estimates."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Estimate,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_estimates",
        )

    async def get_estimate_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Estimate, entity_id, client=client, op="get_estimate_by_id", label="Estimate"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # JournalEntry
    # -------------------------------------------------------------------------

    async def get_journal_entries(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of journal entries."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            JournalEntry,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_journal_entries",
        )

    async def get_journal_entry_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            JournalEntry, entity_id, client=client, op="get_journal_entry_by_id", label="JournalEntry"
        )
        return result.to_dict()

    async def create_journal_entry(
        self, company_id: int, entry_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a JournalEntry in QBO.

        Args:
            company_id: QBO company ID
            entry_data: Dict with TxnDate, DocNumber, PrivateNote, Adjustment,
                CurrencyRef, ExchangeRate, and Line[] (each line: Amount,
                Description, plus JournalEntryLineDetail with PostingType,
                AccountRef, ClassRef, DepartmentRef, TaxCodeRef, and an
                optional Entity {Type, EntityRef}).

        Returns:
            Created JournalEntry as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            je = JournalEntry()

            for field in ("TxnDate", "DocNumber", "PrivateNote"):
                if field in entry_data:
                    setattr(je, field, entry_data[field])

            if "Adjustment" in entry_data:
                je.Adjustment = entry_data["Adjustment"]
            if "ExchangeRate" in entry_data:
                je.ExchangeRate = entry_data["ExchangeRate"]
            if "TotalAmt" in entry_data:
                je.TotalAmt = entry_data["TotalAmt"]

            if entry_data.get("CurrencyRef"):
                ref = Ref()
                ref.value = str(entry_data["CurrencyRef"]["value"])
                ref.name = entry_data["CurrencyRef"].get("name")
                je.CurrencyRef = ref

            for line_data in entry_data.get("Line", []):
                line = JournalEntryLine()
                if "Amount" in line_data:
                    line.Amount = line_data["Amount"]
                if "Description" in line_data:
                    line.Description = line_data["Description"]
                if "DetailType" in line_data:
                    line.DetailType = line_data["DetailType"]

                detail_data = line_data.get("JournalEntryLineDetail", {}) or {}
                detail = JournalEntryLineDetail()
                if "PostingType" in detail_data:
                    detail.PostingType = detail_data["PostingType"]
                if "BillableStatus" in detail_data:
                    detail.BillableStatus = detail_data["BillableStatus"]
                if "TaxApplicableOn" in detail_data:
                    detail.TaxApplicableOn = detail_data["TaxApplicableOn"]
                if "TaxAmount" in detail_data:
                    detail.TaxAmount = detail_data["TaxAmount"]

                for ref_field in ("AccountRef", "ClassRef", "DepartmentRef", "TaxCodeRef"):
                    if detail_data.get(ref_field):
                        ref = Ref()
                        ref.value = str(detail_data[ref_field]["value"])
                        ref.name = detail_data[ref_field].get("name")
                        setattr(detail, ref_field, ref)

                entity_data = detail_data.get("Entity") or detail_data.get("EntityRef")
                if entity_data:
                    entity = JournalEntryEntity()
                    if "Type" in entity_data:
                        entity.Type = entity_data["Type"]
                    inner_ref = entity_data.get("EntityRef")
                    if inner_ref:
                        ref = Ref()
                        ref.value = str(inner_ref["value"])
                        ref.name = inner_ref.get("name")
                        entity.EntityRef = ref
                    detail.Entity = entity

                line.JournalEntryLineDetail = detail
                je.Line.append(line)

            return je

        je = _build()
        return await _save_new(lambda: je.save(qb=client), "journal entry")

    async def void_journal_entry(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        """Void a JournalEntry in QBO.

        QBO has no first-class void endpoint for JournalEntry; the SDK's
        VoidMixin is not applied to this object. We fetch the JE for its
        SyncToken, then issue a sparse update with operation=update&include=void
        against the journalentry endpoint.

        Args:
            company_id: QBO company ID
            entity_id: QBO JournalEntry ID to void

        Returns:
            Voided JournalEntry as dict
        """
        import json as _json

        company = self._get_company(company_id)
        client = await self._client(company)

        def _void():
            je = JournalEntry.get(entity_id, qb=client)
            if not je:
                raise QboNotFound(f"JournalEntry {entity_id} not found")

            url = "{0}/company/{1}/journalentry".format(client.api_url, client.company_id)
            payload = {
                "Id": str(je.Id),
                "SyncToken": je.SyncToken,
                "sparse": True,
            }
            params = {"operation": "update", "include": "void"}
            response = client.post(url, _json.dumps(payload), params=params)
            _require_void_ack(response, "journal entry", entity_id)
            if isinstance(response, dict) and "JournalEntry" in response:
                return JournalEntry.from_json(response["JournalEntry"])
            return response

        result = await asyncio.to_thread(_void)
        if hasattr(result, "to_dict"):
            return result.to_dict()
        if isinstance(result, dict):
            return result
        return {"Id": str(entity_id), "status": "Voided"}

    # -------------------------------------------------------------------------
    # Purchase
    # -------------------------------------------------------------------------

    async def get_purchases(
        self,
        company_id: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of purchases, optionally filtered by date range."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Purchase,
            client=client,
            clause=all_of(_txn_date_clause(start_date, end_date), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_purchases",
        )

    async def get_purchase_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Purchase, entity_id, client=client, op="get_purchase_by_id", label="Purchase"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # PurchaseOrder
    # -------------------------------------------------------------------------

    async def get_purchase_orders(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of purchase orders."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            PurchaseOrder,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_purchase_orders",
        )

    async def get_purchase_order_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            PurchaseOrder, entity_id, client=client, op="get_purchase_order_by_id", label="PurchaseOrder"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # RefundReceipt
    # -------------------------------------------------------------------------

    async def get_refund_receipts(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of refund receipts."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            RefundReceipt,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_refund_receipts",
        )

    async def get_refund_receipt_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            RefundReceipt, entity_id, client=client, op="get_refund_receipt_by_id", label="RefundReceipt"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # SalesReceipt
    # -------------------------------------------------------------------------

    async def get_sales_receipts(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of sales receipts."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            SalesReceipt,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_sales_receipts",
        )

    async def get_sales_receipt_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            SalesReceipt, entity_id, client=client, op="get_sales_receipt_by_id", label="SalesReceipt"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Transfer
    # -------------------------------------------------------------------------

    async def get_transfers(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of transfers."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Transfer,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_transfers",
        )

    async def get_transfer_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Transfer, entity_id, client=client, op="get_transfer_by_id", label="Transfer"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # VendorCredit
    # -------------------------------------------------------------------------

    async def get_vendor_credits(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        doc_number: str | None = None,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of vendor credits,optionally those with one DocNumber."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            VendorCredit,
            client=client,
            clause=all_of(string_equals("DocNumber", doc_number) if doc_number is not None else None, _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_vendor_credits",
        )

    async def get_vendor_credit_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            VendorCredit, entity_id, client=client, op="get_vendor_credit_by_id", label="VendorCredit"
        )
        return result.to_dict()

    async def create_vendor_credit(
        self, company_id: int, credit_data: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a VendorCredit in QBO.

        Args:
            company_id: QBO company ID
            credit_data: Dict with VendorRef, TxnDate, DocNumber, PrivateNote,
                TotalAmt, APAccountRef, DepartmentRef, CurrencyRef, and Line[]
                (each line: Amount, Description, plus AccountBasedExpenseLineDetail
                with AccountRef/ClassRef/CustomerRef/TaxCodeRef).

        Returns:
            Created VendorCredit as dict
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            vc = VendorCredit()

            for field in ("TxnDate", "DocNumber", "PrivateNote"):
                if field in credit_data:
                    setattr(vc, field, credit_data[field])

            if "TotalAmt" in credit_data:
                vc.TotalAmt = credit_data["TotalAmt"]

            for ref_field in (
                "VendorRef", "APAccountRef", "DepartmentRef", "CurrencyRef",
            ):
                if credit_data.get(ref_field):
                    ref = Ref()
                    ref.value = str(credit_data[ref_field]["value"])
                    ref.name = credit_data[ref_field].get("name")
                    setattr(vc, ref_field, ref)

            for line_data in credit_data.get("Line", []):
                line = AccountBasedExpenseLine()
                line.Amount = line_data["Amount"]
                if "Description" in line_data:
                    line.Description = line_data["Description"]

                detail_data = line_data.get("AccountBasedExpenseLineDetail", {})
                detail = AccountBasedExpenseLineDetail()
                if "BillableStatus" in detail_data:
                    detail.BillableStatus = detail_data["BillableStatus"]
                for ref_field in ("AccountRef", "CustomerRef", "ClassRef", "TaxCodeRef"):
                    if detail_data.get(ref_field):
                        ref = Ref()
                        ref.value = str(detail_data[ref_field]["value"])
                        ref.name = detail_data[ref_field].get("name")
                        setattr(detail, ref_field, ref)
                line.AccountBasedExpenseLineDetail = detail

                vc.Line.append(line)

            return vc

        vc = _build()
        return await _save_new(
            lambda: vc.save(qb=client, request_id=request_id), "vendor credit"
        )

    async def delete_vendor_credit(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        """Delete a VendorCredit in QBO.

        A vendor credit could be created and read and never removed (#35),
        which left a correction that wrote the wrong credits with no sanctioned
        way back — the service exists so QuickBooks access does not happen by
        hand, and a missing delete pushes it back into the UI.

        **There is no void counterpart and there cannot be one.** The SDK's
        `VoidMixin` covers Invoice, Payment, BillPayment, SalesReceipt and the
        two recurring types; VendorCredit carries only `DeleteMixin`. So a
        credit inside a closed period has no programmatic exit at all: QBO
        refuses the delete, and the refusal text is the whole answer the caller
        gets. That is why this passes QBO's response through rather than
        summarising it.

        Returns:
            QBO's delete response **whole**, exactly as QuickBooks sent it —
            typically `{"VendorCredit": {...}, "time": "..."}`. Unwrapping to
            the entity would discard `time` and any sibling key QBO adds later,
            and a caller reconciling a correction against QuickBooks wants what
            QuickBooks said rather than the part we guessed was interesting.
        Raises:
            QboUnavailable: QuickBooks answered with a Fault the SDK discarded,
                so the delete's outcome is genuinely unknown. Never reported as
                success — see the comment at the raise.

        Raises:
            QboNotFound: no credit with that id in this company.
        """
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            return VendorCredit.get(entity_id, qb=client)

        # The FETCH retries — it is a read, and a retry cannot delete anything.
        # Only the delete below is barred from the retry helper. Leaving the
        # read unretried made a transient fault on the lookup surface as a
        # failed delete, which is a robustness loss against every other read in
        # this service for no safety gain.
        #
        # Only the fetch is inside the not-found mapping, matching
        # void_bill_payment: a 610 from the delete itself is a different event
        # and answering 404 there would report "no such credit" for a call that
        # reached QuickBooks with the credit in hand.
        #
        # ReadMixin.get() returns from_json(...) or raises; it never returns a
        # falsy object. delete_bill's `if not bill:` guard is dead code for
        # exactly that reason and is deliberately not copied here.
        try:
            existing = await self._to_thread_with_retry(
                _fetch, op="delete_vendor_credit_fetch"
            )
        except ObjectNotFoundException as exc:
            raise QboNotFound(f"VendorCredit {entity_id} not found") from exc

        def _delete():
            return existing.delete(qb=client)

        # asyncio.to_thread, NOT _to_thread_with_retry: a delete is not
        # idempotent and that helper is documented READ-paths-only. DeleteMixin
        # sends Id + SyncToken, so a retry after a first attempt that succeeded
        # but whose response was lost comes back as a QBO refusal — which reads
        # to the caller as "the delete failed" when it did not.
        deleted = await asyncio.to_thread(_delete)

        if isinstance(deleted, dict):
            # Whole, not unwrapped. An earlier cut returned
            # `deleted.get("VendorCredit") or deleted`, which silently dropped
            # `time` and would drop any key QBO adds in future — the opposite
            # of what #35 asked for. The caller can reach the entity at
            # `["VendorCredit"]`; it cannot recover a field we threw away.
            return deleted

        # Anything else means None, and None means QuickBooks sent a Fault the
        # SDK dropped on the floor: client.make_request does
        #     if "Fault" in result: self.handle_exceptions(result["Fault"])
        # and handle_exceptions loops over results["Error"], so an EMPTY Error
        # list raises nothing, the function returns, and make_request falls off
        # the end returning None. Verified against the installed SDK.
        #
        # So this branch is the one place we know LEAST about whether the
        # credit is gone. An earlier cut answered 200 {"status": "Deleted"}
        # here, which invents the outcome rather than preserving it and tells
        # an operator reconciling a correction to stop looking at a credit that
        # may still be in the books. Refuse instead; run_qbo_write logs it and
        # answers 500.
        raise QboUnavailable(
            f"QuickBooks returned no usable response deleting VendorCredit "
            f"{entity_id}. It sent a Fault the SDK discarded, so whether the "
            f"credit was deleted is unknown — re-read it before retrying."
        )

    # -------------------------------------------------------------------------
    # Item
    # -------------------------------------------------------------------------

    async def get_items(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the item (product/service) list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Item,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_items",
        )

    async def get_item_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Item, entity_id, client=client, op="get_item_by_id", label="Item"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Employee
    # -------------------------------------------------------------------------

    async def get_employees(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the employee list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Employee,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_employees",
        )

    async def get_employee_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Employee, entity_id, client=client, op="get_employee_by_id", label="Employee"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Department
    # -------------------------------------------------------------------------

    async def get_departments(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the department list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Department,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_departments",
        )

    async def get_department_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Department, entity_id, client=client, op="get_department_by_id", label="Department"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # TimeActivity
    # -------------------------------------------------------------------------

    async def get_time_activities(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of time activities."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            TimeActivity,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_time_activities",
        )

    async def get_time_activity_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            TimeActivity, entity_id, client=client, op="get_time_activity_by_id", label="TimeActivity"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # CompanyInfo
    # -------------------------------------------------------------------------

    async def get_company_info(
        self, company_id: int
    ) -> dict[str, Any] | None:
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            results = CompanyInfo.all(max_results=1, qb=client)
            return results[0] if results else None

        result = await self._to_thread_with_retry(_fetch, op="get_company_info")
        return result.to_dict() if result else None

    # -------------------------------------------------------------------------
    # Change data capture (#33)
    # -------------------------------------------------------------------------

    async def get_changes(
        self,
        company_id: int,
        since: datetime,
        entities: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Everything QuickBooks recorded as changed or deleted since `since`.

        Calls the client's raw `change_data_capture` with a string built here,
        because the SDK's `quickbooks.cdc` wrapper runs a datetime through
        `qb_datetime_format`, which drops the offset. The raw answer also keeps
        each deleted object's `status`.

        Raises:
            HTTPException: QuickBooks refused the request (`qbo_refusal`), for
                example a `since` outside its lookback window.
            QboUnavailable: the answer was a Fault the SDK discarded, had no
                CDCResponse, or the answer reached `CDC_RESPONSE_CAP`.
        """
        names = list(entities) if entities else list(CDC_DEFAULT_ENTITIES)
        since_text = timestamp_literal(since, label="since")
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            return client.change_data_capture(",".join(names), since_text)

        try:
            result = await self._to_thread_with_retry(_fetch, op="get_changes")
        except QuickbooksException as e:
            refusal = qbo_refusal(e)
            if refusal is not None:
                raise refusal from e
            raise
        if result is None:
            # make_request returns None when QuickBooks sent a Fault with an
            # empty Error list: the SDK raised nothing, and nothing is known.
            raise QboUnavailable(
                "QuickBooks answered the change query with a fault it did not "
                "describe, so what changed is unknown; retry."
            )
        return _flatten_cdc(result)

    # -------------------------------------------------------------------------
    # Preferences
    # -------------------------------------------------------------------------

    async def get_preferences(
        self, company_id: int
    ) -> dict[str, Any] | None:
        company = self._get_company(company_id)
        client = await self._client(company)

        def _fetch():
            return Preferences.get(qb=client)

        result = await self._to_thread_with_retry(_fetch, op="get_preferences")
        return result.to_dict() if result else None

    # -------------------------------------------------------------------------
    # TaxAgency
    # -------------------------------------------------------------------------

    async def get_tax_agencies(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the tax-agency list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            TaxAgency,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_tax_agencies",
        )

    async def get_tax_agency_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            TaxAgency, entity_id, client=client, op="get_tax_agency_by_id", label="TaxAgency"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # TaxCode
    # -------------------------------------------------------------------------

    async def get_tax_codes(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the tax-code list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            TaxCode,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_tax_codes",
        )

    async def get_tax_code_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            TaxCode, entity_id, client=client, op="get_tax_code_by_id", label="TaxCode"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # TaxRate
    # -------------------------------------------------------------------------

    async def get_tax_rates(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the tax-rate list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            TaxRate,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_tax_rates",
        )

    async def get_tax_rate_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            TaxRate, entity_id, client=client, op="get_tax_rate_by_id", label="TaxRate"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # CompanyCurrency
    # -------------------------------------------------------------------------

    async def get_company_currencies(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the company-currency list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            CompanyCurrency,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_company_currencies",
        )

    async def get_company_currency_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            CompanyCurrency, entity_id, client=client, op="get_company_currency_by_id", label="CompanyCurrency"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # ExchangeRate (list only - no get by ID)
    # -------------------------------------------------------------------------

    async def get_exchange_rates(
        self, company_id: int, max_results: int = QBO_MAX_PAGE_SIZE
    ) -> PagedResult:
        """Get exchange rates — whole, with a completeness signal, no cursor.

        ExchangeRate is keyed by `AsOfDate` and the currency pair and carries
        no top-level `Id`, so there is nothing stable to order by and an offset
        would hand back duplicates forever. It gets `X-Total-Count` and
        `X-Has-More` and no `X-Next-Offset`: the caller is told whether it has
        everything, which is the fact that was missing, and is not handed a
        cursor that cannot work.
        """
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_whole_with_signal(
            ExchangeRate, client=client, op="get_exchange_rates", limit=max_results
        )

    # -------------------------------------------------------------------------
    # PaymentMethod
    # -------------------------------------------------------------------------

    async def get_payment_methods(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the payment-method list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            PaymentMethod,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_payment_methods",
        )

    async def get_payment_method_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            PaymentMethod, entity_id, client=client, op="get_payment_method_by_id", label="PaymentMethod"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Term
    # -------------------------------------------------------------------------

    async def get_terms(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the terms list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Term,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_terms",
        )

    async def get_term_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Term, entity_id, client=client, op="get_term_by_id", label="Term"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # TrackingClass
    # -------------------------------------------------------------------------

    async def get_classes(
        self,
        company_id: int,
        active_only: bool = True,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the tracking-class list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            TrackingClass,
            client=client,
            clause=all_of(_active_clause(active_only), _changed_since_clause(changed_since)),
            offset=offset,
            limit=max_results,
            op="get_classes",
        )

    async def get_class_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            TrackingClass, entity_id, client=client, op="get_class_by_id", label="Class"
        )
        return result.to_dict()

    async def create_class(
        self, company_id: int, class_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a tracking Class in QBO.

        Args:
            class_data: Name (required). Optional: SubClass and ParentRef
                (a sub-class names its parent), Active.

        Returns:
            Created Class as dict. Put its Id in a line's ClassRef.
        Raises:
            QboBadPayload: an unaccepted key, a blank Name, a non-boolean
                SubClass/Active, a ParentRef without a value, or SubClass
                disagreeing with ParentRef. Nothing is sent to QBO.
        """
        unknown = sorted(set(class_data) - {"Name", "SubClass", "ParentRef", "Active"})
        if unknown:
            raise QboBadPayload(f"Class fields not accepted: {', '.join(unknown)}")
        name = class_data.get("Name")
        if not isinstance(name, str) or not name.strip():
            raise QboBadPayload("Class requires a non-blank Name")
        for bool_field in ("SubClass", "Active"):
            if bool_field in class_data and not isinstance(class_data[bool_field], bool):
                raise QboBadPayload(f"Class {bool_field} must be true or false")
        parent = class_data.get("ParentRef")
        if parent is not None:
            # An Id is a non-blank string or a positive int; bool is an int
            # subclass, so exclude it, or {"value": true} would reach QBO as "True".
            pid = parent.get("value") if isinstance(parent, dict) else None
            if not (
                (isinstance(pid, str) and pid.strip())
                or (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0)
            ):
                raise QboBadPayload('Class ParentRef must be {"value": "<parent class Id>"}')
        # QBO nests a class only when SubClass is true AND ParentRef names the
        # parent. The SDK defaults SubClass to False, so a parent implies it.
        sub_class = class_data.get("SubClass", parent is not None)
        if sub_class != (parent is not None):
            raise QboBadPayload("Class SubClass must be true exactly when ParentRef is given")

        company = self._get_company(company_id)
        client = await self._client(company)

        def _build():
            cls = TrackingClass()
            cls.Name = name
            cls.SubClass = sub_class
            if "Active" in class_data:
                cls.Active = class_data["Active"]
            if parent is not None:
                ref = Ref()
                ref.value = str(parent["value"])
                ref.name = parent.get("name")
                cls.ParentRef = ref
            return cls

        cls = _build()
        return await _save_new(lambda: cls.save(qb=client), "class")

    # -------------------------------------------------------------------------
    # CustomerType
    # -------------------------------------------------------------------------

    async def get_customer_types(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the customer-type list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            CustomerType,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_customer_types",
        )

    async def get_customer_type_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            CustomerType, entity_id, client=client, op="get_customer_type_by_id", label="CustomerType"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Attachable
    # -------------------------------------------------------------------------

    async def get_attachables(
        self,
        company_id: int,
        max_results: int = QBO_MAX_PAGE_SIZE,
        offset: int = 0,
        changed_since: datetime | None = None,
    ) -> PagedResult:
        """Get one page of the attachment list."""
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_page(
            Attachable,
            client=client,
            clause=_changed_since_clause(changed_since),
            offset=offset,
            limit=max_results,
            op="get_attachables",
        )

    async def get_attachable_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            Attachable, entity_id, client=client, op="get_attachable_by_id", label="Attachment"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # RecurringTransaction
    # -------------------------------------------------------------------------

    async def get_recurring_transactions(
        self, company_id: int, max_results: int = QBO_MAX_PAGE_SIZE
    ) -> PagedResult:
        """Get recurring transactions — whole, with a signal, no cursor (#20).

        RecurringTransaction is a wrapper, not a row: the SDK class carries no
        `Id`, only a `class_dict` mapping a wrapped type name to a
        Recurring<Type>, and live rows come back shaped `{"JournalEntry": ...}`
        with no top-level Id at all.

        `_query_page` orders every page by `Id`, which is what makes an offset
        mean the same thing twice. Sending `ORDERBY Id` against an entity that
        has no Id gets one of two answers and both are worse than not paging:
        QBO faults, turning a working 200 into a catch-all 500, or it ignores
        the clause, in which case `offset` silently does nothing while
        X-Has-More and X-Next-Offset tell the caller to keep going and it
        assembles the same rows over and over.

        So it still does not page, and it now says so honestly rather than by
        omission — which is the whole of #20. Measured against production on
        2026-08-17 the four connected companies hold 14, 0, 0 and 0 of these,
        so the 1000-row ceiling is not near; the signal is what was missing.
        """
        company = self._get_company(company_id)
        client = await self._client(company)
        return await self._fetch_whole_with_signal(
            RecurringTransaction,
            client=client,
            op="get_recurring_transactions",
            limit=max_results,
        )

    async def get_recurring_transaction_by_id(
        self, company_id: int, entity_id: int
    ) -> dict[str, Any]:
        company = self._get_company(company_id)
        client = await self._client(company)
        result = await self._fetch_by_id(
            RecurringTransaction, entity_id, client=client, op="get_recurring_transaction_by_id", label="RecurringTransaction"
        )
        return result.to_dict()

    # -------------------------------------------------------------------------
    # Reports (Direct API - SDK doesn't support QBO Reports)
    # -------------------------------------------------------------------------

    async def _fetch_report(
        self, company: QboCompany, report_name: str, params: dict[str, str]
    ) -> dict[str, Any]:
        """Fetch a QBO report via direct API call, retrying transient faults.

        Reports are read-only GETs, so they get the same bounded transient-
        fault retry as the SDK read paths (via `_with_retry`): connect/read
        timeouts and report 5xx (httpx.HTTPStatusError) are retried, while 4xx
        and other deterministic faults surface immediately.
        """
        # Ensure token is fresh
        if self._needs_refresh(company):
            await asyncio.to_thread(self._ensure_fresh_token, company)

        base_url = (
            "https://sandbox-quickbooks.api.intuit.com"
            if company.is_sandbox
            else "https://quickbooks.api.intuit.com"
        )
        url = f"{base_url}/v3/company/{company.realm_id}/reports/{report_name}"
        params["minorversion"] = str(QBO_MINOR_VERSION)

        async def _do() -> dict[str, Any]:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Bearer {company.access_token}",
                        "Accept": "application/json",
                    },
                )
                response.raise_for_status()
                return response.json()

        return await self._with_retry(_do, op=f"report:{report_name}")

    async def get_trial_balance(
        self,
        company_id: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        accounting_method: str = "Accrual",
    ) -> dict[str, Any]:
        """Get Trial Balance report."""
        company = self._get_company(company_id)

        params = {"accounting_method": accounting_method}
        if start_date:
            params["start_date"] = start_date.strftime("%Y-%m-%d")
        if end_date:
            params["end_date"] = end_date.strftime("%Y-%m-%d")

        return await self._fetch_report(company, "TrialBalance", params)

    async def get_balance_sheet(
        self,
        company_id: int,
        as_of_date: datetime | None = None,
        accounting_method: str = "Accrual",
    ) -> dict[str, Any]:
        """Get Balance Sheet report."""
        company = self._get_company(company_id)

        params = {"accounting_method": accounting_method}
        if as_of_date:
            date_str = as_of_date.strftime("%Y-%m-%d")
            params["start_date"] = date_str
            params["end_date"] = date_str

        return await self._fetch_report(company, "BalanceSheet", params)

    async def get_profit_and_loss(
        self,
        company_id: int,
        start_date: datetime,
        end_date: datetime,
        accounting_method: str = "Accrual",
    ) -> dict[str, Any]:
        """Get Profit & Loss report."""
        company = self._get_company(company_id)

        params = {
            "start_date": start_date.strftime("%Y-%m-%d"),
            "end_date": end_date.strftime("%Y-%m-%d"),
            "accounting_method": accounting_method,
        }

        return await self._fetch_report(company, "ProfitAndLoss", params)

    async def get_general_ledger(
        self,
        company_id: int,
        start_date: str | None = None,
        end_date: str | None = None,
        account: str | None = None,
        accounting_method: str = "Accrual",
    ) -> dict[str, Any]:
        """Get General Ledger report (all transactions by account)."""
        company = self._get_company(company_id)

        params = {"accounting_method": accounting_method}
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date
        if account:
            params["account"] = account

        return await self._fetch_report(company, "GeneralLedger", params)


def get_qbo_service(db: Session) -> QBOService:
    """Factory function to create QBOService instance."""
    return QBOService(db)
