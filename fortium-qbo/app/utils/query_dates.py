"""Date query-parameter parsing for the read endpoints.

Declaring a query parameter as ``datetime`` looks right and behaves badly.
FastAPI will not coerce a bare ``2024-12-31`` into a ``datetime``, so the
handler receives ``None``, the downstream ``if start_date and end_date``
never fires, and the caller gets the whole unfiltered result set back with a
200. Nothing in the response says the window was discarded.

So routers declare their date params as ``str`` and run them through
``parse_date_param``. It takes a bare date or a full ISO 8601 timestamp
(including the ``...Z`` form that ``Date.prototype.toISOString`` emits) and
rejects everything else with a 422.

Call it *outside* the router's ``try`` block. Several handlers end in a bare
``except Exception`` that rewrites anything it catches into a 500, and
``HTTPException`` is an ``Exception`` — parsing inside the block would turn
this 422 into a "QBO API error" 500.
"""

from datetime import datetime, timedelta

from fastapi.exceptions import RequestValidationError

__all__ = [
    "CHANGED_SINCE_REFUSED_DESCRIPTION",
    "parse_date_param",
    "parse_timestamp_param",
    "refuse_changed_since",
]

CHANGED_SINCE_REFUSED_DESCRIPTION = (
    "Not supported on this endpoint: any value is a 422. Declared so that it "
    "is refused rather than silently ignored."
)


def parse_date_param(value: str | None, *, field: str) -> datetime | None:
    """Parse a date query parameter into a ``datetime``.

    Args:
        value: The raw query-string value, or None when the param was omitted.
        field: Parameter name, used in the error message.

    Returns:
        The parsed ``datetime``, or None when ``value`` is None.

    Raises:
        RequestValidationError: when the value is present but not a date.
            FastAPI renders it as a 422 in the same body shape a rejected
            ``datetime`` query param has always produced, so the error
            contract does not move underneath existing callers.
    """
    if value is None:
        return None

    text = value.strip()
    # datetime.fromisoformat only learned to read a trailing "Z" in 3.11;
    # normalising it here keeps the parse independent of the runtime version.
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"

    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise RequestValidationError(
            [
                {
                    "type": "date_parsing",
                    "loc": ("query", field),
                    "msg": (
                        "Input should be a valid date (YYYY-MM-DD) or ISO 8601 "
                        "timestamp (YYYY-MM-DDTHH:MM:SSZ)"
                    ),
                    "input": value,
                }
            ]
        ) from None


def parse_timestamp_param(value: str | None, *, field: str) -> datetime | None:
    """Parse an instant query parameter (``changed_since``, ``since``).

    ``MetaData.LastUpdatedTime`` is an instant, so the value must say which
    zone it is in: ``Z`` or ``+HH:MM`` / ``-HH:MM``. A value without one
    (a bare date included) is refused instead of being read as UTC or as the
    server's local time. Either guess would silently move the window by the
    caller's offset, and a sync would skip whatever was edited in that gap.

    Call it outside the router's ``try`` for the reason the module docstring
    gives.

    Returns:
        An aware ``datetime`` with the caller's offset kept as sent, or None
        when ``value`` is None.

    Raises:
        RequestValidationError: the value is not a timestamp, or carries no
            offset. Rendered as 422 in the same body shape as
            ``parse_date_param``.
    """
    if value is None:
        return None

    text = value.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = None

    offset = parsed.utcoffset() if parsed is not None else None
    # QuickBooks' literal carries +HH:MM, so an offset with seconds has no
    # rendering there.
    if offset is not None and not offset % timedelta(minutes=1):
        return parsed

    raise RequestValidationError(
        [
            {
                "type": "datetime_parsing",
                "loc": ("query", field),
                "msg": (
                    f"{field} must be an ISO 8601 timestamp with an explicit "
                    "offset, e.g. 2026-09-18T14:32:07Z or "
                    "2026-09-18T14:32:07-05:00; a value with no offset names "
                    "no instant"
                ),
                "input": value,
            }
        ]
    )


def refuse_changed_since(value: str | None, *, reason: str) -> None:
    """Answer 422 when ``changed_since`` reaches a route that cannot filter.

    FastAPI drops an undeclared query parameter without a word, so a route
    that ignored ``changed_since`` would hand back a full pull to a caller who
    asked for a delta (#33, AC-004-2). The route declares the parameter and
    calls this first, before any other check or QuickBooks call.
    """
    if value is None:
        return
    raise RequestValidationError(
        [
            {
                "type": "changed_since_unsupported",
                "loc": ("query", "changed_since"),
                "msg": f"changed_since is not supported on this endpoint: {reason}",
                "input": value,
            }
        ]
    )
