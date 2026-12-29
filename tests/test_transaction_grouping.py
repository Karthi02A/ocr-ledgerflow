from __future__ import annotations

import json
from pathlib import Path
import tempfile

from engine.accounting import _flatten_doc, interpret_and_validate_accounting
from engine.grouper import create_voucher_group, merge_vouchers, split_voucher
from engine.transaction_grouping import (
    ROLE_CONTINUATION_PAGE,
    ROLE_DELIVERY_NOTE,
    ROLE_INWARD_CHECKLIST,
    ROLE_PRIMARY_INVOICE,
    analyze_and_group_vouchers,
    classify_page_role,
    confirm_suggested_group,
    consolidate_transaction_pages,
    evaluate_page_pair,
    extract_linking_signals,
)


def _page_doc(doc_type: str, fields: list[tuple[str, str]], raw_text: str = "", tables: list | None = None) -> dict:
    return {
        "document_type": doc_type,
        "fields": [{"original_label": k, "raw_value": v, "normalized_value": v} for k, v in fields],
        "tables": tables or [],
        "raw_ocr": {"raw_text": raw_text},
        "review_required": False,
    }


def _make_group_env(tmp: Path, specs: list[tuple[str, dict]]):
    groups_dir = tmp / "voucher_groups"
    upload_dir = tmp / "uploads"
    audit_path = tmp / "grouping_audit.jsonl"
    records = []
    for idx, (fname, ext_doc) in enumerate(specs):
        fid = f"f_{idx + 1}"
        fdir = upload_dir / fid
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "page_0.jpg").write_bytes(b"fake-jpg")
        grp = create_voucher_group(
            label=fname,
            pages=[{"file_id": fid, "page_idx": 0, "filename": fname}],
            groups_dir=groups_dir,
            upload_dir=upload_dir,
            audit_path=audit_path,
        )
        records.append({"voucher_id": grp["voucher_id"], "group": grp, "extracted": ext_doc})
    return records, groups_dir, upload_dir, audit_path


def test_1_invoice_plus_inward_checklist():
    inv = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Invoice No", "197"),
        ("Dated", "20-Aug-2025"),
        ("Total Amount", "2006.00"),
    ])
    inw = _page_doc("Material Inward Check List", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Original Commercial Inv rec/Not Rec", "197/Received"),
        ("Purchase Entry Date", "10-09-2025"),
        ("Amount", "2006"),
    ])
    assert classify_page_role(inv) == ROLE_PRIMARY_INVOICE
    assert classify_page_role(inw) == ROLE_INWARD_CHECKLIST

    with tempfile.TemporaryDirectory() as tmp:
        recs, gdir, udir, apath = _make_group_env(Path(tmp), [("inv197.jpg", inv), ("inw197.jpg", inw)])
        res = analyze_and_group_vouchers(recs, groups_dir=gdir, upload_dir=udir, audit_path=apath)
        assert len(res["auto_merged"]) == 1
        assert res["counts"] == {"page_count": 2, "document_count": 2, "accounting_transaction_count": 1}

        cons = consolidate_transaction_pages([inv, inw], document_id="tx_197")
        assert cons["primary_role"] == ROLE_PRIMARY_INVOICE
        assert cons["page_count"] == 2 and cons["document_count"] == 2 and cons["accounting_transaction_count"] == 1
        assert len(cons["supporting_documents"]) == 1
        # Accounting flatten uses primary invoice without duplicating inward amount
        dt, flds, _, _ = _flatten_doc(cons)
        assert dt == "Tax Invoice" and len(flds) == 4
        print("TG1 PASS: Invoice + Inward Checklist auto-grouped & consolidated cleanly.")


