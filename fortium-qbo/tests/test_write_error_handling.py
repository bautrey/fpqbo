"""Tests for the shared QBO write error-handling helper (``run_qbo_write``).

Issue #6: write endpoints must distinguish client (4xx) from server (5xx)
errors and log the 5xx path. These exercise the helper directly with tiny
coroutines — fast, no network — asserting the exception -> status-code mapping
and that genuine 500s are logged at error level.
"""

import asyncio
import logging

import pytest
from fastapi import HTTPException

from app.routers._qbo_write import run_qbo_write


def _run(coro):
    return asyncio.run(coro)


async def _raise(exc):
    raise exc


async def _return(value):
    return value


def test_value_error_maps_to_400():
    with pytest.raises(HTTPException) as exc:
        _run(run_qbo_write(_raise(ValueError("company not found")), entity="customer"))
    assert exc.value.status_code == 400
    assert exc.value.detail == "company not found"


def test_key_error_maps_to_400_not_500():
    with pytest.raises(HTTPException) as exc:
        _run(run_qbo_write(_raise(KeyError("value")), entity="bill"))
    assert exc.value.status_code == 400
    assert "bill" in exc.value.detail


def test_type_error_maps_to_400():
    with pytest.raises(HTTPException) as exc:
        _run(
            run_qbo_write(
                _raise(TypeError("'NoneType' object is not subscriptable")),
                entity="journal entry",
            )
        )
    assert exc.value.status_code == 400
    assert "journal entry" in exc.value.detail


def test_generic_exception_maps_to_500_and_logs(caplog):
    with caplog.at_level(logging.ERROR, logger="app.routers._qbo_write"):
        with pytest.raises(HTTPException) as exc:
            _run(
                run_qbo_write(_raise(Exception("QBO down")), entity="vendor")
            )
    assert exc.value.status_code == 500
    assert exc.value.detail == "QBO API error: QBO down"
    # A genuine 500 must leave a server-side breadcrumb.
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert error_records, "generic exception did not log at ERROR level"
    assert "vendor" in error_records[0].getMessage()


def test_quickbooks_refusal_is_logged_with_its_code(caplog):
    """A refusal QuickBooks sends back as a 4xx leaves a WARNING with its code.

    Talent's first account create got a 400 whose QuickBooks text neither
    side kept, so the cause had to be guessed.
    """
    from quickbooks.exceptions import ValidationException

    refusal = ValidationException("Required param missing", error_code=2020)
    with caplog.at_level(logging.WARNING, logger="app.services.qbo_service"):
        with pytest.raises(HTTPException) as exc:
            _run(run_qbo_write(_raise(refusal), entity="account"))
    assert 400 <= exc.value.status_code < 500
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert [m for m in warnings if "2020" in m] and len(warnings) == 1, warnings


def test_refusal_mapped_inside_the_service_is_logged_too(caplog):
    """Activation, CDC and other service paths map refusals themselves.

    They call qbo_refusal directly and hand run_qbo_write an HTTPException,
    so the log has to come from qbo_refusal, not from the router helper.
    """
    from quickbooks.exceptions import QuickbooksException

    from app.services.qbo_service import qbo_refusal

    fault = QuickbooksException(
        "Object is in use", error_code=6000, detail="Name: Balisteri, Peter - Capital"
    )
    with caplog.at_level(logging.WARNING, logger="app.services.qbo_service"):
        mapped = qbo_refusal(fault)
    assert mapped is not None and mapped.status_code == 400
    lines = [r.getMessage() for r in caplog.records]
    assert any("6000" in m and "Object is in use" in m for m in lines), lines
    # The detail can carry submitted values; it stays out of the log.
    assert not any("Balisteri" in m for m in lines), lines


def test_create_refusal_is_logged_once(caplog):
    """_save_new checks for a refusal before run_qbo_write maps it: one line, not two."""
    from quickbooks.exceptions import QuickbooksException

    from app.services.qbo_service import _save_new

    def _save():
        raise QuickbooksException("Duplicate Name Exists Error", error_code=6240)

    with caplog.at_level(logging.WARNING, logger="app.services.qbo_service"):
        with pytest.raises(HTTPException):
            _run(run_qbo_write(_save_new(_save, "Account"), entity="account"))
    assert len([r for r in caplog.records if "6240" in r.getMessage()]) == 1


def test_success_returns_value_unchanged():
    result = _run(run_qbo_write(_return({"Id": "42"}), entity="account"))
    assert result == {"Id": "42"}


def test_httpexception_passes_through_unchanged():
    """A specific HTTP error from the wrapped coroutine must NOT become a 500.

    HTTPException subclasses Exception, so without an explicit re-raise the
    catch-all would mask a 404/409 as a 500 "QBO API error".
    """
    original = HTTPException(status_code=404, detail="JournalEntry 999 not found")
    with pytest.raises(HTTPException) as exc:
        _run(run_qbo_write(_raise(original), entity="journal entry"))
    assert exc.value is original
    assert exc.value.status_code == 404
    assert exc.value.detail == "JournalEntry 999 not found"
