"""
Regression tests for safe batch archival, restore, read-only history,
Day Book verification, import blocking, and idempotency preservation.
"""
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod


def _setup_committed_batch(tmp_path: Path, monkeypatch):
    batches_dir = tmp_path / "batches"
    prep_dir = tmp_path / "accounting_prep"
    drafts_dir = tmp_path / "accounting_drafts"
    uploads_dir = tmp_path / "uploads"
    groups_dir = tmp_path / "voucher_groups"
    audit_path = tmp_path / "grouping_audit.jsonl"
    idem_path = tmp_path / "idempotency_store.json"
    snap_path = tmp_path / "master_snapshot.json"
    approved_path = tmp_path / "approved_mappings.json"

    for d in (batches_dir, prep_dir, drafts_dir, uploads_dir, groups_dir):
        d.mkdir(parents=True, exist_ok=True)
    approved_path.write_text("{}", encoding="utf-8")
    snap_path.write_text(json.dumps({"company_name": "Voucher OCR Demo", "ledgers": [], "groups": [], "voucher_types": []}), encoding="utf-8")

    bid = "b_arch001"
    fid = "v_arch001"
    entries = [
        {"ledger_name": "Test Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
        {"ledger_name": "DEMO TEST SUPPLIER", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
    ]
    uid = app_mod.compute_voucher_uid(
        company_name="Voucher OCR Demo",
        source_doc_id=f"{bid}__{fid}",
        date="20260402",
        voucher_type="Purchase",
        ledger_entries=entries,
        reference="DEMO-ARCH-001",
    )
    b_path = batches_dir / bid
    (b_path / "results").mkdir(parents=True, exist_ok=True)
    (b_path / "manifest.json").write_text(
        json.dumps({
            "batch_id": bid,
            "status": "completed",
            "total_files": 1,
            "total_images": 1,
            "completed_count": 1,
            "error_count": 0,
            "started_at": "2026-12-18T08:00:00+00:00",
            "finished_at": "2026-12-18T08:00:05+00:00",
            "items": [{"index": 0, "file_id": fid, "voucher_id": fid, "filename": "demo.pdf", "page_count": 1, "status": "reviewed", "review_status": "reviewed"}],
        }),
        encoding="utf-8",
    )
    (b_path / "results" / f"{fid}.json").write_text(
        json.dumps({
            "file_id": fid,
            "voucher_id": fid,
            "extracted": {
                "document_type": "Tax Invoice",
                "fields": [{"original_label": "Total", "generated_key": "total_amount", "normalized_value": "1180.00"}],
                "tables": [],
            },
        }),
        encoding="utf-8",
    )
    prep_rec = {
        "batch_id": bid,
        "file_id": fid,
        "company_name": "Voucher OCR Demo",
        "voucher_uid": uid,
        "voucher_type": "Purchase",
        "voucher_date": "20260402",
        "party_ledger": "DEMO TEST SUPPLIER",
        "reference": "DEMO-ARCH-001",
        "narration": "Synthetic archived test",
        "ledger_entries": [
            {"ledger_name": "Test Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
            {"ledger_name": "DEMO TEST SUPPLIER", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
        ],
        "total_amount": 1000.0,
        "approved_xml": "<ENVELOPE><DATE>20260402</DATE></ENVELOPE>",
        "approved_xml_sha256": "abc123",
        "ready_for_tally": True,
        "last_import_state": "COMMITTED",
        "import_history": [{"timestamp": "2026-12-18T08:01:00+00:00", "action": "CREATED", "state": "COMMITTED", "voucher_uid": uid}],
        "verified_in_tally": True,
        "verified_at": "2026-12-18T08:01:05+00:00",
    }
    (prep_dir / f"{bid}__{fid}.json").write_text(json.dumps(prep_rec, indent=2), encoding="utf-8")
    idem_path.write_text(
        json.dumps({
            "vouchers": {
                uid: {
                    "voucher_uid": uid,
                    "state": "COMMITTED",
                    "import_summary": {"created": 1, "last_vch_id": "21"},
                }
            }
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(app_mod, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bq_mod, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_DRAFTS_DIR", drafts_dir)
    monkeypatch.setattr(app_mod, "UPLOAD_DIR", uploads_dir)
    monkeypatch.setattr(app_mod, "VOUCHER_GROUPS_DIR", groups_dir)
    monkeypatch.setattr(app_mod, "GROUPING_AUDIT_FILE", audit_path)
    monkeypatch.setattr(bq_mod, "GROUPING_AUDIT_FILE", audit_path)
    monkeypatch.setattr(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path)
    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", approved_path)
    monkeypatch.setattr(app_mod, "_get_tally_settings", lambda: {"company_name": "Voucher OCR Demo", "mode": "Educational / Local"})
    monkeypatch.setattr(app_mod, "_get_app_settings", lambda: {"require_review_before_accounting": False})

    return bid, fid, uid, batches_dir, prep_dir, idem_path, audit_path


def test_committed_batch_delete_blocked_archive_restore_and_idempotency(tmp_path, monkeypatch):
    bid, fid, uid, batches_dir, prep_dir, idem_path, audit_path = _setup_committed_batch(tmp_path, monkeypatch)
    client = TestClient(app_mod.app)

    # 1. Permanent deletion remains blocked (409)
    r_del = client.delete(f"/api/batches/{bid}")
    assert r_del.status_code == 409
    assert "COMMITTED" in r_del.json()["detail"]

    # 2. Archive succeeds and records audit trail
    r_arch = client.post(f"/api/batches/{bid}/archive", json={"actor": "accountant", "reason": "Cleanup after Tally import"})
    assert r_arch.status_code == 200
    assert r_arch.json()["archived"] is True

    # Active lists exclude archived batch; archived-only views include it
    assert client.get("/api/batches").json()["batches"] == []
    arch_list = client.get("/api/batches?archived_only=true").json()["batches"]
    assert len(arch_list) == 1 and arch_list[0]["batch_id"] == bid

    dash = client.get("/api/dashboard").json()
    assert dash["recent_batches"] == []
    assert len(dash["archived_batches"]) == 1 and dash["archived_batches"][0]["batch_id"] == bid
    assert dash["metrics"]["total_uploaded_pages"] == 0
    assert dash["metrics"]["identified_documents"] == 0
    assert dash["metrics"]["accounting_transactions"] == 0
    assert dash["metrics"]["vouchers_ready_for_tally"] == 0
    assert dash["metrics"]["successfully_imported_vouchers"] == 0

    assert client.get("/api/tally/queue").json()["items"] == []
    q_arch = client.get("/api/tally/queue?archived_only=true").json()["items"]
    assert len(q_arch) == 1
    assert q_arch[0]["voucher_uid"] == uid
    assert q_arch[0]["import_state"] == "COMMITTED"
    assert q_arch[0]["approved_xml_sha256"] == "abc123"
    assert q_arch[0]["verified_in_tally"] is True

    # 3. Accounting confirmation & new Tally import are blocked for archived batches
    r_conf = client.post("/api/accounting/confirm", json={
        "batch_id": bid, "file_id": fid, "voucher_type": "Purchase", "voucher_date": "20260402",
        "party_ledger": "DEMO TEST SUPPLIER", "ledger_entries": [],
    })
    assert r_conf.status_code == 409

    tally_calls = []
    def _mock_tally(xml_p: str, url: str = "") -> dict:
        tally_calls.append(xml_p)
        v_xml = (
            f"<ENVELOPE><BODY><DATA><COLLECTION>"
            f"<VOUCHER REMOTEID='r1'><DATE>20260402</DATE><VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME>"
            f"<VOUCHERNUMBER>2</VOUCHERNUMBER><REFERENCE>DEMO-ARCH-001 | {uid}</REFERENCE>"
            f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>Test Purchases</LEDGERNAME><AMOUNT>-1000.00</AMOUNT></ALLLEDGERENTRIES.LIST>"
            f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>DEMO TEST SUPPLIER</LEDGERNAME><AMOUNT>1000.00</AMOUNT></ALLLEDGERENTRIES.LIST>"
            f"</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
        )
        return {"ok": True, "root": ET.fromstring(v_xml), "error": None}

    monkeypatch.setattr(app_mod, "post_tally_xml", _mock_tally)
    r_imp_arch = client.post("/api/tally/import", json={"items": [{"batch_id": bid, "file_id": fid}]})
    assert r_imp_arch.status_code == 200
    assert r_imp_arch.json()["results"][0]["state"] == "PRECHECK_FAILED"
    assert "archived" in r_imp_arch.json()["results"][0]["error"].lower()
    assert len(tally_calls) == 0

    # 4. Day Book verification continues working for archived, already-committed vouchers
    r_ver = client.post("/api/tally/verify", json={"items": [{"batch_id": bid, "file_id": fid}]})
    assert r_ver.status_code == 200
    assert r_ver.json()["verified"][0]["found_in_tally"] is True
    assert r_ver.json()["verified"][0]["matched_voucher_number"] == "2"

    # 5. Restore returns batch to active lists without resetting COMMITTED or duplicate protection
    r_rest = client.post(f"/api/batches/{bid}/restore", json={"actor": "accountant", "reason": "Re-open for audit"})
    assert r_rest.status_code == 200
    assert r_rest.json()["archived"] is False
    assert len(client.get("/api/batches").json()["batches"]) == 1

    # Duplicate-import protection preserved after restore (skip hash mismatch check by clearing sha for idempotency check)
    prep_file = prep_dir / f"{bid}__{fid}.json"
    saved_prep = json.loads(prep_file.read_text(encoding="utf-8"))
    saved_prep.pop("approved_xml_sha256", None)
    prep_file.write_text(json.dumps(saved_prep), encoding="utf-8")

    # Also skip validate_confirm_submission ledger check by removing extracted so idempotency runs directly
    res_file = batches_dir / bid / "results" / f"{fid}.json"
    res_file.unlink()
    r_dup = client.post("/api/tally/import", json={"items": [{"batch_id": bid, "file_id": fid}]})
    assert r_dup.status_code == 200
    assert r_dup.json()["summary"]["duplicate_skipped"] == 1
    assert r_dup.json()["results"][0]["action"] == "BLOCKED_ALREADY_COMMITTED"

    # 6. Audit trail contains both archive_batch and restore_batch
    audit_lines = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    ops = [a["operation"] for a in audit_lines]
    assert "archive_batch" in ops and "restore_batch" in ops
    assert json.loads(idem_path.read_text(encoding="utf-8"))["vouchers"][uid]["state"] == "COMMITTED"
