"""`GET /api/changes`: what QuickBooks recorded as changed or deleted (#33)."""

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import verify_api_key
from app.services.qbo_service import (
    CDC_DEFAULT_ENTITIES,
    CDC_SUPPORTED_ENTITIES,
    QBOService,
    get_qbo_service,
)
from app.utils.clock import utcnow
from app.utils.query_dates import (
    CHANGED_SINCE_REFUSED_DESCRIPTION,
    parse_timestamp_param,
    refuse_changed_since,
)

router = APIRouter(
    prefix="/changes",
    tags=["changes"],
    dependencies=[Depends(verify_api_key)],
)

WATERMARK_HEADER = "X-Changes-Watermark"

# Subtracted from the request's start before it becomes the watermark. It
# covers clock skew between this server and Intuit, which nothing measures, so
# rows edited near the watermark come back on the next call by design.
WATERMARK_OVERLAP = timedelta(seconds=120)

# How far back QuickBooks' change feed reaches. Measured on sandbox 5 on
# 2026-12-11: a `since` 31 or 35 days back got a 200 with exactly the rows of
# a 30-day request, so QuickBooks clips the window instead of refusing it, and
# a caller would never learn it had missed days 31 and older. The hour
# off the edge covers the time between this check and QuickBooks reading the
# request, plus clock skew: a `since` right at 30 days would already be past
# the edge when QuickBooks evaluates it and come back clipped.
CDC_LOOKBACK = timedelta(days=30) - timedelta(minutes=60)

REBUILD_ADVICE = (
    "Rebuild instead: note the time less "
    f"{int(WATERMARK_OVERLAP.total_seconds())} seconds (the same clock-skew "
    "overlap as the watermark); re-read every list endpoint in full with "
    "active_only=false, so inactive records are kept, and REPLACE the mirror "
    "(a record missing from the full read was deleted; upserting would keep "
    "it); then call this endpoint with `since` set to the noted time. If it "
    "reports a deletion for an entity, re-read that entity's list in full "
    "once more: a deletion during an offset-paged read shifts later rows and "
    "can skip one."
)

SINCE_DESCRIPTION = (
    "Return records QuickBooks changed or deleted at or after this instant. "
    "ISO 8601 with an explicit offset, e.g. 2026-09-18T14:32:07Z; a value "
    "without one is a 422. Within an hour of 30 days ago or older is a 422: "
    "QuickBooks keeps 30 days of changes. " + REBUILD_ADVICE + " "
    "Otherwise pass the previous response's X-Changes-Watermark."
)

ENTITIES_DESCRIPTION = (
    "Comma-separated entity names, e.g. Invoice,Bill. Default: "
    + ",".join(CDC_DEFAULT_ENTITIES)
    + ". An unknown name is a 422."
)


async def _get_service(db: Session = Depends(get_db)) -> QBOService:
    return get_qbo_service(db)


def _parse_entities(value: str | None) -> list[str] | None:
    """Split `entities`, refusing any name CDC does not accept."""
    if value is None:
        return None
    names = list(dict.fromkeys(n.strip() for n in value.split(",")))
    unknown = [n for n in names if n not in CDC_SUPPORTED_ENTITIES]
    if unknown:
        raise RequestValidationError(
            [
                {
                    "type": "entities_unsupported",
                    "loc": ("query", "entities"),
                    "msg": (
                        f"not a change-tracked entity: {', '.join(map(repr, unknown))}. "
                        f"Accepted: {', '.join(sorted(CDC_SUPPORTED_ENTITIES))}"
                    ),
                    "input": value,
                }
            ]
        )
    return names


@router.get(
    "",
    response_model=list[dict[str, Any]],
    responses={
        200: {
            "headers": {
                WATERMARK_HEADER: {
                    "description": (
                        "Send as `since` on the next call. It is taken "
                        f"{int(WATERMARK_OVERLAP.total_seconds())} seconds before "
                        "this request started, so rows edited near it arrive "
                        "again: upsert by entity and id, never append."
                    ),
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
async def list_changes(
    response: Response,
    company_id: int = Query(..., description="QBO company ID"),
    since: str = Query(..., description=SINCE_DESCRIPTION),
    entities: str | None = Query(None, description=ENTITIES_DESCRIPTION),
    changed_since: str | None = Query(
        None, description=CHANGED_SINCE_REFUSED_DESCRIPTION
    ),
    qbo: QBOService = Depends(_get_service),
) -> list[dict[str, Any]]:
    """Records QuickBooks changed or deleted since `since`, one row each.

    Each row is `{"entity", "id", "deleted", "record"}`. Deletions appear
    here and nowhere else. QuickBooks keeps 30 days of changes and answers an
    older `since` with the last 30 days only, so this route refuses one with
    a 422 before asking. 503 when the answer reaches QuickBooks' 1,000-object limit, counted
    across every entity asked for.
    """
    request_start = utcnow()
    refuse_changed_since(
        changed_since,
        reason="this endpoint takes `since`; send the instant there",
    )
    parsed_since = parse_timestamp_param(since, field="since")
    if parsed_since < request_start - CDC_LOOKBACK:
        raise RequestValidationError(
            [
                {
                    "type": "since_out_of_window",
                    "loc": ("query", "since"),
                    "msg": (
                        "at or near 30 days ago. QuickBooks keeps 30 days of "
                        "changes and would answer with only those, silently "
                        "dropping the rest. " + REBUILD_ADVICE
                    ),
                    "input": since,
                }
            ]
        )
    names = _parse_entities(entities)
    try:
        rows = await qbo.get_changes(
            company_id=company_id, since=parsed_since, entities=names
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QBO API error: {e}")
    watermark = request_start - WATERMARK_OVERLAP
    response.headers[WATERMARK_HEADER] = watermark.strftime("%Y-%m-%dT%H:%M:%SZ")
    return rows