def test_2_invoice_plus_delivery_note():
    inv = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Invoice No", "203"),
        ("Delivery Note", "DN-88"),
        ("Total Amount", "708.00"),
    ])
    dn = _page_doc("Delivery Note", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Delivery Note", "DN-88"),
        ("Total Amount", "708.00"),
    ])
    assert classify_page_role(dn) == ROLE_DELIVERY_NOTE
    s_inv = extract_linking_signals(inv)
    s_dn = extract_linking_signals(dn)
    ev = evaluate_page_pair(s_inv, s_dn, is_adjacent=True)
    assert ev["decision"] == "auto_group" and ev["confidence"] == "high"
    print("TG2 PASS: Invoice + Delivery Note matched via DN-88 + party + amount.")


def test_3_multipage_invoice_continuation():
    p1 = _page_doc("Tax Invoice", [
        ("Supplier Name", "Alpha Traders"),
        ("Invoice No", "INV-500"),
        ("Total Amount", "5000.00"),
    ], raw_text="Tax Invoice Page 1 of 2")
    p2 = _page_doc("Tax Invoice", [
        ("Invoice No", "INV-500"),
        ("Particulars", "Item B"),
    ], raw_text="Page 2 of 2 continued")
    assert classify_page_role(p2) == ROLE_CONTINUATION_PAGE

    with tempfile.TemporaryDirectory() as tmp:
        recs, gdir, udir, apath = _make_group_env(Path(tmp), [("p1.jpg", p1), ("p2.jpg", p2)])
        res = analyze_and_group_vouchers(recs, groups_dir=gdir, upload_dir=udir, audit_path=apath)
        assert len(res["auto_merged"]) == 1
        # 2 pages of 1 document = 1 accounting transaction
        assert res["counts"] == {"page_count": 2, "document_count": 1, "accounting_transaction_count": 1}
        print("TG3 PASS: Multi-page invoice continuation -> page_count=2, document_count=1, tx_count=1.")


def test_4_two_unrelated_invoices_identical_amounts_and_po():
    inv1 = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Invoice No", "197"),
        ("Order No", "PO-10"),
        ("Total Amount", "2006.00"),
    ])
    inv2 = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Invoice No", "198"),
        ("Order No", "PO-10"),
        ("Total Amount", "2006.00"),
    ])
    ev = evaluate_page_pair(extract_linking_signals(inv1), extract_linking_signals(inv2), is_adjacent=True)
    assert ev["decision"] == "keep_separate"
    print("TG4 PASS: Two PRIMARY_INVOICE docs with identical amount & PO kept separate.")


def test_5_different_supplier_names_kept_separate():
    inv = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Invoice No", "197"),
        ("Total Amount", "2006.00"),
    ])
    inw = _page_doc("Material Inward Check List", [
        ("Supplier Name", "Beta Stationers Pvt Ltd"),
        ("Invoice No", "197"),
        ("Amount", "2006.00"),
    ])
    ev = evaluate_page_pair(extract_linking_signals(inv), extract_linking_signals(inw), is_adjacent=True)
    assert ev["decision"] == "keep_separate"
    print("TG5 PASS: Different supplier names kept separate.")


def test_6_conflicting_invoice_numbers_and_identifier_type_isolation():
    inv = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers"),
        ("Invoice No", "197"),
        ("Order No", "200"),
        ("Total Amount", "2006.00"),
    ])
    inw_conflict = _page_doc("Material Inward Check List", [
        ("Supplier Name", "Unique Copiers"),
        ("Invoice No", "199"),
        ("Amount", "2006.00"),
    ])
    ev1 = evaluate_page_pair(extract_linking_signals(inv), extract_linking_signals(inw_conflict), is_adjacent=True)
    assert ev1["decision"] == "keep_separate"

    # Safeguard 1: Invoice No 200 on inward must NOT match Order No 200 on invoice
    inw_cross_id = _page_doc("Material Inward Check List", [
        ("Supplier Name", "Unique Copiers"),
        ("Invoice No", "200"),
        ("Amount", "2006.00"),
    ])
    ev2 = evaluate_page_pair(extract_linking_signals(inv), extract_linking_signals(inw_cross_id), is_adjacent=True)
    assert ev2["decision"] == "keep_separate"
    print("TG6 PASS: Conflicting invoice numbers and cross-type ID collisions kept separate.")


