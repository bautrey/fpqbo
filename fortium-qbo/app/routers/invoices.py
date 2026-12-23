"""Invoice endpoints using QBO SDK."""

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import verify_api_key
from app.routers._qbo_write import request_id_header, run_qbo_write
from app.services.qbo_service import INVOICE_EMAIL_STATUSES, QBOService, get_qbo_service
from app.utils.paging import (
    MAX_RESULTS_DESCRIPTION,
    CHANGED_SINCE_DESCRIPTION,
    OFFSET_DESCRIPTION,
    PAGING_RESPONSE_HEADERS,
    QBO_MAX_PAGE_SIZE,
    apply_paging_headers,
)
from app.utils.query_dates import parse_date_param, parse_timestamp_param
from app.utils.clock import utcnow

router = APIRouter(
    prefix="/invoices",
    tags=["invoices"],
    dependencies=[Depends(verify_api_key)],
)


async def _get_service(db: Session = Depends(get_db)) -> QBOService:
    return get_qbo_service(db)


@router.get(
    "/",
    response_model=list[dict[str, Any]],
    responses={200: {"headers": PAGING_RESPONSE_HEADERS}},
)
async def list_invoices(
    response: Response,
    company_id: int = Query(..., description="QBO company ID"),
    start_date: str | None = Query(
        None, description="Filter from TxnDate (YYYY-MM-DD or ISO 8601)"
    ),
    end_date: str | None = Query(
        None, description="Filter to TxnDate (YYYY-MM-DD or ISO 8601)"
    ),
    max_results: int = Query(
        QBO_MAX_PAGE_SIZE, ge=1, le=QBO_MAX_PAGE_SIZE, description=MAX_RESULTS_DESCRIPTION
    ),
    offset: int = Query(0, ge=0, description=OFFSET_DESCRIPTION),
    changed_since: str | None = Query(None, description=CHANGED_SINCE_DESCRIPTION),
    qbo: QBOService = Depends(_get_service),
) -> list[dict[str, Any]]:
    """List invoices, optionally filtered by date range.

    One page of a result set. Page with `offset`, and read `X-Has-More` /
    `X-Total-Count` to tell a partial answer from a whole one.
    """
    # Parsed before the try: the catch-all below would rewrite a 422 into a 500.
    parsed_start = parse_date_param(start_date, field="start_date")
    parsed_end = parse_date_param(end_date, field="end_date")
    parsed_changed_since = parse_timestamp_param(changed_since, field="changed_since")
    try:
        page = await qbo.get_invoices(
            company_id=company_id,
            start_date=parsed_start,
            end_date=parsed_end,
            max_results=max_results,
            offset=offset,
            changed_since=parsed_changed_since,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
    apply_paging_headers(response, page)
    return page.rows


@router.get("/by-doc-number/{doc_number}", response_model=dict[str, Any])
async def get_invoice_by_doc_number(
    doc_number: str,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get a specific invoice by DocNumber (e.g., "10044")."""
    try:
        invoice = await qbo.get_invoice_by_doc_number(company_id, doc_number)
        if not invoice:
            raise HTTPException(status_code=404, detail=f"Invoice with DocNumber '{doc_number}' not found")
        return invoice
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")


@router.delete("/{invoice_id}", response_model=dict[str, Any])
async def delete_invoice(
    invoice_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Delete a specific invoice by ID.

    200 once a re-read shows it gone. 404 when no such invoice exists, 400 when
    QuickBooks refuses. After a 500 or 503, re-read it before retrying.
    """
    return await run_qbo_write(
        qbo.delete_invoice(company_id, invoice_id), entity="invoice delete", has_body=False
    )


@router.post("/", response_model=dict[str, Any], status_code=201)
async def create_invoice(
    company_id: int = Query(..., description="QBO company ID"),
    invoice_data: dict[str, Any] = Body(..., description="Invoice data"),
    request_id: str | None = Depends(request_id_header),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Create an invoice. Only the fields given are sent to QuickBooks.

    `CustomerRef` and `Line` are required. Lines are `SalesItemLineDetail`
    (Amount, Description, SalesItemLineDetail: ItemRef required, Qty,
    UnitPrice, ServiceDate, ClassRef, TaxCodeRef) or `DescriptionOnly`
    (Description only). Header fields: TxnDate, DueDate, DocNumber (omit and
    QuickBooks numbers it), SalesTermRef, BillEmail, CustomerMemo,
    CustomField, PrivateNote, ClassRef, DepartmentRef, CurrencyRef,
    ExchangeRate, GlobalTaxCalculation, EmailStatus, AllowOnlineACHPayment,
    AllowOnlineCreditCardPayment. Any other key, `Id` and `SyncToken`
    included, is a 400 with nothing sent. Send `Request-Id` to make a retry
    safe: QuickBooks answers a repeated id with the first invoice.

    Example body:
    {
        "CustomerRef": {"value": "58"},
        "TxnDate": "2026-12-01",
        "DueDate": "2026-12-31",
        "SalesTermRef": {"value": "3"},
        "BillEmail": {"Address": "invoices@example.com"},
        "CustomField": [{"DefinitionId": "3", "StringValue": "PO-1234"}],
        "AllowOnlineACHPayment": true,
        "Line": [
            {
                "DetailType": "SalesItemLineDetail",
                "Amount": 12500.00,
                "Description": "Services for November",
                "SalesItemLineDetail": {
                    "ItemRef": {"value": "20"},
                    "Qty": 1,
                    "UnitPrice": 12500.00,
                    "ServiceDate": "2026-11-30"
                }
            }
        ]
    }
    """
    return await run_qbo_write(
        qbo.create_invoice(company_id, invoice_data, request_id=request_id),
        entity="invoice",
    )


_PATCHABLE_INVOICE_FIELDS = ("EmailStatus",)


@router.patch("/{invoice_id}", response_model=dict[str, Any])
async def patch_invoice(
    invoice_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    changes: dict[str, Any] = Body(..., description='e.g. {"EmailStatus": "EmailSent"}'),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Sparse-update an invoice. Today only `EmailStatus` is accepted.

    `EmailStatus` must be `NotSet`, `NeedToSend` or `EmailSent`. Mark an
    invoice sent after emailing it yourself. Returns the invoice unchanged if
    it already has that value. 409 on a SyncToken conflict (retry), 400 when
    QuickBooks refuses, 404 when no invoice has that id in this company.
    """
    unknown = sorted(set(changes) - set(_PATCHABLE_INVOICE_FIELDS))
    if unknown or not changes:
        raise HTTPException(
            status_code=400,
            detail=f"Only {list(_PATCHABLE_INVOICE_FIELDS)} can be patched; got {sorted(changes)}.",
        )
    value = changes["EmailStatus"]
    if value not in INVOICE_EMAIL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"EmailStatus must be one of {list(INVOICE_EMAIL_STATUSES)}.",
        )
    # has_body=False: only a checked value reaches the service, so a
    # KeyError/TypeError there is a malformed QBO response, a logged 500.
    return await run_qbo_write(
        qbo.set_invoice_email_status(company_id, invoice_id, value),
        entity="invoice",
        has_body=False,
    )


@router.get(
    "/{invoice_id}/pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def get_invoice_pdf(
    invoice_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> Response:
    """QuickBooks' PDF of an invoice, as application/pdf. 404 if no such invoice."""
    try:
        pdf = await qbo.get_invoice_pdf(company_id, invoice_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="invoice-{invoice_id}.pdf"'},
    )


@router.post("/{invoice_id}/void", response_model=dict[str, Any])
async def void_invoice(
    invoice_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Void an invoice. QuickBooks keeps it with every amount at zero.

    QuickBooks writes "Voided" into `PrivateNote`. Idempotent: an invoice
    already voided comes back 200 with `already_voided: true`. 404 when no
    invoice with that id exists in this company. A void QuickBooks refuses
    (an invoice with a payment applied, a closed period) is a 400 carrying
    its text.
    """
    return await run_qbo_write(
        qbo.void_invoice(company_id, invoice_id),
        entity="invoice void",
        # No request body: a KeyError/TypeError is our bug, a logged 500.
        has_body=False,
    )


@router.get("/{invoice_id}", response_model=dict[str, Any])
async def get_invoice(
    invoice_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get a specific invoice by internal QBO ID."""
    try:
        invoice = await qbo.get_invoice_by_id(company_id, invoice_id)
        if not invoice:
            raise HTTPException(status_code=404, detail="Invoice not found")
        return invoice
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")


@router.get("/trailing-12m/summary")
async def get_trailing_12m_summary(
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get trailing 12 months invoice summary with monthly totals.

    The aggregate is computed over every invoice in the window, not the first
    page of them. It used to read a single 1000-row page and report the sum of
    that page as `grand_total` — against a company invoicing past 1000 a year
    that is a wrong dollar figure served as a clean 200. `complete` states
    whether the walk reached the end of the result set.
    """
    end_date = utcnow()
    # Aware, like end_date. Both are echoed back as isoformat in the response,
    # so a naive start beside an aware end gives the caller two different
    # timestamp shapes for the two ends of one window.
    start_date = datetime(
        end_date.year - 1, end_date.month, 1, tzinfo=timezone.utc
    )

    # Only the fetch is caught, and it stays that way. Historically the
    # `except ValueError` here was the unknown-company signal answered with a
    # 404, so a TotalAmt QBO returned as something float() would not take was
    # also a ValueError and also became a 404 — "no such company" to anything
    # routing on the status code. Since #15 the service raises QboNotFound
    # instead and that clause is gone, so an aggregation failure would now
    # reach the catch-all as a 500, which is the honest answer. Keeping the
    # try narrow is still right: the walk reaches 20,000 invoices where it
    # used to stop at 1,000, so there are twenty times as many values to trip
    # over, and none of them should be able to colour the fetch's error.
    try:
        page = await qbo.get_all_invoices(
            company_id=company_id,
            start_date=start_date,
            end_date=end_date,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")

    # Aggregate by month
    monthly_totals: dict[str, dict[str, Any]] = {}
    for inv in page.rows:
        txn_date = inv.get("TxnDate", "")
        if txn_date:
            month_key = txn_date[:7]  # YYYY-MM
            if month_key not in monthly_totals:
                monthly_totals[month_key] = {"total": 0.0, "count": 0}
            monthly_totals[month_key]["total"] += float(inv.get("TotalAmt", 0))
            monthly_totals[month_key]["count"] += 1

    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "monthly_totals": dict(sorted(monthly_totals.items())),
        "grand_total": sum(m["total"] for m in monthly_totals.values()),
        "total_invoices": sum(m["count"] for m in monthly_totals.values()),
        # False when the page budget ran out before the result set did, so
        # a partial aggregate is never read as the whole year.
        "complete": not page.has_more,
        "invoices_in_window": page.total,
        "fetched_at": utcnow().isoformat(),
    }
