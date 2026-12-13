"""PATCH /api/customers/{id}: sparse customer update (PartnerConnect #906).

Every QuickBooks touch point is stubbed; nothing here reaches the network.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from quickbooks.exceptions import ObjectNotFoundException, QuickbooksException

from app.dependencies import verify_api_key
from app.exceptions import QboBadPayload
from app.routers import customers
from app.services import qbo_service as qbo_service_module
from app.services.qbo_service import QBOService, build_customer_patch

ADDR = {"Line1": "1 Main St", "City": "Austin", "CountrySubDivisionCode": "TX",
        "PostalCode": "78701", "Country": "US"}


def _service(monkeypatch, record):
    svc = QBOService.__new__(QBOService)
    svc.db = None
    svc._clients = {}
    client = SimpleNamespace(api_url="https://qbo.test/v3", company_id="r1")
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1", code="X"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: client)
    seen = {"ids": []}

    def _get(cls, entity_id, qb=None):
        seen["ids"].append(entity_id)
        if record is None:
            raise ObjectNotFoundException("not found", error_code=610)
        return record

    monkeypatch.setattr(qbo_service_module.Customer, "get", classmethod(_get), raising=True)
    return svc, client, seen


def _customer(**fields):
    c = qbo_service_module.Customer.from_json(
        {"Id": "58", "SyncToken": "3", "DisplayName": "Acme", "Active": True, **fields}
    )
    return c


# --- the body check ------------------------------------------------------------


def test_patch_keeps_only_what_the_caller_sent():
    body = {"DisplayName": "Acme Corp", "BillAddr": ADDR, "Active": False,
            "SalesTermRef": {"value": "3"}, "PrimaryEmailAddr": {"Address": "a@acme.com"}}
    assert build_customer_patch(body) == body


@pytest.mark.parametrize("body, needle", [
    ({}, "at least one"),
    ([], "at least one"),
    ({"CurrencyRef": {"value": "CAD"}}, "not accepted: CurrencyRef"),
    ({"ParentRef": {"value": "1"}}, "not accepted: ParentRef"),
    ({"Id": "58"}, "not accepted: Id"),
    ({"SyncToken": "3"}, "not accepted: SyncToken"),
    ({"Active": "false"}, "Active must be"),
    ({"DisplayName": 5}, "DisplayName must be a string"),
    ({"BillAddr": "1 Main"}, "BillAddr must be an object"),
    ({"BillAddr": {}}, "BillAddr must be an object"),
    ({"BillAddr": {"Street": "x"}}, "BillAddr fields not accepted: Street"),
    ({"BillAddr": {"City": 5}}, "BillAddr values must be strings"),
    ({"SalesTermRef": {"value": "3", "name": "Net 30"}}, "SalesTermRef fields not accepted: name"),
])
def test_patch_refuses_what_quickbooks_should_never_see(body, needle):
    with pytest.raises(QboBadPayload) as exc:
        build_customer_patch(body)
    assert exc.value.status_code == 400
    assert needle in exc.value.detail


# --- the service ---------------------------------------------------------------


def test_update_sends_a_sparse_body_with_only_the_changed_fields(monkeypatch):
    svc, client, seen = _service(monkeypatch, _customer())
    posts = []

    def _post(url, body, params=None, **kw):
        posts.append((url, json.loads(body), params))
        return {"Customer": {"Id": "58", "SyncToken": "4", "DisplayName": "Acme Corp", "BillAddr": ADDR}}

    client.post = _post
    result = asyncio.run(svc.update_customer(1, 58, {"DisplayName": "Acme Corp", "BillAddr": ADDR}))

    assert seen["ids"] == [58]
    assert posts == [(
        "https://qbo.test/v3/company/r1/customer",
        {"Id": "58", "SyncToken": "3", "sparse": True, "DisplayName": "Acme Corp", "BillAddr": ADDR},
        {"operation": "update"},
    )]
    assert result["DisplayName"] == "Acme Corp"


def test_update_already_holding_every_value_makes_no_write(monkeypatch):
    svc, client, _ = _service(monkeypatch, _customer(BillAddr={**ADDR, "Id": "9"}))
    client.post = lambda *a, **k: pytest.fail("wrote when nothing changed")
    result = asyncio.run(svc.update_customer(1, 58, {"DisplayName": "Acme", "BillAddr": ADDR}))
    assert result["DisplayName"] == "Acme"


def test_one_changed_address_line_is_a_write(monkeypatch):
    svc, client, _ = _service(monkeypatch, _customer(BillAddr=ADDR))
    posts = []
    client.post = lambda url, body, **k: posts.append(json.loads(body)) or {"Customer": {"Id": "58"}}
    asyncio.run(svc.update_customer(1, 58, {"BillAddr": {**ADDR, "PostalCode": "78702"}}))
    assert posts[0]["BillAddr"]["PostalCode"] == "78702"


def test_an_address_line_left_out_is_a_write_that_clears_it(monkeypatch):
    """A nested object replaces QuickBooks' copy whole, so dropping Line2 is a change."""
    svc, client, _ = _service(monkeypatch, _customer(BillAddr={**ADDR, "Line2": "Suite 5", "Id": "9"}))
    posts = []
    client.post = lambda url, body, **k: posts.append(json.loads(body)) or {"Customer": {"Id": "58"}}
    asyncio.run(svc.update_customer(1, 58, {"BillAddr": ADDR}))
    assert len(posts) == 1 and "Line2" not in posts[0]["BillAddr"]


