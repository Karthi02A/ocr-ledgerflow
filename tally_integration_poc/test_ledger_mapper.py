from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

import pytest

from ledger_mapper import load_approved_mappings, map_ledger_name, save_approved_mapping
from master_sync import build_group_ancestors, load_snapshot, sync_masters


def _sample_snapshot() -> dict:
    groups = [
        {"group_name": "Current Assets", "parent_group": "Primary"},
        {"group_name": "Current Liabilities", "parent_group": "Primary"},
        {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
        {"group_name": "South Creditors", "parent_group": "Sundry Creditors"},  # Custom sub-group
        {"group_name": "Sundry Debtors", "parent_group": "Current Assets"},
        {"group_name": "Bank Accounts", "parent_group": "Current Assets"},
        {"group_name": "Cash-in-Hand", "parent_group": "Current Assets"},
        {"group_name": "Purchase Accounts", "parent_group": "Primary"},
        {"group_name": "Sales Accounts", "parent_group": "Primary"},
        {"group_name": "Indirect Expenses", "parent_group": "Primary"},
        {"group_name": "Indirect Incomes", "parent_group": "Primary"},
    ]
    ledgers = [
        {"ledger_name": "Test Supplier A", "parent_group": "Sundry Creditors"},
        {"ledger_name": "Test Customer A", "parent_group": "Sundry Debtors"},
        {"ledger_name": "Test Purchases", "parent_group": "Purchase Accounts"},
        {"ledger_name": "Test Sales", "parent_group": "Sales Accounts"},
        {"ledger_name": "Test Bank", "parent_group": "Bank Accounts"},
        {"ledger_name": "Test Office Expenses", "parent_group": "Indirect Expenses"},
        {"ledger_name": "Test Service Income", "parent_group": "Indirect Incomes"},
        {"ledger_name": "Cash", "parent_group": "Cash-in-Hand"},
        {"ledger_name": "Shree Ganesh Traders", "parent_group": "South Creditors"},
        {"ledger_name": "Shree Ganesh Trading", "parent_group": "Sundry Creditors"},
    ]
    return {
        "company_name": "Demo Co",
        "synced_at": "2026-12-15T00:00:00+00:00",
        "groups": groups,
        "group_ancestors": build_group_ancestors(groups),
        "ledgers": ledgers,
    }


def test_1_exact_match():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="Test Supplier A", snapshot=snap, voucher_type="Purchase", role="party")
    assert r["match_status"] == "MATCHED" and r["match_method"] == "exact_name"
    assert r["matched_ledger"] == "Test Supplier A" and not r["requires_human_approval"]
    print("S1 PASS: Exact match ->", r["matched_ledger"])


def test_2_case_insensitive_match():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="test office expenses", snapshot=snap, voucher_type="Payment", role="expense_or_purchase")
    assert r["match_status"] == "MATCHED" and r["match_method"] == "normalized_name"
    assert r["matched_ledger"] == "Test Office Expenses" and not r["requires_human_approval"]
    print("S2 PASS: Case-insensitive match ->", r["matched_ledger"])


def test_3_whitespace_and_punctuation_normalization():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="  M/s. Test   Supplier-A. ", snapshot=snap, voucher_type="Purchase", role="party")
    assert r["match_status"] == "MATCHED" and r["match_method"] == "normalized_name"
    assert r["matched_ledger"] == "Test Supplier A" and not r["requires_human_approval"]
    print("S3 PASS: Whitespace/punctuation/M/s normalization ->", r["matched_ledger"])


def test_4_approved_historical_mapping():
    snap = _sample_snapshot()
    with tempfile.TemporaryDirectory() as tmp:
        ap_path = Path(tmp) / "approved.json"
        save_approved_mapping(
            company_name="Demo Co",
            extracted_name="Unique Copiers Chennai",
            target_ledger="Test Supplier A",
            role="party",
            approved_by="accountant_1",
            approved_path=ap_path,
        )
        approved = load_approved_mappings(ap_path)
        r = map_ledger_name(
            extracted_name="M/s Unique Copiers, Chennai",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
            approved_mappings=approved,
        )
        assert r["match_status"] == "MATCHED" and r["match_method"] == "approved_mapping"
        assert r["matched_ledger"] == "Test Supplier A" and not r["requires_human_approval"]
        print("S4 PASS: Approved historical mapping ->", r["matched_ledger"])


def test_5_fuzzy_match_requires_human_approval():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="Test Ofice Expences", snapshot=snap, voucher_type="Payment", role="expense_or_purchase")
    assert r["match_status"] == "FUZZY_REVIEW" and r["match_method"] == "fuzzy_match"
    assert r["matched_ledger"] == "Test Office Expenses" and r["requires_human_approval"] is True
    print("S5 PASS: Controlled fuzzy match ->", r["matched_ledger"], "requires_human_approval=True")


def test_6_multiple_similar_ledgers_ambiguous():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="Shree Ganesh Trade", snapshot=snap, voucher_type="Purchase", role="party")
    assert r["match_status"] == "AMBIGUOUS" and r["matched_ledger"] is None
    assert r["requires_human_approval"] is True and len(r["alternative_candidates"]) >= 2
    print("S6 PASS: Multiple similar ledgers -> AMBIGUOUS with", len(r["alternative_candidates"]), "candidates")


def test_7_no_match():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="XYZ Unknown Logistics", snapshot=snap, voucher_type="Purchase", role="party")
    assert r["match_status"] == "UNMATCHED" and r["matched_ledger"] is None
    assert r["requires_human_approval"] is True
    print("S7 PASS: No match -> UNMATCHED")


