from datetime import datetime, timezone
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient
import pytest

import app as app_mod
import engine.batch_queue as bq
from engine.accounting_prep import generate_voucher_xml_preview
from idempotency import submit_voucher_idempotent


def _snap():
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
            {"group_name": "Bank Accounts", "parent_group": "Current Assets"},
            {"group_name": "Cash-in-Hand", "parent_group": "Current Assets"},
            {"group_name": "Purchase Accounts", "parent_group": "Primary"},
            {"group_name": "Sales Accounts", "parent_group": "Primary"},
            {"group_name": "Indirect Expenses", "parent_group": "Primary"},
            {"group_name": "Indirect Incomes", "parent_group": "Primary"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities", "Primary"],
            "Sundry Debtors": ["Sundry Debtors", "Current Assets", "Primary"],
            "Bank Accounts": ["Bank Accounts", "Current Assets", "Primary"],
            "Cash-in-Hand": ["Cash-in-Hand", "Current Assets", "Primary"],
            "Purchase Accounts": ["Purchase Accounts", "Primary"],
            "Sales Accounts": ["Sales Accounts", "Primary"],
            "Indirect Expenses": ["Indirect Expenses", "Primary"],
            "Indirect Incomes": ["Indirect Incomes", "Primary"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities", "Primary"],
        },
        "ledgers": [
            {"ledger_name": "ARIES & CO <CHENNAI>", "parent_group": "Sundry Creditors", "gstin": "33AASFA2066J1ZC"},
            {"ledger_name": "Test Customer A", "parent_group": "Sundry Debtors", "gstin": ""},
            {"ledger_name": "Test Purchases", "parent_group": "Purchase Accounts", "gstin": ""},
            {"ledger_name": "Test Sales", "parent_group": "Sales Accounts", "gstin": ""},
            {"ledger_name": "Test Office Expenses", "parent_group": "Indirect Expenses", "gstin": ""},
            {"ledger_name": "Test Service Income", "parent_group": "Indirect Incomes", "gstin": ""},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes", "gstin": ""},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes", "gstin": ""},
            {"ledger_name": "Cash", "parent_group": "Cash-in-Hand", "gstin": ""},
            {"ledger_name": "Test Bank", "parent_group": "Bank Accounts", "gstin": ""},
        ],
        "voucher_types": [
            {"voucher_type_name": vt, "underlying_type": vt, "is_active": True}
            for vt in ("Purchase", "Sales", "Payment", "Receipt", "Contra", "Journal")
        ],
        "units": [],
        "stock_items": [],
    }


def _cfg():
    return {
        "host": "localhost",
        "port": 9100,
        "company_name": "Voucher OCR Demo",
        "mode": "Educational / Local",
        "client_company_name": "RLT Instrumentation Private Limited",
        "client_company_gstin": "33AACCR8740B1ZP",
    }


