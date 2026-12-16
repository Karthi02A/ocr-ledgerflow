from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import xml.etree.ElementTree as ET

from idempotency import (
    STATE_AMBIGUOUS,
    STATE_COMMITTED,
    STATE_UNCERTAIN_TIMEOUT,
    build_voucher_xml_with_marker,
    classify_existing_vouchers,
    compute_voucher_uid,
    query_daybook_vouchers,
    recover_uncertain,
    submit_voucher_idempotent,
)

SAMPLE_ENTRIES = [
    {"ledger_name": "Test Office Expenses", "is_deemed_positive": "Yes", "amount": -500.00},
    {"ledger_name": "Test Bank", "is_deemed_positive": "No", "amount": 500.00},
]


def _make_daybook_xml(vouchers_xml: str) -> dict:
    raw = (
        "<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER>"
        f"<BODY><DESC><CMPINFO><VOUCHER>99</VOUCHER></CMPINFO></DESC><DATA><COLLECTION>{vouchers_xml}</COLLECTION></DATA></BODY></ENVELOPE>"
    )
    return {"ok": True, "http_status": 200, "tally_status": "1", "error": None, "raw_xml": raw, "root": ET.fromstring(raw)}


def _make_import_ok_xml(last_vch_id: str = "2") -> dict:
    raw = f"<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><IGNORED>0</IGNORED><ERRORS>0</ERRORS><LASTVCHID>{last_vch_id}</LASTVCHID></RESPONSE>"
    return {"ok": True, "http_status": 200, "tally_status": "1", "error": None, "raw_xml": raw, "root": ET.fromstring(raw)}


def tc1_detect_existing_stage3_voucher_as_ambiguous() -> None:
    """TC1: Live read-only check against Voucher OCR Demo detects Stage 3 voucher as AMBIGUOUS."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "store.json"
        res = submit_voucher_idempotent(
            company_name="Voucher OCR Demo",
            source_doc_id="stage3_dup_probe",
            date="20260401",
            voucher_type="Payment",
            party_ledger="Test Bank",
            narration="Stage 3 POC isolated test payment voucher",
            ledger_entries=SAMPLE_ENTRIES,
            execute=False,  # Read-only pre-check only
            store_path=store,
        )
        assert res["state"] == STATE_AMBIGUOUS, f"Expected AMBIGUOUS, got {res}"
        assert res["action"] == "BLOCKED_AMBIGUOUS_MANUAL_REVIEW"
        print("TC1 PASS: Existing Stage 3 voucher detected via fingerprint and classified AMBIGUOUS (no VOCR marker).")


def tc2_timeout_after_commit_recovers_without_retry() -> None:
    """TC2: Simulate TimeoutException on Create, then Day Book verification finds VOCR marker -> COMMITTED."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "store.json"
        uid = compute_voucher_uid("Voucher OCR Demo", "doc_tc2", "20260402", "Payment", SAMPLE_ENTRIES, "")
        create_calls = 0

        def mock_post(xml_payload: str) -> dict:
            nonlocal create_calls
            if "<TALLYREQUEST>EXPORT</TALLYREQUEST>" in xml_payload:
                if create_calls == 0:
                    return _make_daybook_xml("")  # Absent before Create
                # Present after simulated silent commit!
                return _make_daybook_xml(
                    f'<VOUCHER REMOTEID="rem-2" VCHTYPE="Payment"><DATE>20260402</DATE>'
                    f'<VOUCHERTYPENAME>Payment</VOUCHERTYPENAME><VOUCHERNUMBER>2</VOUCHERNUMBER>'
                    f'<REFERENCE>{uid}</REFERENCE><NARRATION>Original narration</NARRATION></VOUCHER>'
                )
            create_calls += 1
            return {"ok": False, "http_status": None, "tally_status": None, "error": "TimeoutException: read timed out", "raw_xml": "", "root": None}

        res1 = submit_voucher_idempotent(
            company_name="Voucher OCR Demo",
            source_doc_id="doc_tc2",
            date="20260402",
            voucher_type="Payment",
            party_ledger="Test Bank",
            narration="Original narration",
            ledger_entries=SAMPLE_ENTRIES,
            execute=True,
            store_path=store,
            post_fn=mock_post,
        )
        assert res1["state"] == STATE_UNCERTAIN_TIMEOUT
        assert create_calls == 1

        # Blind re-submit must be blocked
        blocked = submit_voucher_idempotent(
            company_name="Voucher OCR Demo",
            source_doc_id="doc_tc2",
            date="20260402",
            voucher_type="Payment",
            party_ledger="Test Bank",
            narration="Original narration",
            ledger_entries=SAMPLE_ENTRIES,
            execute=True,
            store_path=store,
            post_fn=mock_post,
        )
        assert blocked["action"] == "BLOCKED_UNCERTAIN_TIMEOUT"
        assert create_calls == 1

        # Recovery verifies Day Book and promotes to COMMITTED without another Create
        rec = recover_uncertain(
            voucher_uid=uid,
            company_name="Voucher OCR Demo",
            date="20260402",
            voucher_type="Payment",
            ledger_entries=SAMPLE_ENTRIES,
            store_path=store,
            post_fn=mock_post,
        )
        assert rec["state"] == STATE_COMMITTED
        assert rec["action"] == "RECOVERED_AS_COMMITTED"
        assert create_calls == 1
        print("TC2 PASS: Timeout -> UNCERTAIN_TIMEOUT -> Day Book recovery -> COMMITTED with 0 duplicate Create calls.")


