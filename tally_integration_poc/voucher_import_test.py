from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

from tally_client import build_collection_export_xml, element_to_dict, post_tally_xml

COMPANY_NAME = "Voucher OCR Demo"
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "sample_payment_voucher.xml"
OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def _parse_import_response(root: ET.Element | None) -> dict[str, Any]:
    if root is None:
        return {"created": 0, "altered": 0, "errors": 1, "last_vch_id": "", "line_error": "No XML root"}

    def _int_tag(tag: str) -> int:
        el = root.find(f".//{tag}")
        if el is not None and el.text and el.text.strip().isdigit():
            return int(el.text.strip())
        return 0

    last_vch_el = root.find(".//LASTVCHID")
    line_err_el = root.find(".//LINEERROR")
    return {
        "created": _int_tag("CREATED"),
        "altered": _int_tag("ALTERED"),
        "ignored": _int_tag("IGNORED"),
        "deleted": _int_tag("DELETED"),
        "errors": _int_tag("ERRORS"),
        "exceptions": _int_tag("EXCEPTIONS"),
        "last_vch_id": last_vch_el.text.strip() if last_vch_el is not None and last_vch_el.text else "",
        "line_error": line_err_el.text.strip() if line_err_el is not None and line_err_el.text else "",
    }


def verify_vouchers_read_only(company_name: str = COMPANY_NAME) -> dict[str, Any]:
    """Read-only export of all vouchers in the test company."""
    xml_req = build_collection_export_xml(
        collection_id="Verify Imported Vouchers",
        object_type="Voucher",
        company_name=company_name,
        native_methods=["*"],
    )
    res = post_tally_xml(xml_req)
    vouchers = []
    if res["ok"] and res["root"] is not None:
        vouchers = [element_to_dict(el) for el in res["root"].findall("./BODY/DATA/COLLECTION/VOUCHER")]
    return {
        "http_status": res["http_status"],
        "tally_status": res["tally_status"],
        "error": res["error"],
        "voucher_count": len(vouchers),
        "vouchers": vouchers,
        "raw_xml": res["raw_xml"],
    }


def run_import(execute: bool = False) -> int:
    xml_payload = FIXTURE_PATH.read_text(encoding="utf-8")
    if not execute:
        print("DRY-RUN MODE (no request sent to TallyPrime). Pass --execute to import.")
        print(f"Fixture: {FIXTURE_PATH}")
        print(xml_payload)
        return 0

    print(f"Sending single-voucher import XML to TallyPrime ({COMPANY_NAME})...")
    res = post_tally_xml(xml_payload)
    import_summary = _parse_import_response(res["root"])

    # Subsequent read-only verification export
    verify_res = verify_vouchers_read_only(COMPANY_NAME)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "voucher_import_raw.xml").write_text(res["raw_xml"], encoding="utf-8")
    (OUTPUT_DIR / "voucher_verify_raw.xml").write_text(verify_res["raw_xml"], encoding="utf-8")

    report = {
        "company_name": COMPANY_NAME,
        "fixture": str(FIXTURE_PATH.name),
        "http_status": res["http_status"],
        "tally_header_status": res["tally_status"],
        "transport_or_line_error": res["error"],
        "import_summary": import_summary,
        "read_only_verification": {
            "http_status": verify_res["http_status"],
            "tally_status": verify_res["tally_status"],
            "voucher_count": verify_res["voucher_count"],
            "error": verify_res["error"],
        },
        "verified_created": import_summary["created"] == 1 and import_summary["errors"] == 0 and verify_res["voucher_count"] >= 1,
    }
    (OUTPUT_DIR / "voucher_import_result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["verified_created"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated Single-Voucher XML Import POC")
    parser.add_argument("--execute", action="store_true", help="Actually send the import XML to TallyPrime")
    args = parser.parse_args()
    return run_import(execute=args.execute)


if __name__ == "__main__":
    raise SystemExit(main())