def test_xml_preview_supports_all_voucher_types_escaping_and_blocks_invalid():
    snap = _snap()
    cfg = _cfg()

    cases = [
        ("Purchase", "ARIES & CO <CHENNAI>", [
            {"ledger_name": "Test Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1200.00},
            {"ledger_name": "Input CGST @ 9%", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -108.00},
            {"ledger_name": "Input SGST @ 9%", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -108.00},
            {"ledger_name": "ARIES & CO <CHENNAI>", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1416.00},
        ]),
        ("Sales", "Test Customer A", [
            {"ledger_name": "Test Customer A", "is_deemed_positive": "Yes", "is_party_ledger": True, "amount": -500.00},
            {"ledger_name": "Test Sales", "is_deemed_positive": "No", "is_party_ledger": False, "amount": 500.00},
        ]),
        ("Payment", "ARIES & CO <CHENNAI>", [
            {"ledger_name": "ARIES & CO <CHENNAI>", "is_deemed_positive": "Yes", "is_party_ledger": True, "amount": -250.50},
            {"ledger_name": "Cash", "is_deemed_positive": "No", "is_party_ledger": False, "amount": 250.50},
        ]),
        ("Receipt", "Test Customer A", [
            {"ledger_name": "Test Bank", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -300.00},
            {"ledger_name": "Test Customer A", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 300.00},
        ]),
        ("Contra", "Cash", [
            {"ledger_name": "Test Bank", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.00},
            {"ledger_name": "Cash", "is_deemed_positive": "No", "is_party_ledger": False, "amount": 1000.00},
        ]),
        ("Journal", "ARIES & CO <CHENNAI>", [
            {"ledger_name": "Test Office Expenses", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -150.25},
            {"ledger_name": "ARIES & CO <CHENNAI>", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 150.25},
        ]),
    ]
    for vtype, party, entries in cases:
        prev = generate_voucher_xml_preview(
            company_name="Voucher OCR Demo",
            source_doc_id=f"b1__{vtype}",
            voucher_type=vtype,
            voucher_date="20250901",
            party_ledger=party,
            ledger_entries=entries,
            reference="REF & 01",
            narration="Test <XML> & precision",
            snapshot=snap,
            tally_cfg=cfg,
        )
        root = ET.fromstring(prev["xml"])
        vch = root.find(".//VOUCHER")
        assert vch is not None and vch.attrib["VCHTYPE"] == vtype
        assert prev["debit_total"] == prev["credit_total"]

    # Educational mode non-1/2/31 date surfaces warning
    prev_ed = generate_voucher_xml_preview(
        company_name="Voucher OCR Demo", source_doc_id="b1__ed",
        voucher_type="Payment", voucher_date="20250917", party_ledger="ARIES & CO <CHENNAI>",
        ledger_entries=cases[2][2], snapshot=snap, tally_cfg=cfg,
    )
    assert any("Educational Mode" in w for w in prev_ed["warnings"])

    # Invalid cases must raise ValueError
    with pytest.raises(ValueError, match="Unsupported or Unknown"):
        generate_voucher_xml_preview(
            company_name="Voucher OCR Demo", source_doc_id="x", voucher_type="Unknown",
            voucher_date="20250901", party_ledger="Cash", ledger_entries=cases[4][2], snapshot=snap,
        )
    with pytest.raises(ValueError, match="Invalid or missing voucher_date"):
        generate_voucher_xml_preview(
            company_name="Voucher OCR Demo", source_doc_id="x", voucher_type="Contra",
            voucher_date="20251399", party_ledger="Cash", ledger_entries=cases[4][2], snapshot=snap,
        )
    with pytest.raises(ValueError, match="must balance"):
        generate_voucher_xml_preview(
            company_name="Voucher OCR Demo", source_doc_id="x", voucher_type="Contra",
            voucher_date="20250901", party_ledger="Cash",
            ledger_entries=[
                {"ledger_name": "Test Bank", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                {"ledger_name": "Cash", "is_deemed_positive": "No", "is_party_ledger": False, "amount": 900.0},
            ],
            snapshot=snap,
        )
    with pytest.raises(ValueError, match="blank ledger name"):
        generate_voucher_xml_preview(
            company_name="Voucher OCR Demo", source_doc_id="x", voucher_type="Contra",
            voucher_date="20250901", party_ledger="Cash",
            ledger_entries=[
                {"ledger_name": "", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -100.0},
                {"ledger_name": "Cash", "is_deemed_positive": "No", "is_party_ledger": False, "amount": 100.0},
            ],
            snapshot=snap,
        )
    with pytest.raises(ValueError, match="incompatible"):
        generate_voucher_xml_preview(
            company_name="Voucher OCR Demo", source_doc_id="x", voucher_type="Purchase",
            voucher_date="20250901", party_ledger="Test Customer A",
            ledger_entries=[
                {"ledger_name": "Test Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -100.0},
                {"ledger_name": "Test Customer A", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 100.0},
            ],
            snapshot=snap,
        )


def test_confirm_import_timeout_recovery_and_daybook_verification(tmp_path, monkeypatch):
    b_dir = tmp_path / "batches"
    prep_dir = tmp_path / "prep"
    idem_path = tmp_path / "idem.json"
    snap_path = tmp_path / "snap.json"
    ap_path = tmp_path / "approved.json"
    tset_path = tmp_path / "tally_settings.json"
    aset_path = tmp_path / "app_settings.json"

    for d in (b_dir / "b_d00001" / "results", prep_dir):
        d.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(_snap()), encoding="utf-8")
    tset_path.write_text(json.dumps(_cfg()), encoding="utf-8")
    aset_path.write_text(json.dumps({"require_review_before_accounting": True}), encoding="utf-8")
    ap_path.write_text(json.dumps({"mappings": {}}), encoding="utf-8")

    (b_dir / "b_d00001" / "manifest.json").write_text(json.dumps({
        "batch_id": "b_d00001", "status": "completed", "total_files": 1, "total_images": 1,
        "items": [{"index": 0, "file_id": "v_d00001", "voucher_id": "v_d00001", "filename": "inv.jpg", "status": "reviewed"}],
    }), encoding="utf-8")
    (b_dir / "b_d00001" / "results" / "v_d00001.json").write_text(json.dumps({
        "voucher_id": "v_d00001",
        "extracted": {
            "document_type": "Tax Invoice",
            "fields": [
                {"section": "Header", "field_key": "supplier_name", "original_label": "Supplier Name", "raw_value": "ARIES & CO <CHENNAI>"},
                {"section": "Header", "field_key": "supplier_gstin", "original_label": "GSTIN", "raw_value": "33AASFA2066J1ZC"},
                {"section": "Customer", "field_key": "buyer_gstin", "original_label": "Buyer GSTIN", "raw_value": "33AACCR8740B1ZP"},
                {"section": "Header", "field_key": "invoice_date", "original_label": "Date", "raw_value": "2025-09-01"},
                {"section": "Summary", "field_key": "sub_total", "original_label": "Sub Total", "raw_value": "1200.00"},
                {"section": "Summary", "field_key": "bill_total", "original_label": "Bill Total", "raw_value": "1200.00"},
            ],
            "tables": [],
        },
    }), encoding="utf-8")

    bq._BATCHES.clear()
    monkeypatch.setattr(bq, "BATCHES_DIR", b_dir)
    monkeypatch.setattr(app_mod, "BATCHES_DIR", b_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path)
    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", ap_path)
    monkeypatch.setattr(app_mod, "TALLY_SETTINGS_FILE", tset_path)
    monkeypatch.setattr(app_mod, "APP_SETTINGS_FILE", aset_path)

    client = TestClient(app_mod.app)
    entries = [
        {"ledger_name": "Test Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1200.00},
        {"ledger_name": "ARIES & CO <CHENNAI>", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1200.00},
    ]

    # 1. XML preview does not create idempotency record
    r_prev = client.post("/api/accounting/xml-preview", json={
        "batch_id": "b_d00001", "file_id": "v_d00001", "voucher_type": "Purchase",
        "voucher_date": "20250901", "party_ledger": "ARIES & CO <CHENNAI>",
        "reference": "INV-1", "narration": "Test", "ledger_entries": entries,
    })
    assert r_prev.status_code == 200
    assert not idem_path.exists()

    # 2. Confirm stores approved_xml_sha256
    r_conf = client.post("/api/accounting/confirm", json={
        "batch_id": "b_d00001", "file_id": "v_d00001", "voucher_type": "Purchase",
        "voucher_date": "20250901", "party_ledger": "ARIES & CO <CHENNAI>",
        "reference": "INV-1", "narration": "Test", "ledger_entries": entries,
    })
    assert r_conf.status_code == 200, r_conf.text
    prep_file = prep_dir / "b_d00001__v_d00001.json"
    saved = json.loads(prep_file.read_text(encoding="utf-8"))
    assert saved["approved_xml_sha256"]
    uid = saved["voucher_uid"]

    # 3. Mock Tally:
    #    - Import 1 times out AFTER Tally actually created the voucher (Day Book on retry has it!)
    #    - Retry triggers recover_uncertain() -> RECOVERED_AS_COMMITTED without sending duplicate Create
    phase = {"step": 0}

    def _mock_tally(xml_p: str, url: str = "") -> dict:
        if "Filtered Vouchers By Date" in xml_p:
            if phase["step"] == 0:
                return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"), "error": None}
            v_xml = (
                f"<ENVELOPE><BODY><DATA><COLLECTION>"
                f"<VOUCHER REMOTEID='{uid}'><DATE>20250901</DATE><VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME>"
                f"<VOUCHERNUMBER>PUR-99</VOUCHERNUMBER><REFERENCE>INV-1 | {uid}</REFERENCE>"
                f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>Test Purchases</LEDGERNAME><AMOUNT>-1200.00</AMOUNT></ALLLEDGERENTRIES.LIST>"
                f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>ARIES &amp; CO &lt;CHENNAI&gt;</LEDGERNAME><AMOUNT>1200.00</AMOUNT></ALLLEDGERENTRIES.LIST>"
                f"</VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
            )
            return {"ok": True, "root": ET.fromstring(v_xml), "error": None}
        if phase["step"] == 0:
            phase["step"] = 1
            return {"ok": False, "error": "TimeoutException: timed out"}
        raise AssertionError("Duplicate Create XML must NOT be sent when Day Book already has the voucher!")

    monkeypatch.setattr(app_mod, "post_tally_xml", _mock_tally)

    # First import hits timeout -> UNCERTAIN_TIMEOUT
    r_imp1 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_d00001", "file_id": "v_d00001"}]}).json()
    assert r_imp1["results"][0]["state"] == "UNCERTAIN_TIMEOUT"

    # Retry runs recover_uncertain() -> finds it in Day Book -> RECOVERED_AS_COMMITTED (no duplicate Create)
    r_imp2 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_d00001", "file_id": "v_d00001"}]}).json()
    assert r_imp2["results"][0]["state"] == "COMMITTED"
    assert r_imp2["results"][0]["action"] == "RECOVERED_AS_COMMITTED"

    # Subsequent import attempt blocked as duplicate
    r_imp3 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_d00001", "file_id": "v_d00001"}]}).json()
    assert r_imp3["summary"]["duplicate_skipped"] == 1

    # Verification confirms UID & amount in Day Book
    r_ver = client.post("/api/tally/verify", json={"items": [{"batch_id": "b_d00001", "file_id": "v_d00001"}]}).json()
    assert r_ver["verified"][0]["found_in_tally"] is True
    assert r_ver["verified"][0]["matched_voucher_number"] == "PUR-99"

    # 4. Mutating approved proposal after confirmation blocks import (hash mismatch)
    saved["reference"] = "TAMPERED-REF"
    prep_file.write_text(json.dumps(saved), encoding="utf-8")
    r_tamper = client.post("/api/tally/import", json={"items": [{"batch_id": "b_d00001", "file_id": "v_d00001"}]}).json()
    assert r_tamper["results"][0]["state"] == "PRECHECK_FAILED"
    assert "hash mismatch" in r_tamper["results"][0]["error"]


def test_partial_success_and_rejection_distinguished(tmp_path):
    idem_path = tmp_path / "idem.json"
    entries = [
        {"ledger_name": "Test Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -100.00},
        {"ledger_name": "Cash", "is_deemed_positive": "No", "is_party_ledger": False, "amount": 100.00},
    ]

    def _mock_partial(xml_p: str) -> dict:
        if "Filtered Vouchers By Date" in xml_p:
            return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"), "error": None}
        return {"ok": True, "root": ET.fromstring("<RESPONSE><CREATED>1</CREATED><ERRORS>1</ERRORS></RESPONSE>"), "error": None}

    res = submit_voucher_idempotent(
        company_name="Voucher OCR Demo", source_doc_id="p1", date="20250901",
        voucher_type="Payment", party_ledger="Cash", narration="Partial",
        ledger_entries=entries, execute=True, store_path=idem_path, post_fn=_mock_partial,
    )
    assert res["action"] == "PARTIAL_SUCCESS" and res["state"] == "FAILED"