def test_a_refused_body_costs_no_quickbooks_call(monkeypatch):
    svc, client, seen = _service(monkeypatch, _customer())
    client.post = lambda *a, **k: pytest.fail("wrote a refused body")
    with pytest.raises(QboBadPayload):
        asyncio.run(svc.update_customer(1, 58, {"CurrencyRef": {"value": "CAD"}}))
    assert seen["ids"] == []


def test_stale_sync_token_is_a_409(monkeypatch):
    svc, client, _ = _service(monkeypatch, _customer())

    def _post(*a, **k):
        raise QuickbooksException("Stale Object Error", error_code=5010, detail="stale")

    client.post = _post
    with pytest.raises(Exception) as exc:
        asyncio.run(svc.update_customer(1, 58, {"DisplayName": "Acme Corp"}))
    assert exc.value.status_code == 409


def test_missing_customer_is_a_404(monkeypatch):
    svc, client, _ = _service(monkeypatch, None)
    client.post = lambda *a, **k: pytest.fail("wrote for a missing record")
    with pytest.raises(Exception) as exc:
        asyncio.run(svc.update_customer(1, 58, {"DisplayName": "Acme Corp"}))
    assert exc.value.status_code == 404


# --- the route -----------------------------------------------------------------


def _client(fake):
    app = FastAPI()
    app.include_router(customers.router, prefix="/api")
    app.dependency_overrides[customers._get_service] = lambda: fake
    app.dependency_overrides[verify_api_key] = lambda: None
    return TestClient(app, raise_server_exceptions=False)


def test_patch_customer_route_passes_the_body_through():
    seen = {}

    async def _update(company_id, customer_id, changes):
        seen.update(company_id=company_id, customer_id=customer_id, changes=changes)
        return {"Id": "58", **changes}

    resp = _client(SimpleNamespace(update_customer=_update)).patch(
        "/api/customers/58?company_id=2", json={"DisplayName": "Acme Corp"}
    )
    assert resp.status_code == 200, resp.text
    assert seen == {"company_id": 2, "customer_id": 58, "changes": {"DisplayName": "Acme Corp"}}


def test_patch_customer_route_returns_the_400_detail():
    async def _update(company_id, customer_id, changes):
        build_customer_patch(changes)

    resp = _client(SimpleNamespace(update_customer=_update)).patch(
        "/api/customers/58?company_id=2", json={"CurrencyRef": {"value": "CAD"}}
    )
    assert resp.status_code == 400
    assert "CurrencyRef" in resp.json()["detail"]
