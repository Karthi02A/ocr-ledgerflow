from datetime import datetime, timezone
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient
import pytest

import app as app_mod
from engine.accounting_prep import create_tally_ledger, prepare_accounting_proposal, resolve_gst_ledger
from engine.transaction_grouping import consolidate_transaction_pages
from ledger_mapper import map_ledger_name, save_approved_mapping


def _base_snapshot(extra_ledgers: list[dict] | None = None) -> dict:
    groups = [
        {"group_name": "Primary", "parent_group": ""},
        {"group_name": "Current Liabilities", "parent_group": "Primary"},
        {"group_name": "Current Assets", "parent_group": "Primary"},
        {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
        {"group_name": "Sundry Debtors", "parent_group": "Current Assets"},
        {"group_name": "Purchase Accounts", "parent_group": "Primary"},
        {"group_name": "Sales Accounts", "parent_group": "Primary"},
        {"group_name": "Indirect Expenses", "parent_group": "Primary"},
        {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
    ]
    group_ancestors = {
        "Sundry Creditors": ["Sundry Creditors", "Current Liabilities", "Primary"],
        "Sundry Debtors": ["Sundry Debtors", "Current Assets", "Primary"],
        "Purchase Accounts": ["Purchase Accounts", "Primary"],
        "Sales Accounts": ["Sales Accounts", "Primary"],
        "Indirect Expenses": ["Indirect Expenses", "Primary"],
        "Duties & Taxes": ["Duties & Taxes", "Current Liabilities", "Primary"],
    }
    ledgers = [
        {"ledger_name": "ALCHEME SALES PVT LTD", "parent_group": "Sundry Creditors", "gstin": "33AACCA3396G1ZU"},
        {"ledger_name": "Alpha Supplies Chennai", "parent_group": "Sundry Creditors", "gstin": ""},
        {"ledger_name": "Alpha Supplies Madurai", "parent_group": "Sundry Creditors", "gstin": ""},
        {"ledger_name": "Test Purchases", "parent_group": "Purchase Accounts", "gstin": ""},
        {"ledger_name": "Test Sales", "parent_group": "Sales Accounts", "gstin": ""},
        {"ledger_name": "Input CGST @ 2.5%", "parent_group": "Duties & Taxes", "gstin": ""},
        {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes", "gstin": ""},
        {"ledger_name": "Input SGST @ 2.5%", "parent_group": "Duties & Taxes", "gstin": ""},
        {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes", "gstin": ""},
        {"ledger_name": "Output IGST @ 18%", "parent_group": "Duties & Taxes", "gstin": ""},
    ]
    if extra_ledgers:
        ledgers.extend(extra_ledgers)
    return {
        "company_name": "Voucher OCR Demo",
        "company_gstin": "33AACCR8740B1ZP",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "groups": groups,
        "group_ancestors": group_ancestors,
        "ledgers": ledgers,
        "voucher_types": [
            {"voucher_type_name": "Purchase", "underlying_type": "Purchase", "is_active": True, "affects_stock": False},
            {"voucher_type_name": "Sales", "underlying_type": "Sales", "is_active": True, "affects_stock": False},
        ],
        "units": [],
        "stock_items": [],
    }


def _tally_cfg() -> dict:
    return {
        "host": "localhost",
        "port": 9100,
        "company_name": "Voucher OCR Demo",
        "client_company_name": "RLT Instrumentation Private Limited",
        "client_company_gstin": "33AACCR8740B1ZP",
    }


def test_existing_match_name_variation_and_ambiguous_candidates():
    snap = _base_snapshot()
    m_exact = map_ledger_name(extracted_name="ALCHEME SALES PVT LTD", snapshot=snap, voucher_type="Purchase", role="party")
    assert m_exact["match_status"] == "MATCHED"

    m_var = map_ledger_name(extracted_name="m/s alcheme sales pvt. ltd.", snapshot=snap, voucher_type="Purchase", role="party")
    assert m_var["match_status"] == "MATCHED"
    assert m_var["matched_ledger"] == "ALCHEME SALES PVT LTD"

    m_amb = map_ledger_name(extracted_name="Alpha Supplies Chenna", snapshot=snap, voucher_type="Purchase", role="party")
    assert m_amb["match_status"] in ("AMBIGUOUS", "FUZZY_REVIEW")
    # Two equally close candidates -> AMBIGUOUS
    snap_eq = _base_snapshot(extra_ledgers=[
        {"ledger_name": "Beta Traders North", "parent_group": "Sundry Creditors", "gstin": ""},
        {"ledger_name": "Beta Traders South", "parent_group": "Sundry Creditors", "gstin": ""},
    ])
    m_amb2 = map_ledger_name(extracted_name="Beta Traders East", snapshot=snap_eq, voucher_type="Purchase", role="party")
    assert m_amb2["match_status"] == "AMBIGUOUS"
    assert len(m_amb2["alternative_candidates"]) >= 2


def test_gst_ledger_resolution_rates_and_ambiguity():
    snap = _base_snapshot()
    c9 = resolve_gst_ledger(tax_type="CGST", rate_pct="9", voucher_type="Purchase", snapshot=snap)
    s9 = resolve_gst_ledger(tax_type="SGST", rate_pct="9", voucher_type="Purchase", snapshot=snap)
    c25 = resolve_gst_ledger(tax_type="CGST", rate_pct="2.5", voucher_type="Purchase", snapshot=snap)
    o18 = resolve_gst_ledger(tax_type="IGST", rate_pct="18", voucher_type="Sales", snapshot=snap)
    c_amb = resolve_gst_ledger(tax_type="CGST", rate_pct=None, voucher_type="Purchase", snapshot=snap)

    assert c9["match_status"] == "MATCHED" and c9["matched_ledger"] == "Input CGST @ 9%"
    assert s9["match_status"] == "MATCHED" and s9["matched_ledger"] == "Input SGST @ 9%"
    assert c25["match_status"] == "MATCHED" and c25["matched_ledger"] == "Input CGST @ 2.5%"
    assert o18["match_status"] == "MATCHED" and o18["matched_ledger"] == "Output IGST @ 18%"
    assert c_amb["match_status"] == "AMBIGUOUS"


def test_missing_ledger_proposal_parent_group_and_sales_vs_purchase():
    snap = _base_snapshot()
    sales_doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "field_key": "company_name", "original_label": "Company Name", "raw_value": "RLT Instrumentation Private Limited"},
            {"section": "Header", "field_key": "gstin", "original_label": "GSTIN", "raw_value": "33AACCR8740B1ZP"},
            {"section": "Customer", "field_key": "buyer_name", "original_label": "Buyer Name", "raw_value": "NEW CUSTOMER CO"},
            {"section": "Customer", "field_key": "buyer_gstin", "original_label": "Buyer GSTIN", "raw_value": "29AABCT1332L1ZA"},
            {"section": "Summary", "field_key": "sub_total", "original_label": "Sub Total", "raw_value": "1000.00"},
            {"section": "Summary", "field_key": "igst", "original_label": "IGST", "raw_value": "180.00"},
            {"section": "Summary", "field_key": "bill_total", "original_label": "Bill Total", "raw_value": "1180.00"},
            {"section": "Header", "field_key": "invoice_date", "original_label": "Date", "raw_value": "2025-09-17"},
        ],
        "tables": [],
    }
    prop = prepare_accounting_proposal(
        batch_id="b_s1",
        file_id="v_s1",
        doc=sales_doc,
        snapshot=snap,
        tally_cfg=_tally_cfg(),
        approved_mappings={},
    )
    assert prop["proposed_voucher_type"] == "Sales"
    missing = prop["proposed_missing_masters"]
    assert len(missing) == 1
    assert missing[0]["ledger_name"] == "NEW CUSTOMER CO"
    assert missing[0]["recommended_parent_group"] == "Sundry Debtors"
    assert missing[0]["state"] == "Karnataka"
    assert missing[0]["requires_user_approval"] is True


def test_duplicate_prevention_approval_gate_and_failed_creation(tmp_path):
    snap = _base_snapshot()
    audit_path = tmp_path / "master_audit.jsonl"
    snap_path = tmp_path / "snap.json"

    # Must require explicit user approval
    with pytest.raises(ValueError, match="Explicit user approval"):
        create_tally_ledger(
            snapshot=snap, tally_cfg=_tally_cfg(), ledger_name="NEW VENDOR",
            parent_group="Sundry Creditors", voucher_type="Purchase", role="party",
            approved_by_user=False, snapshot_path=snap_path, audit_path=audit_path,
        )

    # Duplicate normalized name prevented
    with pytest.raises(ValueError, match="Duplicate ledger prevented"):
        create_tally_ledger(
            snapshot=snap, tally_cfg=_tally_cfg(), ledger_name="alcheme sales pvt ltd",
            parent_group="Sundry Creditors", voucher_type="Purchase", role="party",
            approved_by_user=True, snapshot_path=snap_path, audit_path=audit_path,
        )

    # Duplicate GSTIN prevented
    with pytest.raises(ValueError, match="Duplicate GSTIN prevented"):
        create_tally_ledger(
            snapshot=snap, tally_cfg=_tally_cfg(), ledger_name="DIFFERENT NAME",
            parent_group="Sundry Creditors", voucher_type="Purchase", role="party",
            gstin="33AACCA3396G1ZU", approved_by_user=True, snapshot_path=snap_path, audit_path=audit_path,
        )

    # Incompatible parent group prevented
    with pytest.raises(ValueError, match="not compatible"):
        create_tally_ledger(
            snapshot=snap, tally_cfg=_tally_cfg(), ledger_name="NEW VENDOR",
            parent_group="Sundry Debtors", voucher_type="Purchase", role="party",
            approved_by_user=True, snapshot_path=snap_path, audit_path=audit_path,
        )

    # Failed Tally creation returns ok=False and logs failure
    fail_res = create_tally_ledger(
        snapshot=snap, tally_cfg=_tally_cfg(), ledger_name="NEW VENDOR",
        parent_group="Sundry Creditors", voucher_type="Purchase", role="party",
        approved_by_user=True, snapshot_path=snap_path, audit_path=audit_path,
        post_fn=lambda _xml: {"ok": False, "error": "Tally LINEERROR: Test failure"},
    )
    assert not fail_res["ok"] and not fail_res["created"] and not fail_res["verified_in_snapshot"]
    assert "LINEERROR" in fail_res["error"]


def test_aries_mocked_creation_sync_and_remapping(tmp_path, monkeypatch):
    p_consol = Path("tests/fixtures/aries_consolidated_sample.json")
    assert p_consol.exists(), "Saved consolidated Aries Industries OCR dataset must exist"
    raw_doc = json.loads(p_consol.read_text(encoding="utf-8"))
    consol = raw_doc.get("corrected_extracted") or raw_doc.get("extracted")
    snap = _base_snapshot()

    # Before creation: ARIES INDUSTRIES is UNMATCHED with proposed Sundry Creditors master
    prop_before = prepare_accounting_proposal(
        batch_id="b_2091da24", file_id="v_e6f7b17d", doc=consol,
        snapshot=snap, tally_cfg=_tally_cfg(), approved_mappings={},
    )
    assert prop_before["proposed_voucher_type"] == "Purchase"
    assert not prop_before["can_confirm"]
    assert len(prop_before["proposed_missing_masters"]) == 1
    pm = prop_before["proposed_missing_masters"][0]
    assert pm["ledger_name"] == "ARIES INDUSTRIES"
    assert pm["recommended_parent_group"] == "Sundry Creditors"
    assert pm["gstin"] == "33AASFA2066J1ZC"
    assert pm["state"] == "Tamil Nadu"

    # Mock Tally creation + sync_masters
    snap_path = tmp_path / "master_snapshot.json"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")
    audit_path = tmp_path / "master_audit.jsonl"

    def _mock_post(xml_payload: str) -> dict:
        assert "<LEDGER NAME=\"ARIES INDUSTRIES\" ACTION=\"Create\">" in xml_payload
        assert "<PARTYGSTIN>33AASFA2066J1ZC</PARTYGSTIN>" in xml_payload
        root = ET.fromstring("<RESPONSE><CREATED>1</CREATED></RESPONSE>")
        return {"ok": True, "root": root, "error": None}

    def _mock_sync(**_kw) -> dict:
        updated = _base_snapshot(extra_ledgers=[
            {"ledger_name": "ARIES INDUSTRIES", "parent_group": "Sundry Creditors", "gstin": "33AASFA2066J1ZC", "state": "Tamil Nadu"}
        ])
        snap_path.write_text(json.dumps(updated), encoding="utf-8")
        return {"ok": True, "snapshot": updated, "error": None}

    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "_get_tally_settings", lambda: _tally_cfg())
    monkeypatch.setattr(app_mod, "post_tally_xml", lambda xp, url="": _mock_post(xp))

    # Direct call with mocked sync verifies creation, sync, verification, and remapping
    c_res = create_tally_ledger(
        snapshot=snap, tally_cfg=_tally_cfg(),
        ledger_name=pm["ledger_name"], parent_group=pm["recommended_parent_group"],
        voucher_type="Purchase", role="party", gstin=pm["gstin"], state=pm["state"],
        approved_by_user=True, snapshot_path=snap_path, audit_path=audit_path,
        post_fn=_mock_post, sync_fn=_mock_sync,
    )
    assert c_res["ok"] and c_res["created"] and c_res["verified_in_snapshot"]

    # After ledger creation, confirmation remains blocked until governing date is confirmed
    prop_after = prepare_accounting_proposal(
        batch_id="b_2091da24", file_id="v_e6f7b17d", doc=consol,
        snapshot=c_res["snapshot"], tally_cfg=_tally_cfg(), approved_mappings={},
    )
    assert prop_after["can_confirm"] is False
    assert prop_after["date_conflict_requires_decision"] is True

    # Once governing date is confirmed, confirmation is permitted
    prop_after_date = prepare_accounting_proposal(
        batch_id="b_2091da24", file_id="v_e6f7b17d", doc=consol,
        snapshot=c_res["snapshot"], tally_cfg=_tally_cfg(), approved_mappings={},
        date_decision={"confirmed_date": "2025-09-17", "selected_role": "invoice_date"},
    )
    assert prop_after_date["can_confirm"] is True
    assert prop_after_date["blocking_errors"] == []
    assert prop_after_date["is_balanced"] is True
    assert prop_after_date["debit_total"] == 1416.0
    assert prop_after_date["credit_total"] == 1416.0


