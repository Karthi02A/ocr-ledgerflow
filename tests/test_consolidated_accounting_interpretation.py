"""
Regression tests for consolidated voucher accounting interpretation:
- Seller/GSTIN & Buyer/GSTIN association across primary invoice vs supporting checklist
- Semantic date preservation & governing date selection
- Unknown direction when client identity is unconfigured (no arbitrary income_or_sales mapping)
- Purchase direction & Dr/Cr accounting roles when client matches buyer
- GST validation distinguishing missing company config vs missing GST evidence vs conflicting GST evidence
- Blocking XML approval when mandatory mappings remain unresolved
"""
import json
from pathlib import Path

import pytest

from engine.accounting import interpret_and_validate_accounting
from engine.accounting_prep import (
    generate_voucher_xml_preview,
    prepare_accounting_proposal,
    validate_gst_treatment,
)

ROOT = Path(__file__).resolve().parent.parent
ARIES_DOC_PATH = ROOT / "tests" / "fixtures" / "aries_consolidated_sample.json"
SNAPSHOT_PATH = ROOT / "tally_integration_poc" / "output" / "master_snapshot.json"
REF_PAGES_DIR = ROOT / "data" / "reference_datasets" / "vouchers_11_20" / "pages"


def _load_aries_extracted() -> dict:
    raw = json.loads(ARIES_DOC_PATH.read_text(encoding="utf-8"))
    return raw.get("corrected_extracted") or raw.get("extracted")


