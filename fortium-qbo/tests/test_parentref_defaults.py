"""A ParentRef create must not carry the SDK's contradicting False flag (#115).

The SDK's Customer() starts with Job=False and Item() with SubItem=False, and
to_json() sends both. QuickBooks refuses a create that names a parent while
saying it is not a child:

- sub-customer: 400 code 2010, "Job must be true when ParentRef is supplied"
- sub-item: 400 code 6150, "ParentRef ... SubItem"

Both reproduced on sandbox company 5 on 2026-12-13. create_account had the
same defect with SubAccount and was fixed in #112.
"""

import asyncio
import json
from types import SimpleNamespace

from app.services import qbo_service as qbo_service_module
from app.services.qbo_service import QBOService


def _service(monkeypatch, cls):
    svc = QBOService.__new__(QBOService)
    svc.db = None
    svc._clients = {}
    monkeypatch.setattr(svc, "_get_company", lambda _cid: SimpleNamespace(realm_id="r1"))
    monkeypatch.setattr(svc, "_get_client", lambda _co: SimpleNamespace())
    captured = {}

    def _save(self, qb=None, **_kw):
        captured["json"] = json.loads(self.to_json())
        self.Id = "9999"
        return self

    monkeypatch.setattr(cls, "save", _save, raising=True)
    return svc, captured


# --- code 2010: sub-customer ---------------------------------------------------


def test_sub_customer_is_sent_as_a_job(monkeypatch):
    svc, sent = _service(monkeypatch, qbo_service_module.Customer)
    asyncio.run(svc.create_customer(5, {
        "DisplayName": "Acme:Project X", "ParentRef": {"value": "100000001"},
    }))
    assert sent["json"]["ParentRef"]["value"] == "100000001"
    assert sent["json"]["Job"] is True


def test_top_level_customer_sends_no_job_flag(monkeypatch):
    svc, sent = _service(monkeypatch, qbo_service_module.Customer)
    asyncio.run(svc.create_customer(5, {"DisplayName": "Acme"}))
    assert "Job" not in sent["json"]


# --- code 6150: sub-item -------------------------------------------------------


def test_sub_item_is_sent_as_a_sub_item(monkeypatch):
    svc, sent = _service(monkeypatch, qbo_service_module.Item)
    asyncio.run(svc.create_item(5, {
        "Name": "Consulting:Senior", "Type": "Service",
        "IncomeAccountRef": {"value": "37"}, "ParentRef": {"value": "21"},
    }))
    assert sent["json"]["ParentRef"]["value"] == "21"
    assert sent["json"]["SubItem"] is True


def test_top_level_item_sends_no_sub_item_flag(monkeypatch):
    svc, sent = _service(monkeypatch, qbo_service_module.Item)
    asyncio.run(svc.create_item(5, {
        "Name": "Consulting", "Type": "Service", "IncomeAccountRef": {"value": "37"},
    }))
    assert "SubItem" not in sent["json"]


def test_an_explicit_sub_item_flag_is_kept(monkeypatch):
    svc, sent = _service(monkeypatch, qbo_service_module.Item)
    asyncio.run(svc.create_item(5, {
        "Name": "Consulting", "Type": "Service", "IncomeAccountRef": {"value": "37"},
        "SubItem": False,
    }))
    assert sent["json"]["SubItem"] is False