def test_approved_mapping_overwrite_protection(tmp_path):
    ap = tmp_path / "approved_mappings.json"
    save_approved_mapping(
        company_name="Voucher OCR Demo", extracted_name="Vendor X",
        target_ledger="Test Supplier A", role="party", approved_path=ap,
    )
    with pytest.raises(ValueError, match="Explicit overwrite approval"):
        save_approved_mapping(
            company_name="Voucher OCR Demo", extracted_name="Vendor X",
            target_ledger="ALCHEME SALES PVT LTD", role="party", approved_path=ap,
            allow_overwrite=False,
        )
    updated = save_approved_mapping(
        company_name="Voucher OCR Demo", extracted_name="Vendor X",
        target_ledger="ALCHEME SALES PVT LTD", role="party", approved_path=ap,
        allow_overwrite=True,
    )
    assert updated["previous_target_ledger"] == "Test Supplier A"


def test_create_ledger_api_endpoint(tmp_path, monkeypatch):
    snap = _base_snapshot()
    snap_path = tmp_path / "master_snapshot.json"
    snap_path.write_text(json.dumps(snap), encoding="utf-8")

    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "_get_tally_settings", lambda: _tally_cfg())
    monkeypatch.setattr(
        app_mod,
        "post_tally_xml",
        lambda _xp, url="": {"ok": True, "root": ET.fromstring("<RESPONSE><CREATED>1</CREATED></RESPONSE>"), "error": None},
    )

    import engine.accounting_prep as ap_mod
    def _mock_sync(**_kw):
        updated = _base_snapshot(extra_ledgers=[
            {"ledger_name": "API TEST SUPPLIER", "parent_group": "Sundry Creditors", "gstin": "33AASFA2066J1ZC", "state": "Tamil Nadu"}
        ])
        snap_path.write_text(json.dumps(updated), encoding="utf-8")
        return {"ok": True, "snapshot": updated, "error": None}
    monkeypatch.setattr(ap_mod, "sync_masters", _mock_sync)

    client = TestClient(app_mod.app)
    # Without approval -> 400
    r_no = client.post("/api/tally/create-ledger", json={
        "ledger_name": "API TEST SUPPLIER", "parent_group": "Sundry Creditors",
        "voucher_type": "Purchase", "role": "party", "gstin": "33AASFA2066J1ZC",
        "approved_by_user": False,
    })
    assert r_no.status_code == 400

    # With explicit approval -> 200 & verified
    r_ok = client.post("/api/tally/create-ledger", json={
        "ledger_name": "API TEST SUPPLIER", "parent_group": "Sundry Creditors",
        "voucher_type": "Purchase", "role": "party", "gstin": "33AASFA2066J1ZC",
        "approved_by_user": True,
    })
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["ok"] and body["created"] and body["verified_in_snapshot"]
    assert body["state"] == "Tamil Nadu"
