"""Department endpoints."""
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from app.database import get_db
from app.dependencies import verify_api_key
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
    prefix="/departments",
    tags=["departments"],
    dependencies=[Depends(verify_api_key)],
)


async def _get_service(db: Session = Depends(get_db)) -> QBOService:
    return get_qbo_service(db)


@router.get(
    "/",
    response_model=list[dict[str, Any]],
    responses={200: {"headers": PAGING_RESPONSE_HEADERS}},
)
async def list_departments(
    response: Response,
    company_id: int = Query(..., description="QBO company ID"),
    active_only: bool | None = Query(
        None,
        description="Only active departments. Default true; false when changed_since is set, so a record deactivated since then is returned",
    ),
    max_results: int = Query(
        QBO_MAX_PAGE_SIZE, ge=1, le=QBO_MAX_PAGE_SIZE,
        description=MAX_RESULTS_DESCRIPTION,
    ),
    offset: int = Query(0, ge=0, description=OFFSET_DESCRIPTION),
    changed_since: str | None = Query(None, description=CHANGED_SINCE_DESCRIPTION),
    qbo: QBOService = Depends(_get_service),
) -> list[dict[str, Any]]:
    """List one page of departments.

    This is one page of a result set, not the whole set. Page with `offset`,
    and read `X-Has-More` / `X-Total-Count` to tell a partial answer from a
    whole one.
    """
    parsed_changed_since = parse_timestamp_param(changed_since, field="changed_since")
    try:
        page = await qbo.get_departments(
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


@router.get("/{entity_id}", response_model=dict[str, Any])
async def get_department(
    entity_id: int,
    company_id: int = Query(..., description="QBO company ID"),
    qbo: QBOService = Depends(_get_service),
) -> dict[str, Any]:
    """Get a specific department by ID."""
    try:
        result = await qbo.get_department_by_id(company_id, entity_id)
        if not result:
            raise HTTPException(status_code=404, detail="Department not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
