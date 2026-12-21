from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

import app as app_mod
from engine.accounting_prep import create_tally_ledger, propose_missing_master


def _snap(extra_ledgers=None):
    return {
        "company_name": "Voucher OCR Demo",
        "company_gstin": "33AACCR8740B1ZP",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "groups": [
            {"group_name": "Primary", "parent_group": ""},
            {"group_name": "Current Liabilities", "parent_group": "Primary"},
            {"group_name": "Current Assets", "parent_group": "Primary"},
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Sundry Debtors", "parent_group": "Current Assets"},
            {"group_name": "Direct Expenses", "parent_group": "Primary"},
            {"group_name": "Indirect Expenses", "parent_group": "Primary"},
            {"group_name": "Purchase Accounts", "parent_group": "Primary"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities", "Primary"],
            "Sundry Debtors": ["Sundry Debtors", "Current Assets", "Primary"],
            "Direct Expenses": ["Direct Expenses", "Primary"],
            "Indirect Expenses": ["Indirect Expenses", "Primary"],
            "Purchase Accounts": ["Purchase Accounts", "Primary"],
        },
        "ledgers": list(extra_ledgers or []),
        "voucher_types": [{"voucher_type_name": "Purchase", "underlying_type": "Purchase", "is_active": True}],
        "units": [],
        "stock_items": [],
    }


def _cfg():
    return {"host": "localhost", "port": 9100, "company_name": "Voucher OCR Demo"}


def test_deterministic_parent_group_reason_and_cross_group_gstin_warning(tmp_path):
    snap = _snap(extra_ledgers=[
        {"ledger_name": "Sister Co Customer", "parent_group": "Sundry Debtors", "gstin": "33AASFA2066J1ZC"}
    ])
    pm = propose_missing_master(
        extracted_name="Sister Co Vendor",
        voucher_type="Purchase",
        role="party",
        snapshot=snap,
        gstin="33AASFA2066J1ZC",
    )
    assert pm["recommended_parent_group"] == "Sundry Creditors"
    assert "Deterministic rule" in pm["parent_group_reason"]

    snap_path = tmp_path / "snap.json"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")
    audit_path = tmp_path / "audit.jsonl"

    def _ok_post(_xml):
        return {"ok": True, "root": ET.fromstring("<RESPONSE><CREATED>1</CREATED></RESPONSE>"), "error": None}

    def _ok_sync(**_kw):
        s2 = _snap(extra_ledgers=[
            {"ledger_name": "Sister Co Customer", "parent_group": "Sundry Debtors", "gstin": "33AASFA2066J1ZC"},
            {"ledger_name": "Sister Co Vendor", "parent_group": "Sundry Creditors", "gstin": "33AASFA2066J1ZC"},
        ])
        snap_path.write_text(json.dumps(s2), encoding="utf-8")
        return {"ok": True, "snapshot": s2, "error": None}

    res = create_tally_ledger(
        snapshot=snap, tally_cfg=_cfg(),
        ledger_name="Sister Co Vendor", parent_group="Sundry Creditors",
        voucher_type="Purchase", role="party", gstin="33AASFA2066J1ZC",
        approved_by_user=True, snapshot_path=snap_path, audit_path=audit_path,
        post_fn=_ok_post, sync_fn=_ok_sync,
    )
    assert res["ok"] and res["verified_in_snapshot"]
    assert any("also uses GSTIN" in w for w in res["warnings"])


def test_timeout_recovery_and_concurrent_creation_prevent_duplicates(tmp_path):
    snap = _snap()
    snap_path = tmp_path / "snap.json"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")
    audit_path = tmp_path / "audit.jsonl"

    # Timeout after Tally actually created the ledger -> sync recovers it without duplicate retry
    def _timeout_post(_xml):
        return {"ok": False, "error": "TimeoutException: Request timed out after 5s"}

    def _sync_found(**_kw):
        s2 = _snap(extra_ledgers=[{"ledger_name": "Timeout Vendor", "parent_group": "Sundry Creditors", "gstin": ""}])
        snap_path.write_text(json.dumps(s2), encoding="utf-8")
        return {"ok": True, "snapshot": s2, "error": None}

    rec = create_tally_ledger(
        snapshot=snap, tally_cfg=_cfg(),
        ledger_name="Timeout Vendor", parent_group="Sundry Creditors",
        voucher_type="Purchase", role="party", approved_by_user=True,
        snapshot_path=snap_path, audit_path=audit_path,
        post_fn=_timeout_post, sync_fn=_sync_found,
    )
    assert rec["ok"] and rec["recovered_after_timeout"] and rec["verified_in_snapshot"]

    # Concurrent creation of the same ledger: one succeeds, second blocks as duplicate
    snap_path.write_text(json.dumps(_snap()), encoding="utf-8")
    post_calls = 0

    def _race_post(_xml):
        nonlocal post_calls
        post_calls += 1
        return {"ok": True, "root": ET.fromstring("<RESPONSE><CREATED>1</CREATED></RESPONSE>"), "error": None}

    def _race_sync(**_kw):
        s2 = _snap(extra_ledgers=[{"ledger_name": "Concurrent Vendor", "parent_group": "Sundry Creditors", "gstin": ""}])
        snap_path.write_text(json.dumps(s2), encoding="utf-8")
        return {"ok": True, "snapshot": s2, "error": None}

    def _call():
        try:
            return create_tally_ledger(
                snapshot=_snap(), tally_cfg=_cfg(),
                ledger_name="Concurrent Vendor", parent_group="Sundry Creditors",
                voucher_type="Purchase", role="party", approved_by_user=True,
                snapshot_path=snap_path, audit_path=audit_path,
                post_fn=_race_post, sync_fn=_race_sync,
            )
        except ValueError as exc:
            return {"error": str(exc)}

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _call(), range(2)))
    assert post_calls == 1
    assert sum(1 for r in results if r.get("ok")) == 1
    assert sum(1 for r in results if "Duplicate ledger prevented" in str(r.get("error", ""))) == 1


