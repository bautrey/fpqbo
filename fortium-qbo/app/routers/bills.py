"""Bill endpoints using QBO SDK."""

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from quickbooks.exceptions import QuickbooksException, ValidationException
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import verify_api_key
from app.routers._qbo_write import run_qbo_write
from app.services.qbo_service import (
    QBO_THROTTLE_EXCEEDED,
    QBOService,
    get_qbo_service,
    qbo_refusal,
)
from app.utils.paging import (
    MAX_RESULTS_DESCRIPTION,
    CHANGED_SINCE_DESCRIPTION,
    OFFSET_DESCRIPTION,
    PAGING_RESPONSE_HEADERS,
    QBO_MAX_PAGE_SIZE,
    apply_paging_headers,
)
from app.utils.query_dates import parse_date_param, parse_timestamp_param

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/bills",
    tags=["bills"],
    dependencies=[Depends(verify_api_key)],
)


async def _get_service(db: Session = Depends(get_db)) -> QBOService:
    return get_qbo_service(db)


@router.get(
    "/",
    response_model=list[dict[str, Any]],
    responses={200: {"headers": PAGING_RESPONSE_HEADERS}},
)
async def list_bills(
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
    """List bills, optionally filtered by date range.

    The ledger holds far more bills than QuickBooks will return for a single
    query, so this is one page of a result set. Page with `offset`, and read
    `X-Has-More` / `X-Total-Count` to tell a partial answer from a whole one.
    """
    # Parsed before the try: the catch-all below would rewrite a 422 into a 500.
    parsed_start = parse_date_param(start_date, field="start_date")
    parsed_end = parse_date_param(end_date, field="end_date")
    parsed_changed_since = parse_timestamp_param(changed_since, field="changed_since")
    try:
        page = await qbo.get_bills(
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


@router.post("/", response_model=dict[str, Any], status_code=201)
async def create_bill(
    company_id: int = Query(..., description="QBO company ID"),
    bill_data: dict[str, Any] = Body(..., description="Bill data"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Create a bill in QBO.

    Example body:
    {
        "VendorRef": {"value": "123"},
        "TxnDate": "2026-04-30",
        "DueDate": "2026-05-30",
        "DocNumber": "INV-001-456-Doe",
        "PrivateNote": "Optional memo",
        "APAccountRef": {"value": "81"},
        "GlobalTaxCalculation": "TaxExcluded",
        "Line": [
            {
                "Amount": 1000.00,
                "Description": "Consulting services",
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": "60"},
                    "ClassRef": {"value": "5000000000000123456"},
                    "CustomerRef": {"value": "42"},
                    "TaxCodeRef": {"value": "5"}
                }
            }
        ]
    }

    `GlobalTaxCalculation` (TaxExcluded, TaxInclusive or NotApplicable) is
    passed to QuickBooks as given. A Canadian bill that carries a TaxCodeRef on
    each line sends TaxExcluded. Omitted, the field is not sent.
    """
    return await run_qbo_write(
        qbo.create_bill(company_id, bill_data), entity="bill"
    )


@router.post("/{bill_id}", response_model=dict[str, Any])
async def update_bill(
    bill_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    sparse_payload: dict[str, Any] = Body(
        ...,
        description="Sparse update fields (must include SyncToken). "
                    "Id and sparse:true are injected server-side.",
    ),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Sparse-update a bill in QBO.

    Performs a sparse update via QBO's
    ``POST /v3/company/{realm}/bill?operation=update`` endpoint. The server
    injects ``Id`` and ``sparse: true`` into the payload — the client only
    needs to supply ``SyncToken`` plus whichever fields it wants to change
    (``Line``, ``TxnDate``, ``DueDate``, ``PrivateNote``, etc).

    Returns the updated Bill object from QBO.

    Errors:
    - 409 when QBO reports a SyncToken mismatch (error code 5310)
    - 400 when QBO refuses the update
    - 503 for a throttle or an empty answer, 500 for a timeout, an unreadable
      answer and other QBO errors: re-read the bill before retrying
    """
    logger.info(f"Updating bill {bill_id} for company_id={company_id}")
    try:
        return await qbo.update_bill(company_id, bill_id, sparse_payload)
    except HTTPException:
        raise
    except ValidationException as e:
        if e.error_code == QBO_THROTTLE_EXCEEDED:
            raise qbo_refusal(e) from e  # 503, logged there
        # Mapped here rather than through qbo_refusal, so log it the same
        # way: code and message, never the detail.
        logger.warning(
            "QBO refused bill update: code %s: %s", e.error_code, e.message
        )
        if getattr(e, "error_code", 0) == 5310:
            raise HTTPException(
                status_code=409,
                detail=f"SyncToken mismatch: {e.message}. {e.detail}".strip(),
            )
        raise HTTPException(status_code=400, detail=str(e))
    except QuickbooksException as e:
        # Codes 5000-9999 arrive as the bare class. qbo_refusal answers and
        # logs those (code and message only); anything it does not map falls
        # to the catch-all's 500 as before.
        refusal = qbo_refusal(e)
        if refusal is None:
            logger.error("QBO write failed for bill: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail=f"QBO API error: {e}") from e
        if e.error_code == 5310:
            # 5310 is above 4999, so it lands here, not in the branch above;
            # it is the documented 409.
            raise HTTPException(
                status_code=409,
                detail=f"SyncToken mismatch: {e.message}. {e.detail}".strip(),
            ) from e
        raise refusal from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (KeyError, TypeError) as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid or missing field in bill payload: {e}",
        ) from e
    except Exception as e:
        logger.error("QBO write failed for bill: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}") from e


@router.delete("/{bill_id}", response_model=dict[str, Any])
async def delete_bill(
    bill_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Delete a specific bill by ID.

    200 once a re-read shows it gone. 404 when no such bill exists, 400 when
    QuickBooks refuses. After a 500 or 503, re-read it before retrying.
    """
    return await run_qbo_write(
        qbo.delete_bill(company_id, bill_id), entity="bill delete", has_body=False
    )


@router.get("/{bill_id}", response_model=dict[str, Any])
async def get_bill(
    bill_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get a specific bill by ID."""
    try:
        bill = await qbo.get_bill_by_id(company_id, bill_id)
        if not bill:
            raise HTTPException(status_code=404, detail="Bill not found")
        return bill
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