def test_7_and_8_missing_invoice_number_requires_human_confirmation_and_stale_guard():
    inv = _page_doc("Tax Invoice", [
        ("Supplier Name", "Unique Copiers & Services"),
        ("Invoice No", "197"),
        ("Dated", "20-Aug-2025"),
        ("Total Amount", "2006.00"),
    ])
    inw_no_inv = _page_doc("Material Inward Check List", [
        ("Purchase Entry Date", "10-09-2025"),
        ("Amount", "2006.00"),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        recs, gdir, udir, apath = _make_group_env(Path(tmp), [("inv.jpg", inv), ("inw.jpg", inw_no_inv)])
        res = analyze_and_group_vouchers(recs, groups_dir=gdir, upload_dir=udir, audit_path=apath)
        assert len(res["auto_merged"]) == 0
        assert len(res["suggested_groups"]) == 1
        sug = res["suggested_groups"][0]
        assert sug["requires_confirmation"] is True and sug["confidence"] == "medium"

        # Confirm once -> succeeds
        conf = confirm_suggested_group(
            voucher_ids=sug["voucher_ids"],
            expected_page_keys=sug["expected_page_keys"],
            groups_dir=gdir,
            upload_dir=udir,
            audit_path=apath,
        )
        assert conf["status"] == "confirmed_and_merged" and conf["voucher"]["page_count"] == 2

        # Duplicate / stale confirmation -> must fail cleanly
        try:
            confirm_suggested_group(
                voucher_ids=sug["voucher_ids"],
                expected_page_keys=sug["expected_page_keys"],
                groups_dir=gdir,
                upload_dir=udir,
                audit_path=apath,
            )
            assert False, "Expected stale confirmation ValueError"
        except ValueError:
            pass
        print("TG7 & TG8 PASS: Missing invoice_no -> suggested_group; confirm once works; stale confirm blocked.")


def test_9_manual_split_and_merge_after_auto_grouping():
    inv = _page_doc("Tax Invoice", [("Supplier Name", "Unique Copiers"), ("Invoice No", "197"), ("Total Amount", "2006")])
    inw = _page_doc("Material Inward Check List", [("Supplier Name", "Unique Copiers"), ("Invoice No", "197"), ("Amount", "2006")])
    with tempfile.TemporaryDirectory() as tmp:
        recs, gdir, udir, apath = _make_group_env(Path(tmp), [("inv.jpg", inv), ("inw.jpg", inw)])
        res = analyze_and_group_vouchers(recs, groups_dir=gdir, upload_dir=udir, audit_path=apath)
        merged_id = res["auto_merged"][0]["merged_voucher_id"]

        # Manual split after auto-grouping
        parts = split_voucher(merged_id, 0, groups_dir=gdir, upload_dir=udir, audit_path=apath)
        assert len(parts) == 2

        # Manual merge back
        remerged = merge_vouchers([parts[0]["voucher_id"], parts[1]["voucher_id"]], groups_dir=gdir, upload_dir=udir, audit_path=apath)
        assert remerged["page_count"] == 2
        print("TG9 PASS: Manual split and merge work cleanly after auto-grouping.")


def test_10_multipage_invoice_consolidation_preserves_final_page_totals():
    from engine.transaction_grouping import consolidate_transaction_pages

    checklist = _page_doc("Material Inward Check List", [("Company Name", "RLT"), ("Amount", "16369.00")])
    inv_p1 = _page_doc(
        "Tax Invoice",
        [("Supplier Name", "Gamma Pneumatics"), ("Invoice No.", "INV-100")],
        tables=[{"headers": None, "rows": [["1", "Part A", "8414", "", "1", "nos", "13813.00", "13813.00"]]}],
    )
    inv_p2 = _page_doc(
        "Tax Invoice",
        [
            ("Supplier Name", "Gamma Pneumatics"),
            ("Invoice No.", "INV-100"),
            ("Sub-Total", "13872.00"),
            ("CGST 9%", "1248.48"),
            ("SGST 9%", "1248.48"),
            ("Round Off", "0.04"),
            ("Grand Total", "16369.00"),
        ],
        tables=[{"headers": None, "rows": [["2", "Part B", "8414", "", "1", "nos", "59.00", "59.00"]]}],
    )
    cons = consolidate_transaction_pages([checklist, inv_p1, inv_p2], document_id="tx_multi")
    assert len(cons["supporting_documents"]) == 1
    assert len(cons["tables"]) == 2
    labels = {f["original_label"] for f in cons["fields"]}
    assert "Grand Total" in labels
    assert "Sub-Total" in labels
    print("TG10 PASS: Multi-page invoice consolidation preserves final-page totals.")


def test_11_po_amount_bank_and_for_field_suggest_when_checklist_date_precedes_invoice():
    checklist = {
        "document_type": "Material Inward Check List",
        "fields": [
            {"original_label": "Order No. & Date", "generated_key": "order_no_and_date", "raw_value": "069"},
            {"original_label": "Date", "generated_key": "date", "raw_value": "05.08.25"},
            {"original_label": "Purchase Entry Date", "generated_key": "purchase_entry_date", "raw_value": "GPE8/02183/2526"},
            {"original_label": "For", "generated_key": "for", "raw_value": "ACME ELECTRICALS"},
            {"original_label": "Bank Details", "generated_key": "bank_details", "raw_value": "INDUSIND A/C NO:650014055299"},
            {"original_label": "GRAND TOTAL", "generated_key": "grand_total", "raw_value": "88,580.00"},
        ],
    }
    invoice = {
        "document_type": "Tax Invoice",
        "fields": [
            {"original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME ELECTRICALS"},
            {"original_label": "Invoice No.", "generated_key": "invoice_no", "raw_value": "GRE8/02183/2526"},
            {"original_label": "P.O No./Date", "generated_key": "p_o_no_date", "raw_value": "069 / 05.08.2025"},
            {"original_label": "Dated", "generated_key": "dated", "raw_value": "09-08-2025"},
            {"original_label": "Bank Details", "generated_key": "bank_details", "raw_value": "INDUSIND A/C NO:650014055299"},
            {"original_label": "GRAND TOTAL", "generated_key": "grand_total", "raw_value": "88,580.00"},
        ],
    }
    s1 = extract_linking_signals(checklist)
    s2 = extract_linking_signals(invoice)
    ev = evaluate_page_pair(s1, s2, is_adjacent=True)
    assert ev["decision"] == "suggested_group", ev
    assert ev["confidence"] == "medium", ev
    assert ev["score"] >= 65, ev


def test_12_party_contact_person_not_treated_as_seller_conflict():
    checklist = {
        "document_type": "Material Inward Check List",
        "fields": [
            {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "AI/0188/25-26"},
            {"original_label": "Date", "generated_key": "date", "raw_value": "18/09/2025"},
            {"original_label": "For", "generated_key": "for", "raw_value": "ACME INDUSTRIES"},
            {"original_label": "Amount", "generated_key": "amount", "raw_value": "1416.00"},
        ],
    }
    invoice = {
        "document_type": "Tax Invoice",
        "fields": [
            {"original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME INDUSTRIES"},
            {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "AI/0188/25-26"},
            {"original_label": "Dated", "generated_key": "dated", "raw_value": "17/09/2025"},
            {"original_label": "Party Contact Person", "generated_key": "party_contact_person", "raw_value": "BUYER PRIVATE LIMITED"},
            {"original_label": "Bill Total", "generated_key": "bill_total", "raw_value": "1416.00"},
        ],
    }
    ev = evaluate_page_pair(extract_linking_signals(checklist), extract_linking_signals(invoice), is_adjacent=True)
    assert ev["decision"] == "auto_group", ev
    assert ev["confidence"] == "high", ev


def test_13_ocr_gstin_typo_when_checklist_lacks_party_name_auto_groups():
    """1-char OCR GSTIN typo between primary invoice and supporting checklist must not block grouping."""
    invoice = {
        "document_type": "Tax Invoice",
        "fields": [
            {"original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME ELECTRICALS"},
            {"original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ADLPR9314G1ZF"},
            {"original_label": "Invoice No.", "generated_key": "invoice_no", "raw_value": "GRE8/00029/2526"},
            {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-04-2025"},
            {"original_label": "GRAND TOTAL", "generated_key": "grand_total", "raw_value": "12,915.00"},
        ],
    }
    checklist = {
        "document_type": "Tax Invoice / Material Inward Check List",
        "fields": [
            {"original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME ELECTRICALS"},
            {"original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ADLPR0314G1ZF"},
            {"original_label": "Invoice No.", "generated_key": "invoice_no", "raw_value": "GRE8/00029/2526"},
            {"original_label": "Date", "generated_key": "date", "raw_value": "02-04-2025"},
        ],
    }
    ev = evaluate_page_pair(extract_linking_signals(invoice), extract_linking_signals(checklist), is_adjacent=True)
    assert ev["decision"] == "auto_group", ev
    assert ev["confidence"] == "high", ev


def test_14_stacked_grid_cells_rubber_stamp_and_contextual_no_extraction():
    """Stacked Label\\nValue checklist cells, rubber-stamp party, and `No` under Invoice Details extract cleanly."""
    chk_stacked = _page_doc(
        "Material Inward Check List",
        [
            ("Company Name", "Buyer Pvt Ltd"),
            ("Authorized Signature", "[signature present] [rubber stamp: STAMP VENDOR ENTERPRISES, Chennai]"),
        ],
        tables=[
            {
                "table_name": "Material Inward Check List",
                "headers": [],
                "rows": [
                    ["Purchase Entry Date\n10-09-25", "Amount\n600.", "Entered By\nClerk"],
                    ["Payment due date", "Original Commercial Inv rec/Not Rec\n203/Received.", "Order No. & Date\nINS/7061"],
                    ["Cheque No. & Date", "Deviations", "Amount\n708/-"],
                ],
            }
        ],
    )
    sig_chk = extract_linking_signals(chk_stacked)
    assert sig_chk["invoice_number"] == "203"
    assert sig_chk["purchase_order_number"] == "INS/7061"
    assert sig_chk["date"] == "2025-09-10"
    assert sig_chk["party_name_norm"] == "stamp vendor enterprises"
    assert 600.0 in sig_chk["candidate_amounts"] and 708.0 in sig_chk["candidate_amounts"]

    inv_no = {
        "document_type": "INVOICE CUM DELIVERY CHALLAN",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "raw_value": "Vanthee Test"},
            {"section": "Invoice Details", "original_label": "No", "raw_value": "297"},
            {"section": "Invoice Details", "original_label": "Order No", "raw_value": "INST-064"},
            {"section": "Invoice Details", "original_label": "Date", "raw_value": "31-Jul-2025"},
            {"section": "Summary", "original_label": "Total", "raw_value": "4,986.00"},
            {"section": "Dispatch", "original_label": "Payments", "raw_value": "RECEIVED CHEQUE NO.005052 DT.29-07-2025"},
        ],
    }
    sig_inv = extract_linking_signals(inv_no)
    assert sig_inv["invoice_number"] == "297"
    assert "064" in sig_inv["po_core_tokens"]
    assert "005052" in sig_inv["payment_refs"]


def test_15_visual_8_vs_s_with_po_and_bank_auto_groups_and_margin_gate_blocks_recurring_tie():
    """Visual OCR 8<->S on long invoice IDs with PO+Bank auto-groups; recurring same-vendor unnumbered bills stay suggested."""
    chk_8s = {
        "document_type": "MATERIAL INWARD CHECK LIST",
        "fields": [
            {"section": "Check List Details", "original_label": "Date", "raw_value": "20.08.25"},
            {"section": "Check List Details", "original_label": "Order No. & Date", "raw_value": "071"},
            {"section": "Check List Details", "original_label": "Original Commercial Inv rec/Not Rec", "raw_value": "GRES/02332/2526"},
            {"section": "Summary", "original_label": "GRAND TOTAL", "raw_value": "9,440.00"},
            {"section": "Summary", "original_label": "Bank Details", "raw_value": "INDUSIND A/C NO:650014055299"},
        ],
    }
    inv_8 = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "raw_value": "RAJU TEST ELECTRICALS"},
            {"section": "Invoice Details", "original_label": "Invoice No.", "raw_value": "GRE8/02332/2526"},
            {"section": "Invoice Details", "original_label": "P.O No./Date", "raw_value": "071 / 09.08.2025"},
            {"section": "Invoice Details", "original_label": "Dated", "raw_value": "18-08-2025"},
            {"section": "Summary", "original_label": "GRAND TOTAL", "raw_value": "9,440.00"},
            {"section": "Bank Details", "original_label": "A/C NO", "raw_value": "650014055299"},
        ],
    }
    ev = evaluate_page_pair(extract_linking_signals(chk_8s), extract_linking_signals(inv_8), is_adjacent=True)
    assert ev["decision"] == "auto_group", ev

    # Recurring ambiguity check: two identical monthly invoices from the same vendor with an unnumbered checklist
    def _rec_inv(inv_no: str) -> dict:
        return {
            "document_type": "Tax Invoice",
            "fields": [
                {"section": "Header", "original_label": "Supplier Name", "raw_value": "Recurring Monthly Co"},
                {"section": "Invoice", "original_label": "Invoice No", "raw_value": inv_no},
                {"section": "Invoice", "original_label": "Dated", "raw_value": "01-08-2025"},
                {"section": "Summary", "original_label": "Sub Total", "raw_value": "1,000.00"},
                {"section": "Summary", "original_label": "Grand Total", "raw_value": "1,180.00"},
            ],
        }

    chk_ambig = {
        "document_type": "Material Inward Check List",
        "fields": [
            {"section": "Header", "original_label": "For", "raw_value": "Recurring Monthly Co"},
            {"section": "Details", "original_label": "Purchase Entry Date", "raw_value": "05-08-2025"},
            {"section": "Summary", "original_label": "Sub Total", "raw_value": "1,000.00"},
            {"section": "Summary", "original_label": "Grand Total", "raw_value": "1,180.00"},
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        recs, gdir, udir, apath = _make_group_env(
            Path(tmp),
            [("chk.jpg", chk_ambig), ("inv1.jpg", _rec_inv("RM/001")), ("inv2.jpg", _rec_inv("RM/002"))],
        )
        res = analyze_and_group_vouchers(recs, auto_merge=False, groups_dir=gdir, upload_dir=udir, audit_path=apath)
        assert len(res["auto_merged"]) == 0, f"Ambiguous recurring bills must NOT auto-merge: {res}"
        assert len(res["suggested_groups"]) == 1


if __name__ == "__main__":
    test_1_invoice_plus_inward_checklist()
    test_2_invoice_plus_delivery_note()
    test_3_multipage_invoice_continuation()
    test_4_two_unrelated_invoices_identical_amounts_and_po()
    test_5_different_supplier_names_kept_separate()
    test_6_conflicting_invoice_numbers_and_identifier_type_isolation()
    test_7_and_8_missing_invoice_number_requires_human_confirmation_and_stale_guard()
    test_9_manual_split_and_merge_after_auto_grouping()
    test_10_multipage_invoice_consolidation_preserves_final_page_totals()
    print("ALL TRANSACTION GROUPING TESTS (TG1-TG10) PASSED")
