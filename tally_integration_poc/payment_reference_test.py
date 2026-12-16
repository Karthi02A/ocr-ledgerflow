from __future__ import annotations

import argparse
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from idempotency import (
    build_voucher_xml_with_marker,
    classify_existing_vouchers,
    compute_voucher_uid,
    query_daybook_vouchers,
    submit_voucher_idempotent,
)

COMPANY_NAME = "Voucher OCR Demo"
SOURCE_DOC_ID = "stage5c_payment_ref_001"
VOUCHER_DATE = "20260402"
VOUCHER_TYPE = "Payment"
PARTY_LEDGER = "Test Bank"
NARRATION = "Stage 5C Payment reference persistence test"
LEDGER_ENTRIES = [
    {"ledger_name": "Test Office Expenses", "is_deemed_positive": "Yes", "amount": -250.00},
    {"ledger_name": "Test Bank", "is_deemed_positive": "No", "amount": 250.00},
]

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "stage5c_payment_ref.xml"
OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def run(execute: bool = False) -> int:
    voucher_uid = compute_voucher_uid(
        company_name=COMPANY_NAME,
        source_doc_id=SOURCE_DOC_ID,
        date=VOUCHER_DATE,
        voucher_type=VOUCHER_TYPE,
        ledger_entries=LEDGER_ENTRIES,
        reference="",
    )
    balance = round(sum(float(e["amount"]) for e in LEDGER_ENTRIES), 2)
    assert balance == 0.0, f"Unbalanced entries: {balance}"

    xml_payload = build_voucher_xml_with_marker(
        company_name=COMPANY_NAME,
        date=VOUCHER_DATE,
        voucher_type=VOUCHER_TYPE,
        party_ledger=PARTY_LEDGER,
        narration=NARRATION,
        ledger_entries=LEDGER_ENTRIES,
        voucher_uid=voucher_uid,
        reference="",
    )
    ET.fromstring(xml_payload)  # Validate well-formed XML
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE_PATH.write_text(xml_payload, encoding="utf-8")

    precheck = submit_voucher_idempotent(
        company_name=COMPANY_NAME,
        source_doc_id=SOURCE_DOC_ID,
        date=VOUCHER_DATE,
        voucher_type=VOUCHER_TYPE,
        party_ledger=PARTY_LEDGER,
        narration=NARRATION,
        ledger_entries=LEDGER_ENTRIES,
        execute=False,
    )

    if not execute:
        print("=== DRY-RUN VALIDATION (NO IMPORT SENT) ===")
        print(f"Fixture saved: {FIXTURE_PATH}")
        print(f"source_doc_id: {SOURCE_DOC_ID}")
        print(f"voucher_uid:   {voucher_uid}")
        print(f"Dr/Cr balance: {balance:.2f}")
        print(f"Pre-check:     {precheck}")
        print("\n=== COMPLETE PROPOSED XML ===")
        print(xml_payload)
        return 0

    res = submit_voucher_idempotent(
        company_name=COMPANY_NAME,
        source_doc_id=SOURCE_DOC_ID,
        date=VOUCHER_DATE,
        voucher_type=VOUCHER_TYPE,
        party_ledger=PARTY_LEDGER,
        narration=NARRATION,
        ledger_entries=LEDGER_ENTRIES,
        execute=True,
    )
    print("=== IMPORT RESULT ===")
    print(json.dumps(res, indent=2))

    # Verify via Stage 5B server-side date-filtered query
    db = query_daybook_vouchers(COMPANY_NAME, VOUCHER_DATE)
    matched = [v for v in db.get("vouchers", []) if voucher_uid in str(v.get("REFERENCE") or "")]
    marker_cls = None
    if matched:
        v = matched[0]
        ents = v.get("ALLLEDGERENTRIES.LIST") or []
        if isinstance(ents, dict):
            ents = [ents]
        mapped_ents = [
            {"ledger_name": e["LEDGERNAME"], "is_deemed_positive": e["ISDEEMEDPOSITIVE"], "amount": float(e["AMOUNT"])}
            for e in ents
        ]
        marker_cls = classify_existing_vouchers(
            [v], voucher_uid=voucher_uid, date=VOUCHER_DATE, voucher_type=VOUCHER_TYPE, ledger_entries=mapped_ents
        )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    verify_data = {
        "voucher_uid": voucher_uid,
        "import_result": res,
        "daybook_ok": db["ok"],
        "matched_count": len(matched),
        "matched_voucher": matched[0] if matched else None,
        "marker_classification": marker_cls,
    }
    (OUTPUT_DIR / "stage5c_payment_verify.json").write_text(json.dumps(verify_data, indent=2), encoding="utf-8")
    print("=== STAGE 5B DATE-FILTERED VERIFICATION ===")
    print(json.dumps({k: v for k, v in verify_data.items() if k != "matched_voucher"}, indent=2))
    if matched:
        mv = matched[0]
        print("Matched Voucher:", {
            "DATE": mv.get("DATE"),
            "VOUCHERTYPENAME": mv.get("VOUCHERTYPENAME"),
            "VOUCHERNUMBER": mv.get("VOUCHERNUMBER"),
            "PARTYLEDGERNAME": mv.get("PARTYLEDGERNAME"),
            "REFERENCE": mv.get("REFERENCE"),
            "NARRATION": mv.get("NARRATION"),
            "REMOTEID": mv.get("@REMOTEID"),
        })
        ents = mv.get("ALLLEDGERENTRIES.LIST") or []
        if isinstance(ents, dict):
            ents = [ents]
        for e in ents:
            print("  ENTRY:", e.get("LEDGERNAME"), "| ISDEEMEDPOSITIVE:", e.get("ISDEEMEDPOSITIVE"), "| AMOUNT:", e.get("AMOUNT"))
    return 0 if (res.get("state") == "COMMITTED" and len(matched) == 1) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 5C Payment Reference Persistence POC")
    parser.add_argument("--execute", action="store_true", help="Execute live import once")
    args = parser.parse_args()
    return run(execute=args.execute)


if __name__ == "__main__":
    raise SystemExit(main())