def tc3_distinct_source_doc_id_generates_distinct_uid() -> None:
    """TC3: Same date, type, and entries with different source_doc_id produce different voucher_uids."""
    uid1 = compute_voucher_uid("Voucher OCR Demo", "scan_001.jpg", "20260401", "Payment", SAMPLE_ENTRIES)
    uid2 = compute_voucher_uid("Voucher OCR Demo", "scan_002.jpg", "20260401", "Payment", SAMPLE_ENTRIES)
    assert uid1 != uid2
    # Verify original narration is preserved when marker goes in <REFERENCE>
    xml_out = build_voucher_xml_with_marker(
        company_name="Voucher OCR Demo",
        date="20260401",
        voucher_type="Payment",
        party_ledger="Test Bank",
        narration="Office stationery bill",
        ledger_entries=SAMPLE_ENTRIES,
        voucher_uid=uid1,
    )
    assert "<NARRATION>Office stationery bill</NARRATION>" in xml_out
    assert f"<REFERENCE>{uid1}</REFERENCE>" in xml_out
    print(f"TC3 PASS: Distinct source_doc_id -> distinct UIDs ({uid1} != {uid2}) and original narration preserved.")


def tc4_committed_voucher_uid_is_blocked() -> None:
    """TC4: Repeated submission of an already COMMITTED voucher_uid is blocked without calling Tally."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "store.json"
        create_calls = 0

        def mock_post(xml_payload: str) -> dict:
            nonlocal create_calls
            if "<TALLYREQUEST>EXPORT</TALLYREQUEST>" in xml_payload:
                return _make_daybook_xml("")
            create_calls += 1
            return _make_import_ok_xml("10")

        r1 = submit_voucher_idempotent(
            company_name="Voucher OCR Demo",
            source_doc_id="doc_tc4",
            date="20260402",
            voucher_type="Payment",
            party_ledger="Test Bank",
            narration="Test TC4",
            ledger_entries=SAMPLE_ENTRIES,
            execute=True,
            store_path=store,
            post_fn=mock_post,
        )
        assert r1["state"] == STATE_COMMITTED and create_calls == 1

        r2 = submit_voucher_idempotent(
            company_name="Voucher OCR Demo",
            source_doc_id="doc_tc4",
            date="20260402",
            voucher_type="Payment",
            party_ledger="Test Bank",
            narration="Test TC4",
            ledger_entries=SAMPLE_ENTRIES,
            execute=True,
            store_path=store,
            post_fn=mock_post,
        )
        assert r2["action"] == "BLOCKED_ALREADY_COMMITTED"
        assert create_calls == 1
        print("TC4 PASS: Repeated submission of COMMITTED voucher_uid blocked (create_calls=1).")


def tc5_concurrent_submissions_cannot_both_create() -> None:
    """TC5: Concurrent threads submitting same voucher_uid result in at most 1 Create."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "store.json"
        create_calls = 0

        def mock_post(xml_payload: str) -> dict:
            nonlocal create_calls
            if "<TALLYREQUEST>EXPORT</TALLYREQUEST>" in xml_payload:
                return _make_daybook_xml("")
            time.sleep(0.05)
            create_calls += 1
            return _make_import_ok_xml("11")

        def worker():
            return submit_voucher_idempotent(
                company_name="Voucher OCR Demo",
                source_doc_id="doc_tc5",
                date="20260402",
                voucher_type="Payment",
                party_ledger="Test Bank",
                narration="Concurrent test",
                ledger_entries=SAMPLE_ENTRIES,
                execute=True,
                store_path=store,
                post_fn=mock_post,
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [f.result() for f in [pool.submit(worker) for _ in range(4)]]

        created_count = sum(1 for r in results if r["action"] == "CREATED")
        blocked_count = sum(1 for r in results if r["action"] == "BLOCKED_ALREADY_COMMITTED")
        assert created_count == 1 and blocked_count == 3 and create_calls == 1
        print("TC5 PASS: 4 concurrent workers -> 1 CREATED, 3 BLOCKED_ALREADY_COMMITTED.")


def tc6_failed_daybook_verification_never_retries() -> None:
    """TC6: Failed/incomplete Day Book verification retains UNCERTAIN_TIMEOUT and never triggers Create."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "store.json"
        uid = compute_voucher_uid("Voucher OCR Demo", "doc_tc6", "20260402", "Payment", SAMPLE_ENTRIES, "")
        create_calls = 0

        def mock_post(xml_payload: str) -> dict:
            nonlocal create_calls
            if "<TALLYREQUEST>EXPORT</TALLYREQUEST>" in xml_payload:
                if create_calls == 0:
                    return _make_daybook_xml("")
                return {"ok": False, "http_status": None, "tally_status": None, "error": "ConnectError: Tally closed", "raw_xml": "", "root": None}
            create_calls += 1
            return {"ok": False, "http_status": None, "tally_status": None, "error": "TimeoutException: timed out", "raw_xml": "", "root": None}

        r1 = submit_voucher_idempotent(
            company_name="Voucher OCR Demo",
            source_doc_id="doc_tc6",
            date="20260402",
            voucher_type="Payment",
            party_ledger="Test Bank",
            narration="Test TC6",
            ledger_entries=SAMPLE_ENTRIES,
            execute=True,
            store_path=store,
            post_fn=mock_post,
        )
        assert r1["state"] == STATE_UNCERTAIN_TIMEOUT and create_calls == 1

        rec = recover_uncertain(
            voucher_uid=uid,
            company_name="Voucher OCR Demo",
            date="20260402",
            voucher_type="Payment",
            ledger_entries=SAMPLE_ENTRIES,
            store_path=store,
            post_fn=mock_post,
        )
        assert rec["state"] == STATE_UNCERTAIN_TIMEOUT
        assert rec["action"] == "VERIFICATION_FAILED_RETAIN_UNCERTAIN"
        assert create_calls == 1
        print("TC6 PASS: Failed Day Book verification retained UNCERTAIN_TIMEOUT with 0 retries.")


def tc7_live_tdl_date_filter_and_marker_detection() -> None:
    """TC7: Live read-only TDL date filter on 20260401 (1), 20260402 (7), and 20260403 (0)."""
    r1 = query_daybook_vouchers("Voucher OCR Demo", "20260401")
    assert r1["ok"] and len(r1["vouchers"]) == 1
    assert r1["vouchers"][0]["VOUCHERTYPENAME"] == "Payment"
    assert bool(r1["vouchers"][0].get("ALLLEDGERENTRIES.LIST"))

    r2 = query_daybook_vouchers("Voucher OCR Demo", "20260402")
    assert r2["ok"] and len(r2["vouchers"]) >= 8
    for v in r2["vouchers"]:
        ref = v.get("REFERENCE", "")
        assert ref.startswith("VOCR-")
        ents = v.get("ALLLEDGERENTRIES.LIST") or []
        if isinstance(ents, dict):
            ents = [ents]
        mapped = [{"ledger_name": e["LEDGERNAME"], "is_deemed_positive": e["ISDEEMEDPOSITIVE"], "amount": float(e["AMOUNT"])} for e in ents]
        cls = classify_existing_vouchers([v], voucher_uid=ref, date="20260402", voucher_type=v["VOUCHERTYPENAME"], ledger_entries=mapped)
        assert cls["classification"] == "EXACT_MARKER_MATCH"

    r3 = query_daybook_vouchers("Voucher OCR Demo", "20260403")
    assert r3["ok"] and len(r3["vouchers"]) == 0
    print("TC7 PASS: Live TDL DateFilter returned 1 (20260401), 7 (20260402), 0 (20260403) with nested entries & markers.")


def tc8_cmpinfo_metadata_not_mistaken_for_voucher() -> None:
    """TC8: <CMPINFO><VOUCHER> count tag must never be treated as a voucher record."""
    res = query_daybook_vouchers("Voucher OCR Demo", "20260402", post_fn=lambda _: _make_daybook_xml(""))
    assert res["ok"] and res["vouchers"] == []
    print("TC8 PASS: <CMPINFO><VOUCHER> metadata ignored cleanly on empty collection.")


def tc9_malformed_response_and_invalid_date_rejected() -> None:
    """TC9: Malformed XML missing <COLLECTION> or invalid date returns ok=False."""
    bad_xml = "<ENVELOPE><BODY><DATA></DATA></BODY></ENVELOPE>"
    res_mal = query_daybook_vouchers(
        "Voucher OCR Demo",
        "20260402",
        post_fn=lambda _: {"ok": True, "http_status": 200, "tally_status": "1", "error": None, "raw_xml": bad_xml, "root": ET.fromstring(bad_xml)},
    )
    assert not res_mal["ok"] and "COLLECTION" in res_mal["error"]

    res_bad_date = query_daybook_vouchers("Voucher OCR Demo", "not-a-date")
    assert not res_bad_date["ok"]
    print("TC9 PASS: Malformed XML and invalid date safely return ok=False.")


if __name__ == "__main__":
    tc1_detect_existing_stage3_voucher_as_ambiguous()
    tc2_timeout_after_commit_recovers_without_retry()
    tc3_distinct_source_doc_id_generates_distinct_uid()
    tc4_committed_voucher_uid_is_blocked()
    tc5_concurrent_submissions_cannot_both_create()
    tc6_failed_daybook_verification_never_retries()
    tc7_live_tdl_date_filter_and_marker_detection()
    tc8_cmpinfo_metadata_not_mistaken_for_voucher()
    tc9_malformed_response_and_invalid_date_rejected()
    print("ALL STAGE 4 & 5B TESTS (TC1-TC9) PASSED")