def test_8_incompatible_ledger_group():
    snap = _sample_snapshot()
    r = map_ledger_name(extracted_name="Test Bank", snapshot=snap, voucher_type="Purchase", role="party")
    assert r["match_status"] == "INCOMPATIBLE_GROUP" and r["matched_ledger"] is None
    assert r["requires_human_approval"] is True
    print("S8 PASS: Incompatible group (Test Bank as Purchase party) -> INCOMPATIBLE_GROUP")


def test_9_new_ledger_after_sync_and_failed_sync_preserves_snapshot():
    with tempfile.TemporaryDirectory() as tmp:
        snap_path = Path(tmp) / "master_snapshot.json"
        call_phase = {"step": 1}

        def _xml_resp(body_xml: str) -> dict:
            raw = f"<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION>{body_xml}</COLLECTION></DATA></BODY></ENVELOPE>"
            return {"ok": True, "http_status": 200, "tally_status": "1", "error": None, "raw_xml": raw, "root": ET.fromstring(raw)}

        def mock_post(xml_req: str) -> dict:
            if call_phase["step"] == 2:
                return {"ok": False, "http_status": None, "tally_status": None, "error": "ConnectError: simulated failure", "raw_xml": "", "root": None}
            if "<ID>List of Companies</ID>" in xml_req:
                return _xml_resp('<COMPANY NAME="Dynamic Co"><NAME>Dynamic Co</NAME></COMPANY>')
            if "<TYPE>Company</TYPE>" in xml_req:
                return _xml_resp('<COMPANY NAME="Dynamic Co"><NAME>Dynamic Co</NAME><COUNTRYNAME>India</COUNTRYNAME></COMPANY>')
            if "<TYPE>Group</TYPE>" in xml_req:
                return _xml_resp('<GROUP NAME="Sundry Creditors"><NAME>Sundry Creditors</NAME><PARENT>Current Liabilities</PARENT></GROUP>')
            if "<TYPE>Ledger</TYPE>" in xml_req:
                extra = '<LEDGER NAME="New Vendor Z"><NAME>New Vendor Z</NAME><PARENT>Sundry Creditors</PARENT></LEDGER>' if call_phase["step"] == 3 else ""
                return _xml_resp(f'<LEDGER NAME="Existing Vendor"><NAME>Existing Vendor</NAME><PARENT>Sundry Creditors</PARENT></LEDGER>{extra}')
            return _xml_resp("")

        # Sync 1
        s1 = sync_masters(snapshot_path=snap_path, post_fn=mock_post)
        assert s1["ok"] and s1["snapshot"]["company_name"] == "Dynamic Co"
        assert map_ledger_name(extracted_name="New Vendor Z", snapshot=s1["snapshot"], voucher_type="Purchase", role="party")["match_status"] == "UNMATCHED"

        # Sync 2 (Failure must preserve Sync 1 snapshot)
        call_phase["step"] = 2
        s2 = sync_masters(snapshot_path=snap_path, post_fn=mock_post)
        assert not s2["ok"] and s2["preserved_previous"] is True
        assert load_snapshot(snap_path)["company_name"] == "Dynamic Co"

        # Sync 3 (New ledger appears in Tally -> re-sync maps it)
        call_phase["step"] = 3
        s3 = sync_masters(snapshot_path=snap_path, post_fn=mock_post)
        assert s3["ok"]
        mapped = map_ledger_name(extracted_name="New Vendor Z", snapshot=s3["snapshot"], voucher_type="Purchase", role="party")
        assert mapped["match_status"] == "MATCHED" and mapped["matched_ledger"] == "New Vendor Z"
        print("S9 PASS: Failed sync preserved snapshot; re-sync picked up newly created 'New Vendor Z'.")


def test_10_live_readonly_sync():
    live = sync_masters()  # Auto-discovers open company without hardcoding name
    if not live["ok"]:
        if os.getenv("RUN_LIVE_TALLY_TESTS", "").strip() == "1":
            assert live["ok"], f"Live sync failed: {live['error']}"
        pytest.skip(f"Live TallyPrime not available on port 9100 ({live['error']})")
    snap = live["snapshot"]
    assert snap.get("company_name")
    assert snap["counts"]["groups"] >= 1
    assert snap["counts"]["ledgers"] >= 1
    assert snap["counts"]["voucher_types"] >= 1
    assert isinstance(snap.get("ledgers"), list) and len(snap["ledgers"]) == snap["counts"]["ledgers"]
    assert isinstance(snap.get("groups"), list) and len(snap["groups"]) == snap["counts"]["groups"]
    cred = next((l["ledger_name"] for l in snap.get("ledgers", []) if l.get("parent_group") == "Sundry Creditors"), None)
    if cred:
        r = map_ledger_name(extracted_name=f"m/s {cred.lower()}", snapshot=snap, voucher_type="Purchase", role="party")
        assert r["match_status"] == "MATCHED" and r["matched_ledger"] == cred
    print(f"LIVE SYNC PASS: company={snap['company_name']!r}, ledgers={snap['counts']['ledgers']}, synced_at={snap['synced_at']}")
    print("SAMPLE LIVE MAPPING OUTPUT:", json.dumps(r, indent=2))


if __name__ == "__main__":
    test_1_exact_match()
    test_2_case_insensitive_match()
    test_3_whitespace_and_punctuation_normalization()
    test_4_approved_historical_mapping()
    test_5_fuzzy_match_requires_human_approval()
    test_6_multiple_similar_ledgers_ambiguous()
    test_7_no_match()
    test_8_incompatible_ledger_group()
    test_9_new_ledger_after_sync_and_failed_sync_preserves_snapshot()
    test_10_live_readonly_sync()
    print("ALL TASK 3 MASTER SYNC & LEDGER MAPPER TESTS PASSED")