def test_accounting_batch_filter_and_client_settings_api(tmp_path, monkeypatch):
    b_dir = tmp_path / "batches"
    for bid, vid in [("b_one00001", "v_one00001"), ("b_two00002", "v_two00002")]:
        (b_dir / bid / "results").mkdir(parents=True, exist_ok=True)
        (b_dir / bid / "manifest.json").write_text(json.dumps({
            "batch_id": bid, "status": "completed", "total_files": 1, "total_images": 1,
            "items": [{"index": 0, "file_id": vid, "voucher_id": vid, "filename": f"{vid}.jpg", "status": "reviewed"}],
        }), encoding="utf-8")
        (b_dir / bid / "results" / f"{vid}.json").write_text(json.dumps({
            "voucher_id": vid, "extracted": {"document_type": "Tax Invoice", "fields": [], "tables": []},
        }), encoding="utf-8")

    tset = tmp_path / "tally_settings.json"
    tset.write_text(json.dumps({"host": "localhost", "port": 9100, "company_name": "Voucher OCR Demo", "mode": "Educational / Local"}), encoding="utf-8")
    import engine.batch_queue as bq
    bq._BATCHES.clear()
    monkeypatch.setattr(bq, "BATCHES_DIR", b_dir)
    monkeypatch.setattr(app_mod, "BATCHES_DIR", b_dir)
    monkeypatch.setattr(app_mod, "TALLY_SETTINGS_FILE", tset)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", tmp_path / "prep")
    (tmp_path / "prep").mkdir(exist_ok=True)

    client = TestClient(app_mod.app)
    r_b1 = client.get("/api/accounting/transactions?batch_id=b_one00001").json()
    assert r_b1["batch_id"] == "b_one00001"
    assert [t["file_id"] for t in r_b1["transactions"]] == ["v_one00001"]
    assert len(r_b1["available_batches"]) == 2

    r_b2 = client.get("/api/accounting/transactions?batch_id=b_two00002").json()
    assert r_b2["batch_id"] == "b_two00002"
    assert [t["file_id"] for t in r_b2["transactions"]] == ["v_two00002"]

    r_save = client.post("/api/settings/tally", json={
        "host": "localhost", "port": 9100, "company_name": "Voucher OCR Demo",
        "mode": "Educational / Local",
        "client_company_name": "Client Legal Pvt Ltd",
        "client_company_gstin": "33AACCR8740B1ZP",
    })
    assert r_save.status_code == 200
    r_get = client.get("/api/settings").json()
    assert r_get["tally"]["client_company_name"] == "Client Legal Pvt Ltd"
    assert r_get["tally"]["client_company_gstin"] == "33AACCR8740B1ZP"
