import json
from pathlib import Path

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq


def _setup_isolated_env(tmp_path: Path, monkeypatch):
    batches_dir = tmp_path / "batches"
    upload_dir = tmp_path / "uploads"
    groups_dir = tmp_path / "voucher_groups"
    drafts_dir = tmp_path / "accounting_drafts"
    prep_dir = tmp_path / "accounting_prep"
    ref_dir = tmp_path / "reference_datasets"
    for d in (batches_dir, upload_dir, groups_dir, drafts_dir, prep_dir, ref_dir):
        d.mkdir(parents=True, exist_ok=True)

    idx_path = tmp_path / "upload_index.json"
    idem_path = tmp_path / "idempotency_store.json"
    audit_path = tmp_path / "grouping_audit.jsonl"

    monkeypatch.setattr(app_mod, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(app_mod, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(app_mod, "VOUCHER_GROUPS_DIR", groups_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_DRAFTS_DIR", drafts_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(app_mod, "UPLOAD_INDEX_FILE", idx_path)
    monkeypatch.setattr(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path)
    monkeypatch.setattr(app_mod, "GROUPING_AUDIT_FILE", audit_path)

    monkeypatch.setattr(bq, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(bq, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(bq, "VOUCHER_GROUPS_DIR", groups_dir)
    monkeypatch.setattr(bq, "ACCOUNTING_DRAFTS_DIR", drafts_dir)
    monkeypatch.setattr(bq, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(bq, "UPLOAD_INDEX_FILE", idx_path)
    monkeypatch.setattr(bq, "IDEMPOTENCY_STORE_FILE", idem_path)
    monkeypatch.setattr(bq, "GROUPING_AUDIT_FILE", audit_path)
    bq._BATCHES.clear()

    return {
        "batches": batches_dir,
        "uploads": upload_dir,
        "groups": groups_dir,
        "drafts": drafts_dir,
        "prep": prep_dir,
        "ref": ref_dir,
        "index": idx_path,
        "idem": idem_path,
    }


def _create_batch(dirs: dict, bid: str, fid: str, vid: str, status: str = "completed"):
    bdir = dirs["batches"] / bid
    (bdir / "results").mkdir(parents=True, exist_ok=True)
    manifest = {
        "batch_id": bid,
        "status": status,
        "total_files": 1,
        "total_images": 1,
        "completed_count": 1 if status == "completed" else 0,
        "error_count": 0,
        "items": [
            {
                "index": 0,
                "file_id": fid,
                "voucher_id": vid,
                "filename": f"{fid}.pdf",
                "relative_path": f"{fid}.pdf",
                "page_count": 1,
                "status": "reviewed" if status == "completed" else "processing",
                "pages": [{"file_id": fid, "page_idx": 0, "page_url": f"/api/files/{fid}/page/0"}],
            }
        ],
    }
    (bdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (bdir / "results" / f"{vid}.json").write_text(
        json.dumps({"voucher_id": vid, "extracted": {"fields": [], "tables": []}}),
        encoding="utf-8",
    )
    (bdir / "grouping_summary.json").write_text(json.dumps({"report": {}}), encoding="utf-8")

    up = dirs["uploads"] / fid
    up.mkdir(parents=True, exist_ok=True)
    (up / "original.pdf").write_bytes(b"%PDF-1.4 test")
    (up / "page_0.jpg").write_bytes(b"jpg-bytes")

    (dirs["groups"] / f"{vid}.json").write_text(
        json.dumps({"voucher_id": vid, "status": "reviewed", "page_count": 1, "pages": [{"file_id": fid, "page_idx": 0}]}),
        encoding="utf-8",
    )
    (dirs["drafts"] / f"{bid}__{vid}.json").write_text(json.dumps({"voucher_type_override": "Purchase"}), encoding="utf-8")
    (dirs["prep"] / f"{bid}__{vid}.json").write_text(
        json.dumps({"batch_id": bid, "file_id": vid, "ready_for_tally": True, "voucher_uid": f"uid_{bid}_{vid}"}),
        encoding="utf-8",
    )


def test_delete_disposable_batch_cleans_all_related_and_preserves_other_batches(tmp_path, monkeypatch):
    dirs = _setup_isolated_env(tmp_path, monkeypatch)
    _create_batch(dirs, "b_disp0001", "f_disp0001", "v_disp0001", status="completed")
    _create_batch(dirs, "b_keep0002", "f_keep0002", "v_keep0002", status="completed")
    (dirs["ref"] / "source.pdf").write_bytes(b"ref-pdf")
    dirs["index"].write_text(
        json.dumps([{"file_id": "f_disp0001"}, {"file_id": "f_keep0002"}]),
        encoding="utf-8",
    )
    dirs["idem"].write_text(json.dumps({"vouchers": {"uid_other": {"state": "COMMITTED"}}}), encoding="utf-8")

    client = TestClient(app_mod.app)
    res = client.delete("/api/batches/b_disp0001")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "deleted"
    assert body["deleted"]["uploads"] == 1
    assert body["deleted"]["vouchers"] == 1
    assert body["deleted"]["accounting_drafts"] == 1
    assert body["deleted"]["accounting_prep"] == 1
    assert body["deleted"]["upload_index_entries"] == 1

    # Target batch artifacts removed
    assert not (dirs["batches"] / "b_disp0001").exists()
    assert not (dirs["uploads"] / "f_disp0001").exists()
    assert not (dirs["groups"] / "v_disp0001.json").exists()
    assert not (dirs["drafts"] / "b_disp0001__v_disp0001.json").exists()
    assert not (dirs["prep"] / "b_disp0001__v_disp0001.json").exists()

    # Unrelated batch, reference dataset, and idempotency store untouched
    assert (dirs["batches"] / "b_keep0002" / "manifest.json").exists()
    assert (dirs["uploads"] / "f_keep0002" / "page_0.jpg").exists()
    assert (dirs["groups"] / "v_keep0002.json").exists()
    assert (dirs["ref"] / "source.pdf").exists()
    assert json.loads(dirs["index"].read_text(encoding="utf-8")) == [{"file_id": "f_keep0002"}]
    assert json.loads(dirs["idem"].read_text(encoding="utf-8"))["vouchers"]["uid_other"]["state"] == "COMMITTED"

    # Dashboard metrics reflect only remaining batch
    dash = client.get("/api/dashboard").json()
    assert dash["metrics"]["total_uploaded_pages"] == 1
    assert dash["metrics"]["vouchers_ready_for_tally"] == 1
    assert [b["batch_id"] for b in dash["recent_batches"]] == ["b_keep0002"]


def test_delete_batch_blocks_running_and_committed_tally_batches(tmp_path, monkeypatch):
    dirs = _setup_isolated_env(tmp_path, monkeypatch)
    _create_batch(dirs, "b_run00001", "f_run00001", "v_run00001", status="running")
    _create_batch(dirs, "b_comm0002", "f_comm0002", "v_comm0002", status="completed")
    dirs["idem"].write_text(
        json.dumps({"vouchers": {"uid_b_comm0002_v_comm0002": {"state": "COMMITTED"}}}),
        encoding="utf-8",
    )

    client = TestClient(app_mod.app)
    r_run = client.delete("/api/batches/b_run00001")
    assert r_run.status_code == 409
    assert (dirs["batches"] / "b_run00001" / "manifest.json").exists()

    r_comm = client.delete("/api/batches/b_comm0002")
    assert r_comm.status_code == 409
    assert (dirs["batches"] / "b_comm0002" / "manifest.json").exists()
    assert json.loads(dirs["idem"].read_text(encoding="utf-8"))["vouchers"]["uid_b_comm0002_v_comm0002"]["state"] == "COMMITTED"


def test_delete_batch_handles_missing_files_gracefully(tmp_path, monkeypatch):
    dirs = _setup_isolated_env(tmp_path, monkeypatch)
    _create_batch(dirs, "b_miss0001", "f_miss0001", "v_miss0001", status="completed")
    # Remove upload & voucher files beforehand to simulate partial/missing state
    import shutil
    shutil.rmtree(dirs["uploads"] / "f_miss0001")
    (dirs["groups"] / "v_miss0001.json").unlink()

    client = TestClient(app_mod.app)
    res = client.delete("/api/batches/b_miss0001")
    assert res.status_code == 200
    assert not (dirs["batches"] / "b_miss0001").exists()


def test_fresh_environment_upload_without_existing_upload_index(tmp_path, monkeypatch):
    import io
    from PIL import Image

    dirs = _setup_isolated_env(tmp_path, monkeypatch)
    assert not dirs["index"].exists()

    buf = io.BytesIO()
    Image.new("RGB", (120, 80), color=(240, 240, 240)).save(buf, format="JPEG")
    jpg_bytes = buf.getvalue()

    client = TestClient(app_mod.app)
    res = client.post(
        "/api/files/upload-batch",
        files=[("files", ("fresh_invoice.jpg", jpg_bytes, "image/jpeg"))],
        data={"split_pdf": "true"},
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert len(payload["uploaded"]) == 1
    assert dirs["index"].exists()
    entries = json.loads(dirs["index"].read_text(encoding="utf-8"))
    assert len(entries) == 1
    assert entries[0]["status"] == "staged"


def test_verify_and_unlock_deleted_tally_voucher_enables_reimport_and_batch_delete(tmp_path, monkeypatch):
    dirs = _setup_isolated_env(tmp_path, monkeypatch)
    _create_batch(dirs, "b_unlk0001", "f_unlk0001", "v_unlk0001", status="completed")
    uid = "uid_b_unlk0001_v_unlk0001"
    prep_file = dirs["prep"] / "b_unlk0001__v_unlk0001.json"
    prep_file.write_text(
        json.dumps({
            "batch_id": "b_unlk0001",
            "file_id": "v_unlk0001",
            "company_name": "Voucher OCR Standard",
            "voucher_uid": uid,
            "voucher_type": "Purchase",
            "voucher_date": "20250401",
            "party_ledger": "Sundry Creditors",
            "ledger_entries": [
                {"ledger_name": "Purchases", "is_deemed_positive": "Yes", "amount": -1000.0},
                {"ledger_name": "Sundry Creditors", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
            ],
            "ready_for_tally": True,
            "tally_status": "COMMITTED",
        }),
        encoding="utf-8",
    )
    dirs["idem"].write_text(json.dumps({"vouchers": {uid: {"state": "COMMITTED"}}}), encoding="utf-8")
    monkeypatch.setattr(app_mod, "_get_tally_settings", lambda: {"company_name": "Voucher OCR Standard", "host": "localhost", "port": 9100})
    monkeypatch.setattr(app_mod, "load_tally_snapshot", lambda *_args, **_kwargs: {"company_name": "Voucher OCR Standard"})

    import xml.etree.ElementTree as ET
    # 1. While voucher STILL exists in Day Book, verify marks found and unlock is refused
    present_daybook_xml = (
        "<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER>"
        f"<VOUCHERNUMBER>1</VOUCHERNUMBER><REFERENCE>INV-1 | {uid}</REFERENCE>"
        "<DATE>20250401</DATE><VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME>"
        "</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
    )
    monkeypatch.setattr(app_mod, "post_tally_xml", lambda xml_p, url=None: {"ok": True, "root": ET.fromstring(present_daybook_xml)})
    client = TestClient(app_mod.app)

    rv_present = client.post("/api/tally/verify", json={"items": [{"batch_id": "b_unlk0001", "file_id": "v_unlk0001"}]})
    assert rv_present.status_code == 200
    assert rv_present.json()["verified"][0]["found_in_tally"] is True
    assert rv_present.json()["verified"][0]["deleted_in_tally"] is False

    ru_blocked = client.post("/api/tally/unlock-deleted", json={"items": [{"batch_id": "b_unlk0001", "file_id": "v_unlk0001"}]})
    assert ru_blocked.status_code == 200
    assert ru_blocked.json()["summary"]["blocked"] == 1
    assert ru_blocked.json()["results"][0]["action"] == "UNLOCK_BLOCKED_STILL_IN_TALLY"

    # 2. After deletion in Tally Day Book (empty Day Book), verify flags DELETED_IN_TALLY and unlock clears lock
    empty_daybook_xml = "<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"
    monkeypatch.setattr(app_mod, "post_tally_xml", lambda xml_p, url=None: {"ok": True, "root": ET.fromstring(empty_daybook_xml)})

    rv_deleted = client.post("/api/tally/verify", json={"items": [{"batch_id": "b_unlk0001", "file_id": "v_unlk0001"}]})
    assert rv_deleted.json()["verified"][0]["found_in_tally"] is False
    assert rv_deleted.json()["verified"][0]["deleted_in_tally"] is True

    q = client.get("/api/tally/queue").json()["items"]
    assert q[0]["import_state"] == "DELETED_IN_TALLY"

    ru_ok = client.post("/api/tally/unlock-deleted", json={"items": [{"batch_id": "b_unlk0001", "file_id": "v_unlk0001"}]})
    assert ru_ok.status_code == 200
    assert ru_ok.json()["summary"]["unlocked"] == 1
    assert uid not in json.loads(dirs["idem"].read_text(encoding="utf-8"))["vouchers"]
    assert len(json.loads(dirs["idem"].read_text(encoding="utf-8"))["unlock_audit"]) == 1

    # Batch deletion now succeeds cleanly
    del_res = client.delete("/api/batches/b_unlk0001")
    assert del_res.status_code == 200
    assert not (dirs["batches"] / "b_unlk0001").exists()