def _load_snapshot() -> dict:
    from datetime import datetime, timezone
    return {
        "company_name": "Voucher OCR Demo",
        "company_gstin": "",
        "starting_from": "20250401",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "groups": [
            {"group_name": "Primary", "parent_group": ""},
            {"group_name": "Current Liabilities", "parent_group": "Primary"},
            {"group_name": "Current Assets", "parent_group": "Primary"},
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Sundry Debtors", "parent_group": "Current Assets"},
            {"group_name": "Purchase Accounts", "parent_group": "Primary"},
            {"group_name": "Sales Accounts", "parent_group": "Primary"},
            {"group_name": "Indirect Expenses", "parent_group": "Primary"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities", "Primary"],
            "Sundry Debtors": ["Sundry Debtors", "Current Assets", "Primary"],
            "Purchase Accounts": ["Purchase Accounts", "Primary"],
            "Sales Accounts": ["Sales Accounts", "Primary"],
            "Indirect Expenses": ["Indirect Expenses", "Primary"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities", "Primary"],
        },
        "ledgers": [
            {"ledger_name": "Test Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input CGST @ 2.5%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 2.5%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Round Off", "parent_group": "Indirect Expenses"},
            {"ledger_name": "Test Supplier A", "parent_group": "Sundry Creditors"},
            {"ledger_name": "ARIES INDUSTRIES", "parent_group": "Sundry Creditors", "gstin": "33AASFA2066J1ZC"},
        ],
        "voucher_types": [
            {"voucher_type_name": "Purchase", "underlying_type": "Purchase", "is_active": True, "affects_stock": False},
            {"voucher_type_name": "Sales", "underlying_type": "Sales", "is_active": True, "affects_stock": False},
        ],
        "units": [],
        "stock_items": [],
    }


def _load_snapshot_without_aries() -> dict:
    snap = _load_snapshot()
    snap["ledgers"] = [
        l for l in (snap.get("ledgers") or [])
        if str(l.get("ledger_name") or "").strip().upper() != "ARIES INDUSTRIES"
    ]
    return snap


def _load_snapshot_with_single_aries() -> dict:
    snap = _load_snapshot_without_aries()
    snap["ledgers"].append(
        {
            "ledger_name": "ARIES INDUSTRIES",
            "parent_group": "Sundry Creditors",
            "gstin": "33AASFA2066J1ZC",
            "state": "Tamil Nadu",
        }
    )
    return snap


def test_seller_and_buyer_gstin_association_on_consolidated_doc():
    doc = _load_aries_extracted()
    interp = interpret_and_validate_accounting(doc)
    assert interp["seller_name"] == "ARIES INDUSTRIES"
    assert interp["seller_gstin"] == "33AASFA2066J1ZC"
    assert "RLT INSTRUMENTATION" in interp["buyer_name"].upper()
    assert interp["buyer_gstin"] == "33AACCR8740B1ZP"


def test_primary_invoice_beats_supporting_checklist_header():
    doc = _load_aries_extracted()
    assert doc.get("primary_role") == "PRIMARY_INVOICE"
    assert len(doc.get("supporting_documents") or []) == 1
    interp = interpret_and_validate_accounting(doc)
    # Checklist header company_name ('RLT INSTRUMENTATION PVT. LTD.') must not overwrite invoice seller
    assert interp["seller_name"] == "ARIES INDUSTRIES"
    assert interp["voucher_number"] == "AI/0188/25-26"


def test_multiple_dates_preserve_distinct_semantic_roles():
    doc = _load_aries_extracted()
    interp = interpret_and_validate_accounting(doc)
    assert interp["voucher_date"] == "2025-09-17"
    assert "2025-09-18" in (interp.get("alternate_dates") or [])
    assert interp["date_conflict_requires_decision"] is True
    roles = {(dc["semantic_role"], dc["date"]) for dc in (interp.get("date_candidates") or [])}
    assert ("invoice_date", "2025-09-17") in roles
    assert ("purchase_entry_date", "2025-09-17") in roles
    assert ("inward_checking_date", "2025-09-18") in roles
    assert any("Conflicting dates detected" in w for w in (interp.get("validation_warnings") or []))


def test_unknown_direction_when_client_identity_missing_and_no_arbitrary_income_sales():
    doc = _load_aries_extracted()
    snap = _load_snapshot()
    cfg = {"company_name": "Voucher OCR Demo", "client_company_name": "", "client_company_gstin": ""}
    prop = prepare_accounting_proposal(
        batch_id="b_2091da24",
        file_id="v_e6f7b17d",
        doc=doc,
        snapshot=snap,
        tally_cfg=cfg,
        approved_mappings={},
    )
    assert prop["proposed_voucher_type"] == "Unknown"
    assert prop["ledger_rows"] == []
    assert not any(
        "income_or_sales" in err.lower() for err in (prop.get("blocking_errors") or [])
    )
    assert any("Settings" in err for err in (prop.get("blocking_errors") or []))
    assert prop["can_confirm"] is False


def test_purchase_direction_and_roles_when_configured_company_matches_buyer():
    doc = _load_aries_extracted()
    snap = _load_snapshot_without_aries()
    cfg = {
        "company_name": "Voucher OCR Demo",
        "client_company_name": "RLT Instrumentation Private Limited",
        "client_company_gstin": "33AACCR8740B1ZP",
    }
    prop = prepare_accounting_proposal(
        batch_id="b_2091da24",
        file_id="v_e6f7b17d",
        doc=doc,
        snapshot=snap,
        tally_cfg=cfg,
        approved_mappings={},
    )
    assert prop["proposed_voucher_type"] == "Purchase"
    assert prop["proposed_party"] == "ARIES INDUSTRIES"
    assert prop["proposed_date"] == "20250917"
    assert prop["is_balanced"] is True
    assert prop["debit_total"] == pytest.approx(1416.0)
    assert prop["credit_total"] == pytest.approx(1416.0)

    rows = prop["ledger_rows"]
    purchase_rows = [r for r in rows if r.get("role_tag") == "expense_or_purchase"]
    tax_rows = [r for r in rows if r.get("role_tag") == "tax"]
    party_rows = [r for r in rows if r.get("role_tag") == "party"]

    assert len(purchase_rows) == 1 and purchase_rows[0]["debit"] == pytest.approx(1200.0)
    assert len(tax_rows) == 2
    assert sum(r["debit"] for r in tax_rows) == pytest.approx(216.0)
    assert all(r["mapping"]["match_status"] == "MATCHED" for r in tax_rows)
    assert len(party_rows) == 1
    assert party_rows[0]["credit"] == pytest.approx(1416.0)
    assert party_rows[0]["mapping"]["extracted_name"] == "ARIES INDUSTRIES"
    assert party_rows[0]["mapping"]["match_status"] == "UNMATCHED"


def test_gst_validation_distinguishes_missing_config_missing_evidence_and_conflicts():
    doc = _load_aries_extracted()
    interp = interpret_and_validate_accounting(doc)
    tax_lines = interp["tax_lines"]

    # 1. Missing client company GSTIN, but document intra-state evidence is present
    v_missing_cfg = validate_gst_treatment(
        interp=interp,
        company_gstin="",
        voucher_type="Unknown",
        tax_lines=tax_lines,
    )
    assert v_missing_cfg["supply_type"] == "undetermined"
    assert v_missing_cfg["company_config_missing"] is True
    assert v_missing_cfg["gst_evidence_missing"] is False
    assert v_missing_cfg["gst_evidence_conflict"] is False
    assert v_missing_cfg["document_supply_evidence"] == "intra_state"

    # 2. Missing GST evidence on document (no seller/buyer GSTIN)
    interp_no_gstin = dict(interp, seller_gstin="", buyer_gstin="")
    v_missing_ev = validate_gst_treatment(
        interp=interp_no_gstin,
        company_gstin="33AACCR8740B1ZP",
        voucher_type="Purchase",
        tax_lines=tax_lines,
    )
    assert v_missing_ev["supply_type"] == "undetermined"
    assert v_missing_ev["company_config_missing"] is False
    assert v_missing_ev["gst_evidence_missing"] is True

    # 3. Conflicting GST evidence (same state code 33 on seller & buyer, but IGST extracted)
    v_conflict = validate_gst_treatment(
        interp=interp,
        company_gstin="33AACCR8740B1ZP",
        voucher_type="Purchase",
        tax_lines=[{"tax_type": "IGST", "rate_pct": "18", "amount": "216.00"}],
    )
    assert v_conflict["gst_evidence_conflict"] is True
    assert v_conflict["document_supply_evidence"] == "conflicting"


def test_no_xml_approval_when_mandatory_mappings_unresolved():
    doc = _load_aries_extracted()
    snap = _load_snapshot()
    cfg = {
        "company_name": "Voucher OCR Demo",
        "client_company_name": "RLT Instrumentation Private Limited",
        "client_company_gstin": "33AACCR8740B1ZP",
    }
    prop = prepare_accounting_proposal(
        batch_id="b_2091da24",
        file_id="v_e6f7b17d",
        doc=doc,
        snapshot=snap,
        tally_cfg=cfg,
        approved_mappings={},
    )
    assert prop["can_confirm"] is False
    with pytest.raises(ValueError, match="resolve all ledgers|unresolved|manual approval|Unknown"):
        generate_voucher_xml_preview(
            company_name="Voucher OCR Demo",
            source_doc_id="v_e6f7b17d",
            voucher_type=prop["proposed_voucher_type"],
            voucher_date=prop["proposed_date"],
            party_ledger=prop["proposed_party"],
            ledger_entries=prop["ledger_rows"],
            snapshot=snap,
            tally_cfg=cfg,
        )


def test_reference_dataset_pages_remain_valid_under_updated_interpreter():
    pages = sorted(REF_PAGES_DIR.glob("*.json"))[:5]
    assert pages, "Expected reference dataset pages to exist"
    for p in pages:
        doc = json.loads(p.read_text(encoding="utf-8"))
        interp = interpret_and_validate_accounting(doc)
        assert "seller_name" in interp and "buyer_name" in interp
        assert "date_candidates" in interp


def test_governing_date_decision_blocks_until_confirmed_and_persists_via_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_mod

    raw_doc = json.loads(ARIES_DOC_PATH.read_text(encoding="utf-8"))
    snap_with_aries = _load_snapshot_with_single_aries()
    snap_with_aries["starting_from"] = "20250401"
    snap_path = tmp_path / "master_snapshot.json"
    snap_path.write_text(json.dumps(snap_with_aries), encoding="utf-8")
    drafts_dir = tmp_path / "accounting_drafts"
    prep_dir = tmp_path / "accounting_prep"
    approved_path = tmp_path / "approved_mappings.json"
    approved_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "ACCOUNTING_DRAFTS_DIR", drafts_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", approved_path)
    monkeypatch.setattr(app_mod, "_get_app_settings", lambda: {"require_review_before_accounting": False})
    monkeypatch.setattr(
        app_mod,
        "_get_tally_settings",
        lambda: {
            "company_name": "Voucher OCR Demo",
            "client_company_name": "RLT Instrumentation Private Limited",
            "client_company_gstin": "33AACCR8740B1ZP",
            "mode": "Licensed",
        },
    )
    monkeypatch.setattr(app_mod, "get_batch", lambda _bid: {"batch_id": "b_2091da24", "status": "completed"})
    monkeypatch.setattr(app_mod, "get_voucher_result", lambda _bid, _fid: raw_doc)

    client = TestClient(app_mod.app)

    # 1. Prepare before date decision: all ledgers matched, but can_confirm MUST be False
    r_prep1 = client.post("/api/accounting/prepare", json={"batch_id": "b_2091da24", "file_id": "v_e6f7b17d"})
    assert r_prep1.status_code == 200
    p1 = r_prep1.json()
    assert p1["date_conflict_requires_decision"] is True
    assert p1["governing_date_confirmed"] is False
    assert p1["date_decision_status"] == "pending"
    assert all((r.get("mapping") or {}).get("match_status") == "MATCHED" for r in p1["ledger_rows"])
    assert p1["can_confirm"] is False
    assert any("governing accounting date" in e.lower() for e in p1["blocking_errors"])
    assert any(
        "confirm governing accounting date" in w.lower()
        for w in (p1["accounting"].get("validation_warnings") or [])
    )
    assert any(dc.get("source_document") for dc in p1["date_candidates"])

    entries = [
        {
            "ledger_name": r["ledger"],
            "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
            "is_party_ledger": bool(r.get("is_party_ledger")),
            "role": r.get("role") or "",
            "amount": -abs(r["debit"]) if r["debit"] > 0 else abs(r["credit"]),
        }
        for r in p1["ledger_rows"]
    ]
    confirm_payload = {
        "batch_id": "b_2091da24",
        "file_id": "v_e6f7b17d",
        "voucher_type": "Purchase",
        "voucher_date": "20250917",
        "party_ledger": "ARIES INDUSTRIES",
        "reference": "AI/0188/25-26",
        "narration": "Purchase from ARIES INDUSTRIES",
        "ledger_entries": entries,
    }

    # 2. XML preview & Confirm must BOTH reject before date decision
    r_xml1 = client.post("/api/accounting/xml-preview", json=confirm_payload)
    assert r_xml1.status_code == 400
    assert "governing accounting date" in r_xml1.json()["detail"].lower()

    r_conf1 = client.post("/api/accounting/confirm", json=confirm_payload)
    assert r_conf1.status_code == 400
    assert "governing accounting date" in r_conf1.json()["detail"].lower()

    # 3. Accountant confirms governing date -> draft persisted, can_confirm becomes True
    r_prep2 = client.post(
        "/api/accounting/prepare",
        json={
            "batch_id": "b_2091da24",
            "file_id": "v_e6f7b17d",
            "confirmed_governing_date": "2025-09-17",
            "date_decision_role": "invoice_date",
            "date_decision_reason": "Tax invoice date governs purchase accounting",
        },
    )
    assert r_prep2.status_code == 200
    p2 = r_prep2.json()
    assert p2["governing_date_confirmed"] is True
    assert p2["date_decision_status"] == "confirmed"
    assert p2["can_confirm"] is True
    assert p2["blocking_errors"] == []
    # Unresolved-date warning must be cleared and replaced by informational notice
    warns2 = p2["accounting"].get("validation_warnings") or []
    assert not any("confirm governing accounting date" in w.lower() for w in warns2)
    assert any("accountant selected governing date 2025-09-17" in w.lower() for w in warns2)
    # Original extracted dates remain preserved
    assert len(p2["date_candidates"]) >= 3
    assert "2025-09-18" in (p2["accounting"].get("alternate_dates") or [])

    # Submitting a different unconfirmed date to XML preview must fail via shared validation
    bad_date_payload = dict(confirm_payload, voucher_date="20250918")
    r_xml_bad = client.post("/api/accounting/xml-preview", json=bad_date_payload)
    assert r_xml_bad.status_code == 400
    assert "does not match confirmed governing date" in r_xml_bad.json()["detail"].lower()

    # 4. XML preview & Confirm now succeed and persist decision evidence
    r_xml2 = client.post("/api/accounting/xml-preview", json=confirm_payload)
    assert r_xml2.status_code == 200
    assert "<DATE>20250917</DATE>" in r_xml2.json()["xml"]

    r_conf2 = client.post("/api/accounting/confirm", json=confirm_payload)
    assert r_conf2.status_code == 200
    saved_rec = json.loads((prep_dir / "b_2091da24__v_e6f7b17d.json").read_text(encoding="utf-8"))
    assert saved_rec["ready_for_tally"] is True
    assert saved_rec["date_decision"]["confirmed_date"] == "2025-09-17"
    assert saved_rec["date_decision"]["selected_role"] == "invoice_date"
    assert len(saved_rec["original_date_candidates"]) >= 3


def test_tally_import_precheck_failure_persistence_and_date_decision_pass(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET
    from fastapi.testclient import TestClient
    import app as app_mod

    raw_doc = json.loads(ARIES_DOC_PATH.read_text(encoding="utf-8"))
    snap_with_aries = _load_snapshot_with_single_aries()
    snap_with_aries["starting_from"] = "20250401"
    snap_path = tmp_path / "master_snapshot.json"
    snap_path.write_text(json.dumps(snap_with_aries), encoding="utf-8")
    drafts_dir = tmp_path / "accounting_drafts"
    prep_dir = tmp_path / "accounting_prep"
    approved_path = tmp_path / "approved_mappings.json"
    approved_path.write_text("{}", encoding="utf-8")
    idem_path = tmp_path / "idempotency_store.json"

    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "ACCOUNTING_DRAFTS_DIR", drafts_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", approved_path)
    monkeypatch.setattr(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path)
    monkeypatch.setattr(app_mod, "_get_app_settings", lambda: {"require_review_before_accounting": False})
    monkeypatch.setattr(
        app_mod,
        "_get_tally_settings",
        lambda: {
            "company_name": "Voucher OCR Demo",
            "client_company_name": "RLT Instrumentation Private Limited",
            "client_company_gstin": "33AACCR8740B1ZP",
            "mode": "Licensed",
        },
    )
    monkeypatch.setattr(app_mod, "get_batch", lambda _bid: {"batch_id": "b_2091da24", "status": "completed"})
    monkeypatch.setattr(app_mod, "get_voucher_result", lambda _bid, _fid: raw_doc)

    tally_calls = []

    def _mock_post(xml_p: str, url: str = "") -> dict:
        if "Filtered Vouchers By Date" in xml_p:
            return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"), "error": None}
        tally_calls.append(xml_p)
        root = ET.fromstring("<RESPONSE><CREATED>1</CREATED><LASTVCHID>99</LASTVCHID></RESPONSE>")
        return {"ok": True, "root": root, "error": None}

    monkeypatch.setattr(app_mod, "post_tally_xml", _mock_post)

    client = TestClient(app_mod.app)

    # Prepare + confirm governing date + confirm ready for Tally
    r_prep = client.post(
        "/api/accounting/prepare",
        json={
            "batch_id": "b_2091da24",
            "file_id": "v_e6f7b17d",
            "confirmed_governing_date": "2025-09-17",
            "date_decision_role": "invoice_date",
        },
    )
    assert r_prep.status_code == 200
    p = r_prep.json()
    entries = [
        {
            "ledger_name": r["ledger"],
            "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
            "is_party_ledger": bool(r.get("is_party_ledger")),
            "role": r.get("role") or "",
            "amount": -abs(r["debit"]) if r["debit"] > 0 else abs(r["credit"]),
        }
        for r in p["ledger_rows"]
    ]
    r_conf = client.post(
        "/api/accounting/confirm",
        json={
            "batch_id": "b_2091da24",
            "file_id": "v_e6f7b17d",
            "voucher_type": "Purchase",
            "voucher_date": "20250917",
            "party_ledger": "ARIES INDUSTRIES",
            "reference": "AI/0188/25-26",
            "narration": "Purchase from ARIES INDUSTRIES",
            "ledger_entries": entries,
        },
    )
    assert r_conf.status_code == 200

    # 1. Simulate a precheck failure (temporarily remove date_decision on prep record)
    prep_file = prep_dir / "b_2091da24__v_e6f7b17d.json"
    saved = json.loads(prep_file.read_text(encoding="utf-8"))
    saved_dd = saved.pop("date_decision")
    prep_file.write_text(json.dumps(saved, indent=2), encoding="utf-8")

    r_imp_fail = client.post("/api/tally/import", json={"items": [{"batch_id": "b_2091da24", "file_id": "v_e6f7b17d"}]})
    assert r_imp_fail.status_code == 200
    d_fail = r_imp_fail.json()
    assert d_fail["summary"]["failed"] == 1
    assert d_fail["results"][0]["state"] == "PRECHECK_FAILED"
    assert len(tally_calls) == 0
    assert not idem_path.exists()

    # Queue (Refresh) must return PRECHECK_FAILED + persisted error
    q1 = client.get("/api/tally/queue").json()["items"]
    assert len(q1) == 1
    assert q1[0]["import_state"] == "PRECHECK_FAILED"
    assert "governing accounting date" in q1[0]["error"].lower()

    # 2. Restore confirmed date_decision -> precheck passes, clears stale precheck error, preserves history, submits to Tally
    saved = json.loads(prep_file.read_text(encoding="utf-8"))
    saved["date_decision"] = saved_dd
    prep_file.write_text(json.dumps(saved, indent=2), encoding="utf-8")

    r_imp_ok = client.post("/api/tally/import", json={"items": [{"batch_id": "b_2091da24", "file_id": "v_e6f7b17d"}]})
    assert r_imp_ok.status_code == 200
    d_ok = r_imp_ok.json()
    assert d_ok["summary"]["created"] == 1
    assert d_ok["summary"]["failed"] == 0
    assert len(tally_calls) == 1
    assert "<DATE>20250917</DATE>" in tally_calls[0]

    # Queue now shows COMMITTED, empty error, and preserved history (PRECHECK_FAILED + CREATED)
    q2 = client.get("/api/tally/queue").json()["items"]
    assert q2[0]["import_state"] == "COMMITTED"
    assert q2[0]["error"] == ""
    actions = [h["action"] for h in q2[0]["import_history"]]
    assert "PRECHECK_FAILED" in actions

    # 3. Duplicate protection: re-importing returns duplicate_skipped == 1 and makes no new Tally call
    r_dup = client.post("/api/tally/import", json={"items": [{"batch_id": "b_2091da24", "file_id": "v_e6f7b17d"}]})
    assert r_dup.status_code == 200
    assert r_dup.json()["summary"]["duplicate_skipped"] == 1
    assert len(tally_calls) == 1


def test_rejected_purchase_xml_educational_and_period_precheck(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET
    from fastapi.testclient import TestClient
    import app as app_mod
    from tally_integration_poc.idempotency import build_voucher_xml_with_marker

    raw_doc = json.loads(ARIES_DOC_PATH.read_text(encoding="utf-8"))
    snap_edu = _load_snapshot_with_single_aries()
    snap_edu["starting_from"] = "20260401"
    snap_path = tmp_path / "master_snapshot.json"
    snap_path.write_text(json.dumps(snap_edu), encoding="utf-8")
    drafts_dir = tmp_path / "accounting_drafts"
    prep_dir = tmp_path / "accounting_prep"
    approved_path = tmp_path / "approved_mappings.json"
    approved_path.write_text("{}", encoding="utf-8")
    idem_path = tmp_path / "idempotency_store.json"

    cfg_state = {
        "company_name": "Voucher OCR Demo",
        "client_company_name": "RLT Instrumentation Private Limited",
        "client_company_gstin": "33AACCR8740B1ZP",
        "mode": "Educational / Local",
    }

    monkeypatch.setattr(app_mod, "TALLY_SNAPSHOT_PATH", snap_path)
    monkeypatch.setattr(app_mod, "ACCOUNTING_DRAFTS_DIR", drafts_dir)
    monkeypatch.setattr(app_mod, "ACCOUNTING_PREP_DIR", prep_dir)
    monkeypatch.setattr(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", approved_path)
    monkeypatch.setattr(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path)
    monkeypatch.setattr(app_mod, "_get_app_settings", lambda: {"require_review_before_accounting": False})
    monkeypatch.setattr(app_mod, "_get_tally_settings", lambda: dict(cfg_state))
    monkeypatch.setattr(app_mod, "get_batch", lambda _bid: {"batch_id": "b_357d2901", "status": "completed"})
    monkeypatch.setattr(app_mod, "get_voucher_result", lambda _bid, _fid: raw_doc)

    tally_calls = []
    monkeypatch.setattr(app_mod, "post_tally_xml", lambda xml_p, url="": tally_calls.append(xml_p) or {"ok": True, "root": ET.fromstring("<RESPONSE><CREATED>1</CREATED></RESPONSE>"), "error": None})

    client = TestClient(app_mod.app)
    p = client.post(
        "/api/accounting/prepare",
        json={
            "batch_id": "b_357d2901",
            "file_id": "v_3bf0dcfb",
            "confirmed_governing_date": "2025-09-17",
            "date_decision_role": "invoice_date",
        },
    ).json()
    entries = [
        {
            "ledger_name": r["ledger"],
            "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
            "is_party_ledger": bool(r.get("is_party_ledger")),
            "role": r.get("role") or "",
            "amount": -abs(r["debit"]) if r["debit"] > 0 else abs(r["credit"]),
        }
        for r in p["ledger_rows"]
    ]
    conf = client.post(
        "/api/accounting/confirm",
        json={
            "batch_id": "b_357d2901",
            "file_id": "v_3bf0dcfb",
            "voucher_type": "Purchase",
            "voucher_date": "20250917",
            "party_ledger": "ARIES INDUSTRIES",
            "reference": "AI/0188/25-26",
            "narration": "Being Goods Sold To RLT Instrumentation Private Limited",
            "ledger_entries": entries,
        },
    )
    assert conf.status_code == 200
    saved = json.loads((prep_dir / "b_357d2901__v_3bf0dcfb.json").read_text(encoding="utf-8"))
    # Verify DATE is present and preserved identically to build_voucher_xml_with_marker
    expected_xml = build_voucher_xml_with_marker(
        company_name="Voucher OCR Demo",
        date="20250917",
        voucher_type="Purchase",
        party_ledger="ARIES INDUSTRIES",
        narration="Being Goods Sold To RLT Instrumentation Private Limited",
        ledger_entries=saved["ledger_entries"],
        voucher_uid=saved["voucher_uid"],
        reference="AI/0188/25-26",
        objview="Accounting Voucher View",
    )
    assert saved["approved_xml"] == expected_xml
    assert 'OBJVIEW="Invoice Voucher View"' in saved["approved_xml"]
    assert "<ISINVOICE>Yes</ISINVOICE>" in saved["approved_xml"]
    assert "<DATE>20250917</DATE>" in saved["approved_xml"]

    # 1. Blocked as PRECHECK_FAILED when starting_from=20260401 (no Tally HTTP call, date unchanged)
    imp1 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_357d2901", "file_id": "v_3bf0dcfb"}]}).json()
    assert imp1["results"][0]["state"] == "PRECHECK_FAILED"
    assert "20260401" in imp1["results"][0]["error"]
    assert len(tally_calls) == 0

    # 2. Blocked as PRECHECK_FAILED when starting_from covers 20250917 but Educational Mode rejects 17th
    snap_edu["starting_from"] = "20250401"
    snap_path.write_text(json.dumps(snap_edu), encoding="utf-8")
    imp2 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_357d2901", "file_id": "v_3bf0dcfb"}]}).json()
    assert imp2["results"][0]["state"] == "PRECHECK_FAILED"
    assert "educational mode" in imp2["results"][0]["error"].lower()
    assert len(tally_calls) == 0

    # 3. Original invoice date remains 20250917
    saved_after = json.loads((prep_dir / "b_357d2901__v_3bf0dcfb.json").read_text(encoding="utf-8"))
    assert saved_after["voucher_date"] == "20250917"


def test_supplier_state_and_address_do_not_overwrite_seller_name():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Supplier Details", "original_label": "Seller / Supplier Name", "generated_key": "seller_supplier_name", "normalized_value": "ACME COMPONENTS PVT LTD"},
            {"section": "Supplier Details", "original_label": "Supplier Address", "generated_key": "supplier_address", "normalized_value": "Plot 42, Industrial Estate, Chennai"},
            {"section": "Supplier Details", "original_label": "Supplier State", "generated_key": "supplier_state", "normalized_value": "Tamil Nadu (State Code: 33)"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "1180.0"},
        ],
        "tables": [],
    }
    interp = interpret_and_validate_accounting(doc)
    assert interp["seller_name"] == "ACME COMPONENTS PVT LTD"


def test_inward_checklist_header_fills_missing_buyer_and_classifies_purchase():
    doc = {
        "document_type": "Tax Invoice",
        "primary_role": "PRIMARY_INVOICE",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "CLIENT RECEIVING CO PVT LTD"},
            {"section": "Check List Details", "original_label": "Date", "generated_key": "date", "normalized_value": "2026-04-02"},
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC GAS SUPPLIER"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "normalized_value": "33ARDPB6143K1Z2"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "6136.0"},
        ],
        "tables": [],
        "supporting_documents": [
            {
                "role": "INWARD_CHECKLIST",
                "document_type": "Material Inward Check List",
                "fields": [
                    {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "CLIENT RECEIVING CO PVT LTD"},
                    {"section": "Check List Details", "original_label": "Date", "generated_key": "date", "normalized_value": "2026-04-02"},
                ],
            }
        ],
    }
    interp = interpret_and_validate_accounting(doc, client_company_name="CLIENT RECEIVING CO PVT LTD")
    assert interp["seller_name"] == "GENERIC GAS SUPPLIER"
    assert interp["buyer_name"] == "CLIENT RECEIVING CO PVT LTD"
    assert interp["voucher_type_candidate"] == "Purchase"


def test_invoice_cum_delivery_challan_classified_as_primary_and_suggested_with_checklist():
    from engine.transaction_grouping import ROLE_PRIMARY_INVOICE, classify_page_role, evaluate_page_pair, extract_linking_signals

    challan_inv = {
        "document_type": "Invoice Cum Delivery Challan",
        "fields": [
            {"section": "Invoice Details", "original_label": "Invoice No", "generated_key": "invoice_no", "normalized_value": "297"},
            {"section": "Invoice Details", "original_label": "Date", "generated_key": "date", "normalized_value": "2025-09-12"},
        ],
        "tables": [],
    }
    checklist = {
        "document_type": "Material Inward Check List",
        "fields": [
            {"section": "Check List Details", "original_label": "Original Commercial Inv rec/Not Rec", "generated_key": "original_commercial_inv_rec_not_rec", "normalized_value": "297"},
            {"section": "Check List Details", "original_label": "Amount", "generated_key": "amount", "normalized_value": "4986.0"},
            {"section": "Check List Details", "original_label": "Date", "generated_key": "date", "normalized_value": "2025-09-12"},
        ],
        "tables": [],
    }
    assert classify_page_role(challan_inv) == ROLE_PRIMARY_INVOICE
    sa = extract_linking_signals(challan_inv)
    sb = extract_linking_signals(checklist)
    res = evaluate_page_pair(sa, sb, is_adjacent=True)
    assert res["decision"] in ("suggested_group", "auto_group")


def test_transient_503_retry_backoff_recovers_without_failing(monkeypatch):
    import asyncio
    import engine.batch_queue as bq_mod

    attempts = {"count": 0}

    async def _fake_extract(**_kw):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise RuntimeError("Gemini API error 503: high demand")
        return {"extracted": {"document_type": "Tax Invoice", "fields": []}, "error": None}

    async def _no_sleep(_sec):
        return None

    monkeypatch.setattr(bq_mod, "run_env_extraction", _fake_extract)
    monkeypatch.setattr(bq_mod.asyncio, "sleep", _no_sleep)
    res = asyncio.run(bq_mod._run_extraction_with_backoff(page_jpegs=[b"jpg"], file_id="f_test"))
    assert attempts["count"] == 3
    assert res["error"] is None


def test_company_name_abbreviation_and_ms_prefix_match_purchase():
    for buyer_variant in ("M/s. Sample Buyer Pvt Ltd", "Sample Buyer Private Limited, Chennai"):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC VENDOR CO"},
                {"section": "Customer", "original_label": "Buyer Name", "generated_key": "buyer_name", "normalized_value": buyer_variant},
                {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
                {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "500.0"},
            ],
            "tables": [],
        }
        interp = interpret_and_validate_accounting(doc, client_company_name="SAMPLE BUYER PVT. LTD")
        assert interp["voucher_type_candidate"] == "Purchase"


