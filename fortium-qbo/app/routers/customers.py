"""Customer endpoints using QBO SDK."""

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import verify_api_key
from app.routers._qbo_write import run_qbo_write
from app.services.qbo_service import QBOService, get_qbo_service
from app.utils.paging import (
    MAX_RESULTS_DESCRIPTION,
    CHANGED_SINCE_DESCRIPTION,
    OFFSET_DESCRIPTION,
    PAGING_RESPONSE_HEADERS,
    QBO_MAX_PAGE_SIZE,
    apply_paging_headers,
)
from app.utils.query_dates import parse_timestamp_param

router = APIRouter(
    prefix="/customers",
    tags=["customers"],
    dependencies=[Depends(verify_api_key)],
)


async def _get_service(db: Session = Depends(get_db)) -> QBOService:
    return get_qbo_service(db)


@router.get(
    "/",
    response_model=list[dict[str, Any]],
    responses={200: {"headers": PAGING_RESPONSE_HEADERS}},
)
async def list_customers(
    response: Response,
    company_id: int = Query(..., description="QBO company ID"),
    active_only: bool | None = Query(
        None,
        description="Only return active customers. Default true; false when changed_since is set, so a record deactivated since then is returned",
    ),
    max_results: int = Query(
        QBO_MAX_PAGE_SIZE, ge=1, le=QBO_MAX_PAGE_SIZE,
        description=MAX_RESULTS_DESCRIPTION,
    ),
    offset: int = Query(0, ge=0, description=OFFSET_DESCRIPTION),
    changed_since: str | None = Query(None, description=CHANGED_SINCE_DESCRIPTION),
    qbo: QBOService = Depends(_get_service),
) -> list[dict[str, Any]]:
    """List one page of customers.

    This is one page of a result set, not the whole set. Page with `offset`,
    and read `X-Has-More` / `X-Total-Count` to tell a partial answer from a
    whole one.
    """
    parsed_changed_since = parse_timestamp_param(changed_since, field="changed_since")
    try:
        page = await qbo.get_customers(
            company_id=company_id,
            active_only=(
                active_only if active_only is not None else changed_since is None
            ),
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
async def create_customer(
    company_id: int = Query(..., description="QBO company ID"),
    customer_data: dict[str, Any] = Body(..., description="Customer data"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Create a customer in QBO.

    Example body:
    {
        "DisplayName": "Acme Corp",
        "CompanyName": "Acme Corporation",
        "GivenName": "John",
        "FamilyName": "Doe",
        "PrimaryEmailAddr": {"Address": "john@acme.com"},
        "PrimaryPhone": {"FreeFormNumber": "555-123-4567"},
        "BillAddr": {
            "Line1": "123 Main St",
            "City": "San Francisco",
            "CountrySubDivisionCode": "CA",
            "PostalCode": "94105",
            "Country": "US"
        },
        "SalesTermRef": {"value": "3"},
        "CurrencyRef": {"value": "USD", "name": "United States Dollar"},
        "Notes": "Important customer",
        "Taxable": true,
        "Active": true
    }
    """
    return await run_qbo_write(
        qbo.create_customer(company_id, customer_data), entity="customer"
    )


@router.patch("/{customer_id}", response_model=dict[str, Any])
async def patch_customer(
    customer_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    changes: dict[str, Any] = Body(..., description='e.g. {"DisplayName": "Acme Corp"}'),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Sparse-update a customer (PartnerConnect #906).

    Accepted: DisplayName, CompanyName, GivenName, MiddleName, FamilyName,
    Title, Suffix, Notes, PrintOnCheckName (strings), Active (boolean),
    PrimaryEmailAddr {Address}, PrimaryPhone and Mobile {FreeFormNumber},
    BillAddr and ShipAddr {Line1-5, City, CountrySubDivisionCode, PostalCode,
    Country}, SalesTermRef {value}. A nested object replaces QuickBooks' copy
    whole, so send every line of an address. Any other key is a 400, including
    CurrencyRef, which QuickBooks will not change once the customer has
    transactions.

    Returns the customer unchanged if it already holds every value. 409 on a
    SyncToken conflict (retry), 400 when QuickBooks refuses, 404 when no
    customer has that id in this company.
    """
    # has_body=False: build_customer_patch checks the body inside the service
    # and raises QboBadPayload itself, so a KeyError/TypeError past it is ours.
    return await run_qbo_write(
        qbo.update_customer(company_id, customer_id, changes),
        entity="customer",
        has_body=False,
    )


@router.get("/{customer_id}", response_model=dict[str, Any])
async def get_customer(
    customer_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get a specific customer by ID."""
    try:
        customer = await qbo.get_customer_by_id(company_id, customer_id)
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found")
        return customer
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
