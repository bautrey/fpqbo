"""Item endpoints."""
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
    prefix="/items",
    tags=["items"],
    dependencies=[Depends(verify_api_key)],
)


async def _get_service(db: Session = Depends(get_db)) -> QBOService:
    return get_qbo_service(db)


@router.get(
    "/",
    response_model=list[dict[str, Any]],
    responses={200: {"headers": PAGING_RESPONSE_HEADERS}},
)
async def list_items(
    response: Response,
    company_id: int = Query(..., description="QBO company ID"),
    active_only: bool | None = Query(
        None,
        description="Only active items. Default true; false when changed_since is set, so a record deactivated since then is returned",
    ),
    max_results: int = Query(
        QBO_MAX_PAGE_SIZE, ge=1, le=QBO_MAX_PAGE_SIZE,
        description=MAX_RESULTS_DESCRIPTION,
    ),
    offset: int = Query(0, ge=0, description=OFFSET_DESCRIPTION),
    changed_since: str | None = Query(None, description=CHANGED_SINCE_DESCRIPTION),
    qbo: QBOService = Depends(_get_service),
) -> list[dict[str, Any]]:
    """List one page of items.

    This is one page of a result set, not the whole set. Page with `offset`,
    and read `X-Has-More` / `X-Total-Count` to tell a partial answer from a
    whole one.
    """
    parsed_changed_since = parse_timestamp_param(changed_since, field="changed_since")
    try:
        page = await qbo.get_items(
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
async def create_item(
    company_id: int = Query(..., description="QBO company ID"),
    item_data: dict[str, Any] = Body(..., description="Item data"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Create an item (product/service) in QBO.

    Account Refs must point at accounts in the target company — a production
    account Id won't exist in the sandbox, so resolve the sandbox account Id
    (via GET /api/accounts/) before creating.

    A `ParentRef` should name an item of `"Type": "Category"`. Sandbox
    QuickBooks refused a Service parent with code 700 "Parent Reference
    Invalid ... Select a category.", which is returned as 400.

    Example body:
    {
        "Name": "Administrative and Technology Fee",
        "Type": "Service",
        "Description": "Administrative and Technology Fee",
        "IncomeAccountRef": {"value": "42", "name": "Administrative and Technology Fee"},
        "Taxable": false,
        "Active": true
    }
    """
    return await run_qbo_write(
        qbo.create_item(company_id, item_data), entity="item"
    )


@router.get("/{entity_id}", response_model=dict[str, Any])
async def get_item(
    entity_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get a specific item by ID."""
    try:
        result = await qbo.get_item_by_id(company_id, entity_id)
        if not result:
            raise HTTPException(status_code=404, detail="Item not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