def test_copy_status_words_ignored_as_invoice_number():
    from engine.transaction_grouping import extract_linking_signals
    doc = {
        "document_type": "Material Inward Check List",
        "fields": [
            {"section": "Check List Details", "original_label": "Original Commercial Inv rec/Not Rec", "generated_key": "original_commercial_inv_rec_not_rec", "normalized_value": "Triplicate."},
        ],
        "tables": [],
    }
    sig = extract_linking_signals(doc)
    assert sig["invoice_number"] == ""


def test_state_ut_tax_column_maps_to_sgst_not_other_tax():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC SUPPLIER"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "11800.0"},
        ],
        "tables": [
            {
                "title": "Tax Analysis Table",
                "headers": ["HSN/SAC", "Taxable Value", "Central Tax Rate", "Central Tax Amount", "State/UT Tax Rate", "State/UT Tax Amount", "Total Tax Amount"],
                "rows": [["3214", "10000.00", "9 %", "900.00", "9 %", "900.00", "1800.00"]],
            }
        ],
    }
    interp = interpret_and_validate_accounting(doc)
    assert [(t["tax_type"], t["rate_pct"], t["amount"]) for t in interp["tax_lines"]] == [
        ("CGST", "9", "900.00"),
        ("SGST", "9", "900.00"),
    ]
    assert interp["total_tax"] == "1800.00"
    assert interp["reconciliation"]["status"] == "matched"


