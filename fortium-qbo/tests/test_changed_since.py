"""`changed_since` on every paged list endpoint (#33, TRD-003).

A sync built on TxnDate misses an invoice dated 2014 and corrected
yesterday. `changed_since` filters on MetaData.LastUpdatedTime instead, on
all 30 paged routes, and keeps paging and counting the filtered set.

The parametrised lists are the paging suite's own (LIST_METHODS, ENDPOINTS),
so a route added there is covered here without a second list to forget.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.utils.paging import PagedResult
from tests.test_result_paging import (
    ACTIVE_LIST_IDS,
    ACTIVE_LIST_METHODS,
    ENDPOINT_IDS,
    ENDPOINTS,
    LIST_IDS,
    LIST_METHODS,
    TXN_LIST_IDS,
    TXN_LIST_METHODS,
    _client,
    _FakeEntity,
    _service,
)

_CST = timezone(timedelta(hours=-5))
T = datetime(2026, 9, 18, 14, 32, 7, tzinfo=_CST)
T_TEXT = "2026-09-18T14:32:07-05:00"
BOUND = f"MetaData.LastUpdatedTime >= '{T_TEXT}'"


# ---------------------------------------------------------------------------
# Service: the bound reaches QuickBooks, on the page and on the COUNT
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("attr,method", LIST_METHODS, ids=LIST_IDS)
def test_changed_since_reaches_the_page_and_the_count(monkeypatch, attr, method):
    entity = _FakeEntity(ledger_size=5000)
    svc = _service(monkeypatch, attr, entity)

    asyncio.run(getattr(svc, method)(company_id=1, offset=1000, changed_since=T))

    where = entity.queries[0]["where"]
    assert BOUND in where, where
    assert entity.count_calls == [where]


@pytest.mark.parametrize("attr,method", LIST_METHODS, ids=LIST_IDS)
def test_no_changed_since_adds_no_bound(monkeypatch, attr, method):
    entity = _FakeEntity(ledger_size=5000)
    svc = _service(monkeypatch, attr, entity)

    asyncio.run(getattr(svc, method)(company_id=1))

    assert "LastUpdatedTime" not in (entity.queries[0]["where"] or "")


@pytest.mark.parametrize("attr,method", ACTIVE_LIST_METHODS, ids=ACTIVE_LIST_IDS)
def test_changed_since_joins_the_active_filter(monkeypatch, attr, method):
    entity = _FakeEntity(ledger_size=10)
    svc = _service(monkeypatch, attr, entity)

    asyncio.run(getattr(svc, method)(company_id=1, changed_since=T))

    assert entity.queries[0]["where"] == f"Active = true AND {BOUND}"


@pytest.mark.parametrize("attr,method", TXN_LIST_METHODS, ids=TXN_LIST_IDS)
def test_txn_date_and_last_updated_stay_separate(monkeypatch, attr, method):
    """An invoice dated 2014 and edited today: the TxnDate window excludes
    it, the changed_since bound includes it. Each filter names its own field
    and neither replaces the other."""
    today = datetime(2026, 12, 8, tzinfo=timezone.utc)

    by_date = _FakeEntity(ledger_size=10)
    svc = _service(monkeypatch, attr, by_date)
    asyncio.run(getattr(svc, method)(company_id=1, start_date=today))
    assert by_date.queries[0]["where"] == "TxnDate >= '2026-12-08'"

    by_edit = _FakeEntity(ledger_size=10)
    svc = _service(monkeypatch, attr, by_edit)
    asyncio.run(getattr(svc, method)(company_id=1, changed_since=today))
    assert by_edit.queries[0]["where"] == (
        "MetaData.LastUpdatedTime >= '2026-12-08T00:00:00+00:00'"
    )

    both = _FakeEntity(ledger_size=10)
    svc = _service(monkeypatch, attr, both)
    asyncio.run(
        getattr(svc, method)(company_id=1, start_date=today, changed_since=T)
    )
    assert both.queries[0]["where"] == f"TxnDate >= '2026-12-08' AND {BOUND}"


def test_changed_since_joins_the_doc_number_filter(monkeypatch):
    entity = _FakeEntity(ledger_size=10)
    svc = _service(monkeypatch, "VendorCredit", entity)

    asyncio.run(
        svc.get_vendor_credits(company_id=1, doc_number="VC-1", changed_since=T)
    )

    assert entity.queries[0]["where"] == f"DocNumber = 'VC-1' AND {BOUND}"


def test_paging_counts_only_the_changed_set(monkeypatch):
    """1,500 rows changed since T: the first page says 1,500 and more."""
    entity = _FakeEntity(ledger_size=1500)
    svc = _service(monkeypatch, "Invoice", entity)

    page = asyncio.run(svc.get_invoices(company_id=1, changed_since=T))

    assert page.total == 1500
    assert page.has_more is True
    assert entity.count_calls == [BOUND]


# ---------------------------------------------------------------------------
# Endpoints: declared, parsed before any QuickBooks call, passed down
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module,path", ENDPOINTS, ids=ENDPOINT_IDS)
def test_changed_since_is_declared_and_reaches_the_service(module, path):
    client, service = _client(module, PagedResult())

    res = client.get(path, params={"company_id": 1, "changed_since": T_TEXT})

    assert res.status_code == 200, res.text
    passed = service.calls[-1][1]["changed_since"]
    assert passed == T and passed.utcoffset() == timedelta(hours=-5)

    names = {
        p["name"] for p in client.app.openapi()["paths"][path]["get"]["parameters"]
    }
    assert "changed_since" in names


@pytest.mark.parametrize("module,path", ENDPOINTS, ids=ENDPOINT_IDS)
def test_omitted_changed_since_passes_none(module, path):
    client, service = _client(module, PagedResult())

    res = client.get(path, params={"company_id": 1})

    assert res.status_code == 200, res.text
    assert service.calls[-1][1]["changed_since"] is None


@pytest.mark.parametrize("module,path", ENDPOINTS, ids=ENDPOINT_IDS)
def test_a_naive_changed_since_is_422_and_reaches_no_service(module, path):
    client, service = _client(module, PagedResult())

    res = client.get(
        path, params={"company_id": 1, "changed_since": "2026-09-18T14:32:07"}
    )

    assert res.status_code == 422, res.text
    (err,) = res.json()["detail"]
    assert err["loc"] == ["query", "changed_since"]
    assert "offset" in err["msg"]
    assert service.calls == []