def test_line_item_unit_rate_not_used_as_gst_percentage():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC WIRE CO"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Sub Total", "generated_key": "sub_total", "normalized_value": "8700.0"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "10266.0"},
        ],
        "tables": [
            {
                "title": "Line Items",
                "headers": ["#", "Item", "Qty", "Rate", "CGST %", "CGST Amt", "SGST %", "SGST Amt", "Amount"],
                "rows": [
                    ["1", "Cable", "200", "42.00", "9%", "756.00", "9%", "756.00", "8400.00"],
                    ["2", "Shipping", "1", "300.00", "9%", "27.00", "9%", "27.00", "300.00"],
                ],
            }
        ],
    }
    interp = interpret_and_validate_accounting(doc)
    assert all(t["rate_pct"] == "9" for t in interp["tax_lines"])
    assert interp["total_tax"] == "1566.00"


def test_amount_chargeable_in_words_preferred_over_tax_amount_in_words():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC MARKETING"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Amount (in words)", "generated_key": "amount_in_words", "normalized_value": "INR Five Hundred Thirty One Only"},
            {"section": "Summary", "original_label": "Amount Chargeable (in words)", "generated_key": "amount_chargeable_in_words", "normalized_value": "INR Three Thousand Four Hundred Eighty One Only"},
            {"section": "Summary", "original_label": "Total Amount", "generated_key": "total_amount", "normalized_value": "3481.0"},
        ],
        "tables": [],
    }
    interp = interpret_and_validate_accounting(doc)
    assert interp["amount_in_words_parsed"] == "3481.00"
    assert not any("Amount mismatch" in e for e in interp["validation_errors"])


def test_spaced_acronym_and_ocr_annotation_stripped_for_party_matching():
    # 1. Spaced acronym matches compact client company name
    doc_acronym = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC SUPPLIER"},
            {"section": "Buyer", "original_label": "Buyer Name", "generated_key": "buyer_name", "normalized_value": "A B C Instrumentation Private Limited"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "1000.0"},
        ],
        "tables": [],
    }
    i1 = interpret_and_validate_accounting(doc_acronym, client_company_name="ABC INSTRUMENTATION PVT. LTD")
    assert i1["voucher_type_candidate"] == "Purchase"

    # 2. Bracketed OCR annotation in Buyer field is ignored so INWARD_CHECKLIST fallback applies
    doc_stamp = {
        "document_type": "Tax Invoice",
        "primary_role": "PRIMARY_INVOICE",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "ABC INSTRUMENTATION PVT. LTD."},
            {"section": "Check List Details", "original_label": "Date", "generated_key": "date", "normalized_value": "2026-04-02"},
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC SUPPLIER"},
            {"section": "Buyer", "original_label": "Buyer Name", "generated_key": "buyer_name", "normalized_value": "[signature present] [rubber stamp present]"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "normalized_value": "1000.0"},
        ],
        "tables": [],
        "supporting_documents": [
            {
                "role": "INWARD_CHECKLIST",
                "document_type": "Material Inward Check List",
                "fields": [
                    {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "ABC INSTRUMENTATION PVT. LTD."},
                ],
            }
        ],
    }
    i2 = interpret_and_validate_accounting(doc_stamp, client_company_name="ABC INSTRUMENTATION PVT. LTD")
    assert i2["buyer_name"] == "ABC INSTRUMENTATION PVT. LTD."
    assert i2["voucher_type_candidate"] == "Purchase"


def test_packed_tax_and_negative_round_off_in_line_items_table():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "normalized_value": "GENERIC TEXTILES"},
            {"section": "Invoice Details", "original_label": "Invoice Date", "generated_key": "invoice_date", "normalized_value": "2026-04-02"},
        ],
        "tables": [
            {
                "title": "Line Items",
                "headers": ["SI No.", "Description of Goods", "HSN/SAC", "Qty", "Rate", "Amount"],
                "rows": [
                    ["1", "Fabric", "540710", "30", "87.00", "99,467.10"],
                    ["", "Output CGST @ 2.5%", "", "", "2.50 %", "2,486.68"],
                    ["Less", "Output SGST @ 2.5%\nRound Off Adj", "", "", "2.50 %", "2,486.68\n(-)0.46"],
                    ["", "Total", "", "30", "", "1,04,440.00"],
                ],
            }
        ],
    }
    interp = interpret_and_validate_accounting(doc)
    assert interp["subtotal_taxable"] == "99467.10"
    assert interp["total_tax"] == "4973.36"
    assert interp["round_off"] == "-0.46"
    assert interp["total_amount"] == "104440.00"
    assert interp["reconciliation"]["status"] == "matched"
