import json
from pathlib import Path

from engine.accounting import interpret_and_validate_accounting
from engine.accounting_prep import prepare_accounting_proposal
from engine.transaction_grouping import consolidate_transaction_pages


def _make_doc(doc_type: str, fields: list[tuple[str, str, str, str]], tables: list[dict] | None = None) -> dict:
    return {
        "document_type": doc_type,
        "fields": [
            {"section": sec, "field_key": key, "original_label": lbl, "raw_value": val}
            for sec, key, lbl, val in fields
        ],
        "tables": tables or [],
    }


def test_bill_total_and_variant_totals_preferred_over_line_item_subtotal():
    for total_key, total_lbl in [
        ("bill_total", "Bill Total"),
        ("total_invoice_value", "Total Invoice Value"),
        ("final_amount", "Final Amount"),
    ]:
        doc = _make_doc(
            "Tax Invoice",
            [
                ("Header", "company_name", "Company Name", "ACME SUPPLIERS"),
                ("Header", "gstin", "GSTIN", "33AASFA2066J1ZC"),
                ("Customer", "customer_name_and_billing_address", "Customer Name", "RLT Instrumentation Pvt Ltd"),
                ("Customer", "gstin_uin", "GSTIN / UIN", "33AACCR8740B1ZP"),
                ("Summary", "sub_total", "Sub Total", "1,200.00"),
                ("Summary", "cgst", "CGST", "108.00"),
                ("Summary", "sgst_utgst", "SGST/UTGST", "108.00"),
                ("Summary", total_key, total_lbl, "1,416.00"),
            ],
            tables=[
                {
                    "table_name": "Line Items",
                    "headers": ["Description", "Amount (INR)"],
                    "rows": [["Item A", "1,200.00"], ["Total", "1,200.00"]],
                }
            ],
        )
        res = interpret_and_validate_accounting(doc)
        assert res["total_amount"] == "1416.00"
        assert res["subtotal_taxable"] == "1200.00"
        assert res["reconciliation"]["status"] == "matched"
        assert res["validation_errors"] == []
        assert "1416" not in (res["buyer_name"] or "")


def test_numeric_only_party_rejected_and_buyer_contact_person_does_not_override_seller():
    doc = _make_doc(
        "Tax Invoice",
        [
            ("Header", "company_name", "Company Name", "GENERIC VENDOR LLP"),
            ("Header", "gstin", "GSTIN", "33AASFA2066J1ZC"),
            ("Customer", "buyer_name", "Buyer Name", "1416.00"),
            ("Customer", "customer_name", "Customer Name", "CLIENT BUYER LTD"),
            ("Customer", "party_contact_person", "Party Contact Person", "CLIENT BUYER CONTACT"),
            ("Customer", "gstin_uin", "GSTIN / UIN", "33AACCR8740B1ZP"),
            ("Summary", "bill_total", "Bill Total", "1,416.00"),
            ("Summary", "sub_total", "Sub Total", "1,200.00"),
            ("Summary", "cgst", "CGST", "108.00"),
            ("Summary", "sgst", "SGST", "108.00"),
        ],
    )
    res = interpret_and_validate_accounting(doc)
    assert res["seller_name"] == "GENERIC VENDOR LLP"
    assert res["buyer_name"] == "CLIENT BUYER LTD"
    assert res["counterparty_name"] == "GENERIC VENDOR LLP"


def test_client_company_profile_controls_classification_without_guessing():
    doc = _make_doc(
        "Tax Invoice",
        [
            ("Header", "company_name", "Company Name", "GENERIC VENDOR LLP"),
            ("Header", "gstin", "GSTIN", "33AASFA2066J1ZC"),
            ("Customer", "customer_name_and_billing_address", "Customer Name", "Client Legal Co Pvt Ltd"),
            ("Customer", "gstin_uin", "GSTIN / UIN", "33AACCR8740B1ZP"),
            ("Summary", "sub_total", "Sub Total", "1,000.00"),
            ("Summary", "cgst", "CGST", "90.00"),
            ("Summary", "sgst", "SGST", "90.00"),
            ("Summary", "bill_total", "Bill Total", "1,180.00"),
        ],
    )
    # Without matching client profile -> Unknown + explicit warning
    prop_unconf = prepare_accounting_proposal(
        batch_id="b_test",
        file_id="f_test",
        doc=doc,
        snapshot={"company_name": "Demo Sandbox", "ledgers": [], "groups": [], "voucher_types": []},
        tally_cfg={"company_name": "Demo Sandbox"},
        approved_mappings={},
    )
    assert prop_unconf["proposed_voucher_type"] == "Unknown"
    assert any("unsupported or Unknown" in e for e in prop_unconf["blocking_errors"])

    # With configured client_company_name / client_company_gstin -> Purchase
    prop_conf = prepare_accounting_proposal(
        batch_id="b_test",
        file_id="f_test",
        doc=doc,
        snapshot={"company_name": "Demo Sandbox", "ledgers": [], "groups": [], "voucher_types": []},
        tally_cfg={
            "company_name": "Demo Sandbox",
            "client_company_name": "Client Legal Co Pvt Ltd",
            "client_company_gstin": "33AACCR8740B1ZP",
        },
        approved_mappings={},
    )
    assert prop_conf["proposed_voucher_type"] == "Purchase"
    assert prop_conf["proposed_party"] == "GENERIC VENDOR LLP"


def test_tax_summary_explicit_slab_rate_extracted_and_multi_slab_not_inferred():
    doc = _make_doc(
        "Tax Invoice",
        [
            ("Header", "company_name", "Company Name", "SLAB VENDOR"),
            ("Summary", "sub_total", "Sub Total", "1,200.00"),
            ("Summary", "cgst", "CGST", "108.00"),
            ("Summary", "sgst_utgst", "SGST/UTGST", "108.00"),
            ("Summary", "bill_total", "Bill Total", "1,416.00"),
        ],
        tables=[
            {
                "table_name": "Tax Breakdown",
                "headers": ["Tax Rate", "Taxable Value", "CGST Amount", "SGST Amount", "IGST Amount", "Total Tax"],
                "rows": [["TAX @ 18%", "1,200.00", "108.00", "108.00", "0.00", "216.00"]],
            }
        ],
    )
    res = interpret_and_validate_accounting(doc)
    assert len(res["tax_lines"]) == 2
    assert {(t["tax_type"], t["rate_pct"], t["amount"]) for t in res["tax_lines"]} == {
        ("CGST", "9", "108.00"),
        ("SGST", "9", "108.00"),
    }

    # Ambiguous / unlabelled multi-slab taxes must keep rate_pct=None (no ratio guessing)
    doc_no_slab = _make_doc(
        "Tax Invoice",
        [
            ("Header", "company_name", "Company Name", "SLAB VENDOR"),
            ("Summary", "sub_total", "Sub Total", "1,000.00"),
            ("Summary", "cgst", "CGST", "57.50"),
            ("Summary", "sgst", "SGST", "57.50"),
            ("Summary", "bill_total", "Bill Total", "1,115.00"),
        ],
    )
    res_no_slab = interpret_and_validate_accounting(doc_no_slab)
    assert all(t["rate_pct"] is None for t in res_no_slab["tax_lines"])


def test_saved_aries_industries_interpretation():
    p1 = Path("data/batches/b_caf29c5e/results/v_c4740815.json")
    p2 = Path("data/batches/b_caf29c5e/results/v_4382886b.json")
    if not p1.exists() or not p2.exists():
        return
    d1 = json.loads(p1.read_text(encoding="utf-8"))["extracted"]
    d2 = json.loads(p2.read_text(encoding="utf-8"))["extracted"]
    consol = consolidate_transaction_pages([d1, d2], document_id="v_aries_test")

    res = interpret_and_validate_accounting(
        consol,
        client_company_name="RLT Instrumentation Private Limited",
        client_company_gstin="33AACCR8740B1ZP",
    )
    assert res["seller_name"] == "ARIES INDUSTRIES"
    assert res["seller_gstin"] == "33AASFA2066J1ZC"
    assert "RLT Instrumentation Private Limited" in res["buyer_name"]
    assert res["voucher_number"] == "AI/0188/25-26"
    assert res["voucher_date"] == "2025-09-17"
    assert res["subtotal_taxable"] == "1200.00"
    assert res["total_tax"] == "216.00"
    assert res["total_amount"] == "1416.00"
    assert res["voucher_type_candidate"] == "Purchase"
    assert res["reconciliation"]["status"] == "matched"
    assert res["validation_errors"] == []


def test_state_code_shipping_not_treated_as_monetary_charge():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME VENDOR"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ABCDE1234F1Z7"},
            {"section": "Header", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "2026-01-10"},
            {"section": "Address Details", "original_label": "State Code (Shipping)", "generated_key": "state_code_shipping", "raw_value": "33"},
            {"section": "Summary", "original_label": "Sub Total", "generated_key": "sub_total", "raw_value": "1000.00"},
            {"section": "Summary", "original_label": "Shipping Charges", "generated_key": "shipping_charges", "raw_value": "50.00"},
            {"section": "Summary", "original_label": "CGST", "generated_key": "cgst", "raw_value": "90.00"},
            {"section": "Summary", "original_label": "SGST", "generated_key": "sgst", "raw_value": "90.00"},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "raw_value": "1230.00"},
        ],
        "tables": [],
    }
    res = interpret_and_validate_accounting(doc, client_company_name="CLIENT CORP", client_company_gstin="33ZZZZZ9999Z1Z1")
    assert res["total_charges"] == "50.00"
    assert [c["label"] for c in res["additional_charges"]] == ["Shipping Charges"]
    assert res["reconciliation"]["status"] == "matched"
    assert res["validation_errors"] == []


def test_consolidated_checklist_plus_supplier_details_invoice_preserves_purchase_direction():
    p0 = {
        "document_type": "Material Inward Check List",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "CLIENT CORP PVT. LTD.", "source_page": 0},
            {"section": "Material Inward Check List Details", "original_label": "Purchase Entry Date", "generated_key": "purchase_entry_date", "raw_value": "10/09/2025", "source_page": 0},
            {"section": "Material Inward Check List Details", "original_label": "Amount", "generated_key": "amount", "raw_value": "2006.00", "source_page": 0},
        ],
        "tables": [],
    }
    p1 = {
        "document_type": "INVOICE",
        "fields": [
            {"section": "Supplier Details", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ABCDE1234F1Z7", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Dated", "generated_key": "dated", "raw_value": "20/08/2025", "source_page": 1},
            {"section": "Summary", "original_label": "Sub Total", "generated_key": "sub_total", "raw_value": "1700.00", "source_page": 1},
            {"section": "Summary", "original_label": "OUTPUT CGST @ 9%", "generated_key": "output_cgst_9", "raw_value": "153.00", "source_page": 1},
            {"section": "Summary", "original_label": "OUTPUT SGST @ 9%", "generated_key": "output_sgst_9", "raw_value": "153.00", "source_page": 1},
            {"section": "Summary", "original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "2006.00", "source_page": 1},
            {"section": "Declaration", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "For VENDOR SERVICES", "source_page": 1},
        ],
        "tables": [
            {"headers": ["Description", "Amount"], "rows": [["Laser Cutting Service", "1700.00"]]},
        ],
    }
    consol = consolidate_transaction_pages([p0, p1], document_id="v_consol_dir_test")
    consol["fields"] = p0["fields"] + p1["fields"]
    res = interpret_and_validate_accounting(
        consol,
        client_company_name="CLIENT CORP PVT. LTD.",
        client_company_gstin="33ZZZZZ9999Z1Z1",
    )
    assert res["seller_name"] == "For VENDOR SERVICES"
    assert res["seller_gstin"] == "33ABCDE1234F1Z7"
    assert res["buyer_name"] == "CLIENT CORP PVT. LTD."
    assert res["voucher_type_candidate"] == "Purchase"
    assert res["reconciliation"]["status"] == "matched"


def test_clipped_header_company_name_recovered_from_for_signature_line():
    doc = {
        "document_type": "Invoice cum Delivery Challan",
        "primary_role": "PRIMARY_INVOICE",
        "supporting_documents": [],
        "raw_ocr_text": "INVOICE\nVANTHEE ENTERPRISES\nGST No. 33AACFJ9262B1ZO\nFor JAVANTHEE ENTERPRISES\nPartner",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "VANTHEE ENTERPRISES"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33AACFJ9262B1ZO"},
            {"section": "Buyer", "original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "CLIENT CORP PVT. LTD."},
            {"section": "Header", "original_label": "Date", "generated_key": "date", "raw_value": "2025-07-31"},
            {"section": "Summary", "original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "4986.00"},
        ],
        "tables": [],
    }
    res = interpret_and_validate_accounting(
        doc,
        client_company_name="CLIENT CORP PVT. LTD.",
        client_company_gstin="33ZZZZZ9999Z1Z1",
    )
    assert res["seller_name"] == "JAVANTHEE ENTERPRISES"
    assert res["voucher_type_candidate"] == "Purchase"


def test_multiline_quantity_with_unit_parses_numeric_qty_and_unit():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME CHEMICALS"},
            {"section": "Header", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "2025-07-31"},
            {"section": "Summary", "original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "10000.00"},
        ],
        "tables": [
            {
                "headers": ["SI No", "Description of Goods", "HSN/SAC", "Quantity", "Rate", "per", "Amount"],
                "rows": [["1", "Anabond - 909", "32141000", "5 Nos\n5 Nos", "2,000.00", "Nos", "10,000.00"]],
            }
        ],
    }
    res = interpret_and_validate_accounting(doc)
    assert len(res["line_items"]) == 1
    assert res["line_items"][0]["quantity"] == "5"
    assert res["line_items"][0]["unit"] == "Nos"


def test_unlabeled_subtotal_row_not_added_as_phantom_line_item():
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME COPIERS"},
            {"section": "Header", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "2025-09-10"},
            {"section": "Summary", "original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "2006.00"},
        ],
        "tables": [
            {
                "headers": ["SI. No", "Description of Goods", "HSN/SAC", "Quantity", "Rate", "Amount"],
                "rows": [
                    ["1", "Toner Refilling", "8443", "1", "1200.00", "1,200.00"],
                    ["2", "Service Charge", "", "1", "500.00", "500.00"],
                    ["", "", "", "", "", "1,700.00"],
                ],
            },
            {
                "headers": ["HSN / SAC", "Taxable Value", "Central Tax Rate", "Central Tax Amount", "State Tax Rate", "State Tax Amount"],
                "rows": [["8443", "1,700.00", "9%", "153.00", "9%", "153.00"]],
            },
        ],
    }
    res = interpret_and_validate_accounting(doc)
    assert len(res["line_items"]) == 2
    assert [li["description"] for li in res["line_items"]] == ["Toner Refilling", "Service Charge"]
    assert res["subtotal_taxable"] == "1700.00"
    assert res["reconciliation"]["status"] == "matched"


def test_variant_table_headers_products_hsn_units_per_unit_extracted():
    doc = {
        "document_type": "Invoice cum Delivery Challan",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "JAVANTHEE ENTERPRISES"},
            {"section": "Header", "original_label": "Date", "generated_key": "date", "raw_value": "2025-07-31"},
            {"section": "Summary", "original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "4986.00"},
        ],
        "tables": [
            {
                "headers": ["Packing Nos", "Units Kg/Litre Board/M. Sq.", "Products", "HSN Code No.", "Rate ₹", "Per Unit", "Amount ₹"],
                "rows": [
                    ["1", "5.000", "ARALDITE CY 205", "39073010", "625.00", "Kg", "3,125.00"],
                    ["1", "1.000", "ARADUR HY 951", "29212990", "1,100.00", "Kg", "1,100.00"],
                ],
            },
            {
                "headers": ["HSN/SAC", "Taxable Value ₹", "Central Tax Rate", "Central Tax Amount ₹", "State Tax Rate", "State Tax Amount ₹"],
                "rows": [
                    ["39073010", "3,125.00", "9%", "281.43", "9%", "281.43"],
                    ["29212990", "1,100.00", "9%", "99.07", "9%", "99.07"],
                ],
            },
        ],
    }
    res = interpret_and_validate_accounting(doc)
    assert len(res["line_items"]) == 2
    assert res["line_items"][0]["description"] == "ARALDITE CY 205"
    assert res["line_items"][0]["hsn_sac"] == "39073010"
    assert res["line_items"][0]["quantity"] == "5.000"
    assert res["line_items"][0]["unit"] == "Kg"
    assert res["line_items"][0]["rate"] == "625.00"
    assert res["line_items"][1]["description"] == "ARADUR HY 951"
    assert res["line_items"][1]["quantity"] == "1.000"
    assert res["reconciliation"]["status"] == "matched"


def test_single_slab_line_item_tax_propagates_to_cgst_sgst_and_supporting_round_off_not_doubled():
    doc = {
        "document_type": "Tax Invoice",
        "primary_role": "PRIMARY_INVOICE",
        "supporting_documents": [{"document_type": "Material Inward Check List", "role": "INWARD_CHECKLIST"}],
        "raw_ocr_text": "TAX INVOICE\nGSTIN: 33AASFA2066J1ZC\nBuyer GSTIN: 33AACCR8740B1ZP",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "CLIENT CORP", "source_page": 0},
            {"section": "Check List Details", "original_label": "Less : Rounded Off (-)", "generated_key": "less_rounded_off", "raw_value": "0.24", "source_page": 0},
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME SUPPLIER", "source_page": 1},
            {"section": "Header", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "2025-09-17", "source_page": 1},
            {"section": "Summary", "original_label": "CGST", "generated_key": "cgst", "raw_value": "108.00", "source_page": 1},
            {"section": "Summary", "original_label": "SGST", "generated_key": "sgst", "raw_value": "108.00", "source_page": 1},
            {"section": "Summary", "original_label": "Less : Rounded Off (-)", "generated_key": "less_rounded_off", "raw_value": "0.24", "source_page": 1},
            {"section": "Summary", "original_label": "Bill Total", "generated_key": "bill_total", "raw_value": "1415.76", "source_page": 1},
        ],
        "tables": [
            {
                "headers": ["Description", "Qty", "Rate", "Tax", "Amount"],
                "rows": [["Washer", "30", "40.00", "18 %", "1,200.00"]],
            }
        ],
    }
    res = interpret_and_validate_accounting(doc, client_company_name="CLIENT CORP", client_company_gstin="33AACCR8740B1ZP")
    assert res["round_off"] == "-0.24"
    assert res["seller_gstin"] == "33AASFA2066J1ZC"
    assert [tl["rate_pct"] for tl in res["tax_lines"]] == ["9.00", "9.00"]
    assert res["reconciliation"]["status"] == "matched"


def test_tax_invoice_no_gst_consolidation_and_bill_allocation_new_ref():
    """tax_invoice_no is captured, same-ledger multi-HSN GST rows consolidate, and XML emits New Ref bill allocation."""
    from engine.accounting_prep import prepare_accounting_proposal, generate_voucher_xml_preview

    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Seller Name", "generated_key": "seller_name", "raw_value": "ACME CHEMICALS", "source_page": 1},
            {"section": "Header", "original_label": "Seller GSTIN", "generated_key": "seller_gstin", "raw_value": "33AAACB1234F1Z5", "source_page": 1},
            {"section": "Header", "original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "CLIENT CORP", "source_page": 1},
            {"section": "Header", "original_label": "Buyer GSTIN", "generated_key": "buyer_gstin", "raw_value": "33AACCR8740B1ZP", "source_page": 1},
            {"section": "Check List Details", "original_label": "Order No. & Date", "generated_key": "order_no_and_date", "raw_value": "064/Maint", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Tax Invoice No.", "generated_key": "tax_invoice_no", "raw_value": "297", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Tax Invoice Date", "generated_key": "tax_invoice_date", "raw_value": "2025-07-31", "source_page": 1},
            {"section": "Summary", "original_label": "Sub Total", "generated_key": "sub_total", "raw_value": "4,225.00", "source_page": 1},
            {"section": "Summary", "original_label": "Total", "generated_key": "total", "raw_value": "4,986.00", "source_page": 1},
        ],
        "tables": [
            {
                "title": "Tax Summary",
                "headers": ["HSN/SAC", "Taxable Value", "Central Tax Rate %", "Central Tax Amount", "State Tax Rate %", "State Tax Amount"],
                "rows": [
                    ["39073010", "3,125.00", "9%", "281.43", "9%", "281.43"],
                    ["29212990", "1,100.00", "9%", "99.07", "9%", "99.07"],
                ],
            }
        ],
    }
    snap = {
        "company_name": "CLIENT CORP",
        "company_gstin": "33AACCR8740B1ZP",
        "ledgers": [
            {"ledger_name": "ACME CHEMICALS", "parent_group": "Sundry Creditors", "gstin": "33AAACB1234F1Z5"},
            {"ledger_name": "Purchase Account", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Current Liabilities", "Sundry Creditors"],
            "Purchase Accounts": ["Purchase Accounts"],
            "Duties & Taxes": ["Current Liabilities", "Duties & Taxes"],
        },
        "voucher_types": [{"name": "Purchase", "parent": "Purchase"}],
    }
    prop = prepare_accounting_proposal(
        batch_id="b_test",
        file_id="v_test",
        doc=doc,
        snapshot=snap,
        tally_cfg={"client_company_name": "CLIENT CORP", "client_company_gstin": "33AACCR8740B1ZP"},
        approved_mappings={},
    )
    assert prop["accounting"]["voucher_number"] == "297"
    tax_rows = [r for r in prop["ledger_rows"] if r["role"] == "tax"]
    assert [(r["ledger"], r["debit"]) for r in tax_rows] == [("Input CGST @ 9%", 380.5), ("Input SGST @ 9%", 380.5)]

    entries = [
        {
            "ledger_name": r["ledger"],
            "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
            "amount": -r["debit"] if r["debit"] > 0 else r["credit"],
            "is_party_ledger": r.get("is_party_ledger", False),
        }
        for r in prop["ledger_rows"]
    ]
    xml_res = generate_voucher_xml_preview(
        company_name="CLIENT CORP",
        source_doc_id="v_test",
        voucher_type="Purchase",
        voucher_date="20250731",
        party_ledger="ACME CHEMICALS",
        ledger_entries=entries,
        reference=prop["accounting"]["voucher_number"],
        narration=prop["proposed_narration"],
        snapshot=snap,
    )
    assert "<BILLALLOCATIONS.LIST>" in xml_res["xml"]
    assert "<NAME>297</NAME>" in xml_res["xml"]
    assert "<BILLTYPE>New Ref</BILLTYPE>" in xml_res["xml"]


def test_gstin_ocr_repair_suggestion_dedup_and_narration_override():
    """Near-OCR GSTIN variants deduplicate, suggest unique checksum-valid GSTIN, and narration_override persists."""
    from engine.accounting import interpret_and_validate_accounting
    from engine.accounting_prep import prepare_accounting_proposal

    doc = {
        "document_type": "Tax Invoice",
        "primary_role": "PRIMARY_INVOICE",
        "supporting_documents": [{"document_type": "Material Inward Check List", "role": "INWARD_CHECKLIST"}],
        "fields": [
            {"section": "Header", "original_label": "Seller Name", "generated_key": "seller_name", "raw_value": "ACME ELECTRICALS", "source_role": "PRIMARY_INVOICE"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ADLPR9314G1ZF", "source_role": "PRIMARY_INVOICE"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ADLPR0314G1ZF", "source_role": "INWARD_CHECKLIST"},
            {"section": "Header", "original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "CLIENT CORP", "source_role": "PRIMARY_INVOICE"},
            {"section": "Header", "original_label": "Buyer GSTIN", "generated_key": "buyer_gstin", "raw_value": "33AACCR8740B1ZP", "source_role": "PRIMARY_INVOICE"},
            {"section": "Invoice Details", "original_label": "Invoice No.", "generated_key": "invoice_no", "raw_value": "GRE8/00029/2526", "source_role": "PRIMARY_INVOICE"},
            {"section": "Invoice Details", "original_label": "Dated", "generated_key": "dated", "raw_value": "2025-04-02", "source_role": "PRIMARY_INVOICE"},
            {"section": "Summary", "original_label": "Sub Total", "generated_key": "sub_total", "raw_value": "1000.00", "source_role": "PRIMARY_INVOICE"},
            {"section": "Summary", "original_label": "Total", "generated_key": "total", "raw_value": "1000.00", "source_role": "PRIMARY_INVOICE"},
        ],
        "tables": [
            {"headers": ["Description", "Qty", "Rate", "Amount"], "rows": [["Wire A", "1", "600.00", "600.00"], ["Wire B", "1", "400.00", "400.00"]]}
        ],
    }
    res = interpret_and_validate_accounting(doc, client_company_name="CLIENT CORP", client_company_gstin="33AACCR8740B1ZP")
    gstin_errs = [e for e in res["validation_errors"] if "Invalid GSTIN structure" in e]
    assert len(gstin_errs) == 1
    assert "33ADLPR8314G1ZF" in gstin_errs[0]

    prop_default = prepare_accounting_proposal(
        batch_id="b_test", file_id="v_test", doc=doc, snapshot=None,
        tally_cfg={"client_company_name": "CLIENT CORP", "client_company_gstin": "33AACCR8740B1ZP"},
        approved_mappings={},
    )
    assert "(+1 more)" in prop_default["proposed_narration"]

    prop_override = prepare_accounting_proposal(
        batch_id="b_test", file_id="v_test", doc=doc, snapshot=None,
        tally_cfg={"client_company_name": "CLIENT CORP", "client_company_gstin": "33AACCR8740B1ZP"},
        approved_mappings={}, narration_override="Custom accountant narration",
    )
    assert prop_override["proposed_narration"] == "Custom accountant narration"


def test_separate_tax_rate_and_tax_amount_fields_resolve_rate_pct():
    """Separate OCR fields like 'Add : CGST Rate = 9.00 %' and 'Add : CGST Amount = 985.05' must pair cleanly."""
    from engine.accounting import interpret_and_validate_accounting

    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "ACME ELECTRICALS", "source_page": 1},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33ADLPR8314G1ZF", "source_page": 1},
            {"section": "Header", "original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "CLIENT CORP", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Invoice No.", "generated_key": "invoice_no", "raw_value": "INV-99", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Dated", "generated_key": "dated", "raw_value": "2025-04-02", "source_page": 1},
            {"section": "Summary", "original_label": "Add : CGST Rate", "generated_key": "add_cgst_rate", "raw_value": "9.00 %", "source_page": 1},
            {"section": "Summary", "original_label": "Add : CGST Amount", "generated_key": "add_cgst_amount", "raw_value": "985.05", "source_page": 1},
            {"section": "Summary", "original_label": "Add : SGST Amount", "generated_key": "add_sgst_amount", "raw_value": "985.05", "source_page": 1},
            {"section": "Summary", "original_label": "Add : SGST Rate", "generated_key": "add_sgst_rate", "raw_value": "9.00 %", "source_page": 1},
            {"section": "Summary", "original_label": "Total", "generated_key": "total", "raw_value": "12915.10", "source_page": 1},
        ],
        "tables": [
            {"headers": ["Description", "Qty", "Rate", "Amount"], "rows": [["Wire", "1", "10945.00", "10945.00"]]}
        ],
    }
    res = interpret_and_validate_accounting(doc, client_company_name="CLIENT CORP", client_company_gstin="33AACCR8740B1ZP")
    assert [(tl["tax_type"], tl["rate_pct"], tl["amount"]) for tl in res["tax_lines"]] == [
        ("CGST", "9.00", "985.05"),
        ("SGST", "9.00", "985.05"),
    ]


def test_standard_control_ledger_and_mixed_capex_opex_item_splitting():
    """Standard-ledger company routes party to Sundry Creditors and splits Pen (CapEx) vs Ink (OpEx) across ledgers."""
    from engine.accounting_prep import prepare_accounting_proposal

    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Seller Name", "generated_key": "seller_name", "raw_value": "ABC STATIONERS", "source_page": 1},
            {"section": "Header", "original_label": "Seller GSTIN", "generated_key": "seller_gstin", "raw_value": "33AASFA2066J1ZC", "source_page": 1},
            {"section": "Header", "original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "CLIENT CORP", "source_page": 1},
            {"section": "Header", "original_label": "Buyer GSTIN", "generated_key": "buyer_gstin", "raw_value": "33AACCR8740B1ZP", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Invoice No.", "generated_key": "invoice_no", "raw_value": "INV-MIX-1", "source_page": 1},
            {"section": "Invoice Details", "original_label": "Dated", "generated_key": "dated", "raw_value": "2025-09-01", "source_page": 1},
            {"section": "Summary", "original_label": "Sub Total", "generated_key": "sub_total", "raw_value": "700.00", "source_page": 1},
            {"section": "Summary", "original_label": "CGST @ 9%", "generated_key": "cgst", "raw_value": "63.00", "source_page": 1},
            {"section": "Summary", "original_label": "SGST @ 9%", "generated_key": "sgst", "raw_value": "63.00", "source_page": 1},
            {"section": "Summary", "original_label": "Total", "generated_key": "total", "raw_value": "826.00", "source_page": 1},
        ],
        "tables": [
            {
                "headers": ["Description", "Qty", "Rate", "Amount"],
                "rows": [
                    ["Parker Pen", "1", "500.00", "500.00"],
                    ["Printer Ink Bottle", "2", "100.00", "200.00"],
                ],
            }
        ],
    }
    snap = {
        "company_name": "CLIENT CORP",
        "company_gstin": "33AACCR8740B1ZP",
        "ledgers": [
            {"ledger_name": "Sundry Creditors", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Office Equipment", "parent_group": "Fixed Assets"},
            {"ledger_name": "Printing & Stationery", "parent_group": "Indirect Expenses"},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Current Liabilities", "Sundry Creditors"],
            "Purchase Accounts": ["Purchase Accounts"],
            "Fixed Assets": ["Fixed Assets"],
            "Indirect Expenses": ["Indirect Expenses"],
            "Duties & Taxes": ["Current Liabilities", "Duties & Taxes"],
        },
        "voucher_types": [{"name": "Purchase", "parent": "Purchase"}],
    }
    prop = prepare_accounting_proposal(
        batch_id="b_test",
        file_id="v_mix",
        doc=doc,
        snapshot=snap,
        tally_cfg={"client_company_name": "CLIENT CORP", "client_company_gstin": "33AACCR8740B1ZP"},
        approved_mappings={},
    )
    assert prop["can_confirm"] is True
    assert prop["is_balanced"] is True
    assert "ABC STATIONERS" in prop["proposed_narration"]
    assert "33AASFA2066J1ZC" in prop["proposed_narration"]
    assert [(s["expenditure_type"], s["assigned_ledger"]) for s in prop["stock_item_rows"]] == [
        ("CAPEX", "Office Equipment"),
        ("OPEX", "Printing & Stationery"),
    ]
    row_pairs = [(r["ledger"], r["debit"], r["credit"]) for r in prop["ledger_rows"]]
    assert ("Office Equipment", 500.0, 0.0) in row_pairs
    assert ("Printing & Stationery", 200.0, 0.0) in row_pairs
    assert ("Sundry Creditors", 0.0, 826.0) in row_pairs

    prop_ov = prepare_accounting_proposal(
        batch_id="b_test",
        file_id="v_mix",
        doc=doc,
        snapshot=snap,
        tally_cfg={"client_company_name": "CLIENT CORP", "client_company_gstin": "33AACCR8740B1ZP"},
        approved_mappings={},
        item_ledger_overrides={"1": "Purchases", "2": "Purchases"},
    )
    ov_pairs = [(r["ledger"], r["debit"], r["credit"]) for r in prop_ov["ledger_rows"]]
    assert ("Purchases", 700.0, 0.0) in ov_pairs


def test_phase2_inventory_entries_xml_and_stock_item_creation(tmp_path):
    """Phase 2: Invoice Voucher View emits ALLINVENTORYENTRIES.LIST and create_tally_stock_item enforces approval."""
    import pytest
    from engine.accounting_prep import create_tally_stock_item, generate_voucher_xml_preview

    snap = {
        "company_name": "CLIENT CORP",
        "company_gstin": "33AACCR8740B1ZP",
        "ledgers": [
            {"ledger_name": "Sundry Creditors", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Office Equipment", "parent_group": "Fixed Assets"},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Current Liabilities", "Sundry Creditors"],
            "Purchase Accounts": ["Purchase Accounts"],
            "Fixed Assets": ["Fixed Assets"],
            "Duties & Taxes": ["Current Liabilities", "Duties & Taxes"],
        },
        "units": [{"unit_name": "NOS"}],
        "stock_items": [{"stock_item_name": "Printer Ink Bottle", "parent_group": "Primary", "base_units": "NOS"}],
    }
    entries = [
        {"ledger_name": "Office Equipment", "is_deemed_positive": "Yes", "amount": -500.0, "role": "expense_or_purchase", "is_party_ledger": False},
        {"ledger_name": "Purchases", "is_deemed_positive": "Yes", "amount": -200.0, "role": "expense_or_purchase", "is_party_ledger": False},
        {"ledger_name": "Input CGST @ 9%", "is_deemed_positive": "Yes", "amount": -63.0, "role": "tax", "is_party_ledger": False},
        {"ledger_name": "Input SGST @ 9%", "is_deemed_positive": "Yes", "amount": -63.0, "role": "tax", "is_party_ledger": False},
        {"ledger_name": "Sundry Creditors", "is_deemed_positive": "No", "amount": 826.0, "role": "party", "is_party_ledger": True},
    ]
    inv_entries = [
        {"stock_item_name": "Parker Pen", "ledger_name": "Office Equipment", "quantity": 1, "unit": "NOS", "rate": 500.0, "amount": 500.0},
        {"stock_item_name": "Printer Ink Bottle", "ledger_name": "Purchases", "quantity": 2, "unit": "NOS", "rate": 100.0, "amount": 200.0},
    ]
    res = generate_voucher_xml_preview(
        company_name="CLIENT CORP",
        source_doc_id="v_inv_test",
        voucher_type="Purchase",
        voucher_date="20250901",
        party_ledger="RAW VENDOR NAME",
        ledger_entries=entries,
        reference="INV-01",
        narration="Mixed CapEx + OpEx",
        snapshot=snap,
        inventory_entries=inv_entries,
    )
    xml = res["xml"]
    assert "<PARTYLEDGERNAME>Sundry Creditors</PARTYLEDGERNAME>" in xml
    assert 'OBJVIEW="Invoice Voucher View"' in xml
    assert "<ISINVOICE>Yes</ISINVOICE>" in xml
    assert "<LEDGERENTRIES.LIST>" in xml
    assert "<BATCHALLOCATIONS.LIST>" in xml
    assert "<ALLINVENTORYENTRIES.LIST>" in xml
    assert "<STOCKITEMNAME>Parker Pen</STOCKITEMNAME>" in xml
    assert "<STOCKITEMNAME>Printer Ink Bottle</STOCKITEMNAME>" in xml
    assert "<LEDGERNAME>Office Equipment</LEDGERNAME>" in xml
    assert "<LEDGERNAME>Purchases</LEDGERNAME>" in xml

    from engine.item_classifier import classify_line_item_expenditure
    exp_air, _ = classify_line_item_expenditure("Air Filter Element B Type", hsn="84149019")
    assert exp_air == "OPEX"

    with pytest.raises(ValueError, match="Explicit user approval"):
        create_tally_stock_item(
            snapshot=snap, tally_cfg={"host": "localhost", "port": 9100},
            stock_item_name="Parker Pen", base_units="NOS", approved_by_user=False,
            snapshot_path=tmp_path / "s.json", audit_path=tmp_path / "a.jsonl",
        )
    with pytest.raises(ValueError, match="Duplicate stock item prevented"):
        create_tally_stock_item(
            snapshot=snap, tally_cfg={"host": "localhost", "port": 9100},
            stock_item_name="printer ink bottle", base_units="NOS", approved_by_user=True,
            snapshot_path=tmp_path / "s.json", audit_path=tmp_path / "a.jsonl",
        )

    sent_xmls = []
    ok_res = create_tally_stock_item(
        snapshot=snap, tally_cfg={"host": "localhost", "port": 9100},
        stock_item_name="Parker Pen", base_units="NOS", approved_by_user=True,
        snapshot_path=tmp_path / "s.json", audit_path=tmp_path / "a.jsonl",
        post_fn=lambda x: (sent_xmls.append(x) or {"ok": True}),
        sync_fn=lambda: {"ok": True, "snapshot": snap},
    )
    assert ok_res["ok"] is True and ok_res["created"] is True
    assert any("&#4; Primary" in x for x in sent_xmls)
    assert (tmp_path / "a.jsonl").exists()


def test_multiline_stock_item_match_and_voucher_register_verify_fallback():
    import xml.etree.ElementTree as ET
    from tally_integration_poc.idempotency import classify_existing_vouchers, query_daybook_vouchers
    from tally_integration_poc.ledger_mapper import map_stock_item_name

    snap = {
        "stock_items": [
            {"stock_item_name": "Anabond - 909 (1.1kg)", "parent_group": "Primary", "base_units": "NOS"},
            {"stock_item_name": "Anabond - 666 (310gms)", "parent_group": "Primary", "base_units": "NOS"},
        ]
    }
    res_batch = map_stock_item_name("Anabond - 909 (1.1kg)\nBatch : 1 7908", snap)
    assert res_batch["match_status"] == "MATCHED"
    assert res_batch["matched_stock_item"] == "Anabond - 909 (1.1kg)"
    assert res_batch["extracted_name"] == "Anabond - 909 (1.1kg)\nBatch : 1 7908"

    res_hsn = map_stock_item_name("anabond 666 310gms\nHSN : 3506\nBatch : 5 8018", snap)
    assert res_hsn["match_status"] == "MATCHED"
    assert res_hsn["matched_stock_item"] == "Anabond - 666 (310gms)"

    calls = []

    def _mock_post_item_invoice(xml_p: str) -> dict:
        calls.append(xml_p)
        if "Filtered Vouchers By Date" in xml_p:
            body = "<ENVELOPE><BODY><DESC><CMPINFO><VOUCHER>2</VOUCHER></CMPINFO></DESC><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"
            return {"ok": True, "root": ET.fromstring(body), "error": None}
        assert "<ID>Voucher Register</ID>" in xml_p
        assert "<VoucherTypeName>Purchase</VoucherTypeName>" in xml_p
        reg_xml = (
            "<ENVELOPE><BODY><DATA><TALLYMESSAGE>"
            "<VOUCHER OBJVIEW='Invoice Voucher View' VCHTYPE='Purchase'>"
            "<DATE>20250731</DATE><VOUCHERNUMBER>2</VOUCHERNUMBER>"
            "<VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME>"
            "<REFERENCE>1342/25-26 | VOCR-E3FE46CF58F8</REFERENCE>"
            "<LEDGERENTRIES.LIST><LEDGERNAME>Sundry Creditors</LEDGERNAME><AMOUNT>15340.00</AMOUNT></LEDGERENTRIES.LIST>"
            "</VOUCHER>"
            "</TALLYMESSAGE></DATA></BODY></ENVELOPE>"
        )
        return {"ok": True, "root": ET.fromstring(reg_xml), "error": None}

    db = query_daybook_vouchers("Voucher OCR Standard", "20250731", post_fn=_mock_post_item_invoice, voucher_type="Purchase")
    assert db["ok"] is True
    assert len(db["vouchers"]) == 1
    assert len(calls) == 2

    cls = classify_existing_vouchers(
        db["vouchers"],
        voucher_uid="VOCR-E3FE46CF58F8",
        date="20250731",
        voucher_type="Purchase",
        ledger_entries=[{"ledger_name": "Sundry Creditors", "is_deemed_positive": "No", "amount": 15340.0}],
    )
    assert cls["classification"] == "EXACT_MARKER_MATCH"
    assert cls["matched_voucher_number"] == "2"

    # When <CMPINFO><VOUCHER> is absent (legacy mock / 0 vouchers), Voucher Register fallback is skipped
    calls_zero = []

    def _mock_post_zero(xml_p: str) -> dict:
        calls_zero.append(xml_p)
        return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"), "error": None}

    db_zero = query_daybook_vouchers("Voucher OCR Standard", "20250731", post_fn=_mock_post_zero, voucher_type="Purchase")
    assert db_zero["ok"] is True and db_zero["vouchers"] == []
    assert len(calls_zero) == 1


def test_p0_p1_p2_sac_service_mixed_xml_validation_and_stock_aliases(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from decimal import Decimal
    import xml.etree.ElementTree as ET
    import pytest

    from engine.accounting_prep import (
        prepare_accounting_proposal,
        validate_confirm_submission,
        validate_inventory_entries_submission,
    )
    from engine.item_classifier import classify_item_nature, classify_line_item_expenditure
    from tally_integration_poc.idempotency import build_voucher_xml_with_marker
    from tally_integration_poc.ledger_mapper import (
        load_approved_mappings,
        map_stock_item_name,
        save_approved_stock_item_mapping,
    )
    from tally_integration_poc.master_sync import sync_masters

    # P1 & P2: Service vs Physical Good + Automotive spare modifiers + CAPEX_MIN_AMOUNT threshold
    nat_sac, _ = classify_item_nature("Generator & UPS Annual Inspection", hsn_sac="998716", unit="NOS")
    assert nat_sac == "SERVICE"
    nat_hrs, _ = classify_item_nature("On-site Technical Support", unit="Hrs")
    assert nat_hrs == "SERVICE"
    nat_part, _ = classify_item_nature("Automotive Fuel Pump Replacement", hsn_sac="841330", unit="NOS")
    assert nat_part == "PHYSICAL_GOOD"
    exp_spare, _ = classify_line_item_expenditure("Automotive Fuel Pump Replacement", hsn="841330")
    assert exp_spare == "OPEX"
    exp_machine, _ = classify_line_item_expenditure("Industrial Air Compressor", amount=Decimal("45000"))
    assert exp_machine == "CAPEX"

    monkeypatch.setenv("CAPEX_MIN_AMOUNT", "5000")
    exp_below, _ = classify_line_item_expenditure("Desktop Barcode Scanner", amount=Decimal("2500"))
    assert exp_below == "OPEX"
    exp_above, _ = classify_line_item_expenditure("Desktop Barcode Scanner", amount=Decimal("12000"))
    assert exp_above == "CAPEX"
    monkeypatch.delenv("CAPEX_MIN_AMOUNT", raising=False)

    snap = {
        "company_name": "Voucher OCR Standard",
        "company_gstin": "33AAACV1234F1Z5",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "groups": [
            {"group_name": "Primary", "parent_group": ""},
            {"group_name": "Sundry Creditors", "parent_group": "Primary"},
            {"group_name": "Purchase Accounts", "parent_group": "Primary"},
            {"group_name": "Indirect Expenses", "parent_group": "Primary"},
            {"group_name": "Fixed Assets", "parent_group": "Primary"},
            {"group_name": "Duties & Taxes", "parent_group": "Primary"},
            {"group_name": "Bank Accounts", "parent_group": "Primary"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Primary"],
            "Purchase Accounts": ["Purchase Accounts", "Primary"],
            "Indirect Expenses": ["Indirect Expenses", "Primary"],
            "Fixed Assets": ["Fixed Assets", "Primary"],
            "Duties & Taxes": ["Duties & Taxes", "Primary"],
            "Bank Accounts": ["Bank Accounts", "Primary"],
        },
        "ledgers": [
            {"ledger_name": "Sundry Creditors", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Purchases", "parent_group": "Purchase Accounts", "affects_stock": True},
            {"ledger_name": "Repairs & Maintenance", "parent_group": "Indirect Expenses", "affects_stock": False},
            {"ledger_name": "Office Equipment", "parent_group": "Fixed Assets", "affects_stock": False},
            {"ledger_name": "Round Off", "parent_group": "Indirect Expenses", "affects_stock": False},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Bank", "parent_group": "Bank Accounts"},
        ],
        "units": [{"unit_name": "NOS", "formal_name": "Numbers"}],
        "stock_items": [
            {"stock_item_name": "Anabond - 909 (1.1kg)", "parent_group": "Primary", "base_units": "NOS"},
        ],
        "voucher_types": [
            {"voucher_type_name": "Purchase", "underlying_type": "Purchase", "is_active": True, "affects_stock": True},
            {"voucher_type_name": "Payment", "underlying_type": "Payment", "is_active": True, "affects_stock": False},
        ],
    }

    # P0 + P1: Mixed physical SKU + SAC 99xx service in prepare_accounting_proposal()
    doc_mixed = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "MIX-101"},
            {"section": "Header", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "2025-07-31"},
            {"section": "Supplier", "original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "AUTO GARAGE WORKS"},
            {"section": "Buyer", "original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Voucher OCR Standard"},
            {"section": "Totals", "original_label": "Grand Total", "generated_key": "total_amount", "raw_value": "10500.00"},
        ],
        "tables": [
            {
                "table_name": "Line Items",
                "headers": ["Description", "HSN/SAC", "Qty", "Unit", "Rate", "Amount"],
                "rows": [
                    ["Anabond 909 Adhesive Tube", "3506", "5", "NOS", "2000.00", "10000.00"],
                    ["Generator & Engine AMC Service", "998716", "1", "Job", "500.00", "500.00"],
                ],
            }
        ],
    }
    prop = prepare_accounting_proposal(
        batch_id="b_mix1", file_id="v_mix1", doc=doc_mixed, snapshot=snap,
        tally_cfg={"company_name": "Voucher OCR Standard"}, approved_mappings={},
    )
    assert prop["stock_item_rows"][0]["item_nature"] == "PHYSICAL_GOOD"
    assert prop["stock_item_rows"][1]["item_nature"] == "SERVICE"
    assert prop["stock_item_rows"][1]["hsn_sac"] == "998716"
    assert prop["stock_item_rows"][1]["expenditure_type"] == "OPEX"
    assert prop["stock_item_rows"][1]["stock_item_mapping"]["match_status"] == "SERVICE_NO_STOCK"

    # P0: Mixed XML with Stock Item (10000) + Non-stock Line (500) + Credit Round Off (0.10)
    mixed_entries = [
        {"ledger_name": "Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "role": "expense_or_purchase", "amount": -10500.10},
        {"ledger_name": "Round Off", "is_deemed_positive": "No", "is_party_ledger": False, "role": "round_off", "amount": 0.10},
        {"ledger_name": "Sundry Creditors", "is_deemed_positive": "No", "is_party_ledger": True, "role": "party", "amount": 10500.00},
    ]
    inv_partial = [
        {"stock_item_name": "Anabond - 909 (1.1kg)", "ledger_name": "Purchases", "quantity": 5.0, "unit": "NOS", "rate": 2000.0, "amount": 10000.0}
    ]
    xml_mixed = build_voucher_xml_with_marker(
        company_name="Voucher OCR Standard",
        date="20250731",
        voucher_type="Purchase",
        party_ledger="Sundry Creditors",
        narration="Mixed Stock + Service",
        ledger_entries=mixed_entries,
        voucher_uid="VOCR-MIXED01",
        reference="MIX-101",
        inventory_entries=inv_partial,
    )
    root_xml = ET.fromstring(xml_mixed)
    ledger_amounts = [
        (el.findtext("LEDGERNAME"), el.findtext("AMOUNT"), el.findtext("ISDEEMEDPOSITIVE"))
        for el in root_xml.findall(".//LEDGERENTRIES.LIST")
    ]
    assert ("Sundry Creditors", "10500.00", "No") in ledger_amounts
    assert ("Purchases", "-500.10", "Yes") in ledger_amounts
    assert ("Round Off", "0.10", "Yes") in ledger_amounts
    inv_amounts = [el.findtext("AMOUNT") for el in root_xml.findall(".//ALLINVENTORYENTRIES.LIST")]
    assert inv_amounts == ["-10000.00"]

    # P0: validate_inventory_entries_submission catches unknown stock items, bad units, and allocation overflows
    with pytest.raises(ValueError, match="does not exist in synced Tally Stock Items"):
        validate_inventory_entries_submission(
            [{"stock_item_name": "Non Existent", "ledger_name": "Purchases", "quantity": 1, "unit": "NOS", "amount": 100.0}],
            snapshot=snap, voucher_type="Purchase", ledger_entries=mixed_entries,
        )
    with pytest.raises(ValueError, match="not found in synced Tally Units"):
        validate_inventory_entries_submission(
            [{"stock_item_name": "Anabond - 909 (1.1kg)", "ledger_name": "Purchases", "quantity": 1, "unit": "BOX", "amount": 100.0}],
            snapshot=snap, voucher_type="Purchase", ledger_entries=mixed_entries,
        )
    with pytest.raises(ValueError, match="exceeds submitted ledger amount"):
        validate_inventory_entries_submission(
            [{"stock_item_name": "Anabond - 909 (1.1kg)", "ledger_name": "Purchases", "quantity": 5, "unit": "NOS", "amount": 12000.0}],
            snapshot=snap, voucher_type="Purchase", ledger_entries=mixed_entries,
        )

    # P1: Payment control ledger fallback on Sundry Creditors when only control ledger exists
    doc_pay = {
        "document_type": "Payment Voucher",
        "fields": [
            {"section": "Header", "original_label": "Voucher Date", "generated_key": "voucher_date", "raw_value": "2025-07-31"},
            {"section": "Header", "original_label": "Paid To", "generated_key": "paid_to", "raw_value": "AUTO GARAGE WORKS"},
            {"section": "Header", "original_label": "Amount", "generated_key": "total_amount", "raw_value": "2500.00"},
        ],
    }
    prop_pay = prepare_accounting_proposal(
        batch_id="b_pay1", file_id="v_pay1", doc=doc_pay, snapshot=snap,
        tally_cfg={"company_name": "Voucher OCR Standard"}, approved_mappings={},
    )
    assert prop_pay["proposed_voucher_type"] == "Payment"
    assert prop_pay["ledger_rows"][0]["ledger"] == "Sundry Creditors"
    assert prop_pay["ledger_rows"][0]["mapping"]["match_method"] == "standard_control_ledger"

    # P2: Stock Item alias persistence via save_approved_stock_item_mapping + validate_confirm_submission
    alias_path = tmp_path / "approved_mappings.json"
    validate_confirm_submission(
        batch_id="b_mix1", file_id="v_mix1", batch=None,
        res={"extracted": doc_mixed, "status": "reviewed"},
        snapshot=snap, tally_cfg={"company_name": "Voucher OCR Standard"},
        require_review=False, voucher_type="Purchase", voucher_date="20250731",
        party_ledger="Sundry Creditors", ledger_entries=mixed_entries,
        approved_path=alias_path,
        approved_stock_aliases=[{"extracted_name": "Anabond 909 Adhesive Tube", "target_stock_item": "Anabond - 909 (1.1kg)"}],
        inventory_entries=inv_partial,
    )
    loaded_aliases = load_approved_mappings(alias_path)
    si_alias_hit = map_stock_item_name("Anabond 909 Adhesive Tube", snap, approved_mappings=loaded_aliases)
    assert si_alias_hit["match_status"] == "MATCHED"
    assert si_alias_hit["match_method"] == "approved_stock_mapping"
    assert si_alias_hit["matched_stock_item"] == "Anabond - 909 (1.1kg)"

    # P1: master_sync records BOOKSFROM & AFFECTSSTOCK cleanly
    def _mock_sync_post(xml_req: str) -> dict:
        if "Sync Company Info" in xml_req:
            return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION><COMPANY NAME='C'><STARTINGFROM>20250401</STARTINGFROM><BOOKSFROM>20250501</BOOKSFROM></COMPANY></COLLECTION></DATA></BODY></ENVELOPE>")}
        if "Sync Ledgers" in xml_req:
            return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION><LEDGER NAME='Purchases'><PARENT>Purchase Accounts</PARENT><AFFECTSSTOCK>Yes</AFFECTSSTOCK></LEDGER></COLLECTION></DATA></BODY></ENVELOPE>")}
        return {"ok": True, "root": ET.fromstring("<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>")}

    sync_out = sync_masters(company_name="C", save_snapshot=False, post_fn=_mock_sync_post)
    assert sync_out["ok"] is True
    assert sync_out["snapshot"]["books_from"] == "20250501"
    assert sync_out["snapshot"]["ledgers"][0]["affects_stock"] is True


def test_production_role_hsn_chapter_service_routing_and_company_suffixes():
    from engine.accounting import interpret_and_validate_accounting
    from engine.item_classifier import classify_and_map_line_item
    from engine.transaction_grouping import ROLE_PRIMARY_INVOICE, classify_page_role, consolidate_transaction_pages

    # 1. Non-standard invoice header ('Inv No.' / 'Invoice Type: TAX INVOICE') + Inward Checklist must always pick invoice as primary
    checklist_page = {
        "document_classification": {"page_role": "INWARD_CHECKLIST", "document_type": "Material Inward Check List"},
        "fields": [
            {"section": "Header", "original_label": "Document Title", "generated_key": "document_title", "raw_value": "MATERIAL INWARD CHECK LIST"},
            {"section": "Check List Details", "original_label": "Purchase Entry Date", "generated_key": "purchase_entry_date", "raw_value": "2025-07-31"},
            {"section": "Header", "original_label": "Bill To", "generated_key": "bill_to", "raw_value": "ACME WORKS PRIVATE LIMITED, CHENNAI"},
        ],
        "tables": [{"table_name": "Check List", "headers": ["Check", "Value"], "rows": [["Verified by", "User A"]]}],
    }
    invoice_page = {
        "document_classification": {"page_role": "PRIMARY_INVOICE", "document_type": "Tax Invoice"},
        "raw_ocr_text": "TAX INVOICE",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "BETA POWER SYSTEMS PVT. LTD."},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33AAACB1234F1Z5"},
            {"section": "Header", "original_label": "Invoice Type", "generated_key": "invoice_type", "raw_value": "TAX INVOICE"},
            {"section": "Invoice Metadata", "original_label": "Inv No.", "generated_key": "inv_no", "raw_value": "BP-25/901"},
            {"section": "Invoice Metadata", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "2025-07-31"},
            {"section": "Addresses", "original_label": "Bill To", "generated_key": "bill_to", "raw_value": "ACME WORKS PRIVATE LIMITED NO. 10, INDUSTRIAL ESTATE"},
            {"section": "Totals", "original_label": "Total", "generated_key": "total", "raw_value": "5900.00"},
        ],
        "tables": [
            {
                "table_name": "Items",
                "headers": ["Description", "HSN/SAC", "Qty", "Unit", "Rate", "Amount"],
                "rows": [
                    ["Service Charges for Replacing Spares & Overhaul", "998717", "1", "nos", "5000.00", "5000.00"],
                    ["CGST 9%", "", "", "", "", "450.00"],
                    ["SGST 9%", "", "", "", "", "450.00"],
                ],
            }
        ],
    }
    assert classify_page_role(invoice_page) == ROLE_PRIMARY_INVOICE
    consol = consolidate_transaction_pages([checklist_page, invoice_page], document_id="doc_prod1")
    assert consol["primary_role"] == ROLE_PRIMARY_INVOICE

    # Corporate suffix normalization ('Pvt.Ltd.' == 'PRIVATE LIMITED')
    interp = interpret_and_validate_accounting(
        consol, client_company_name="ACME WORKS PVT.LTD.", client_company_gstin="33AAACA9999F1Z1"
    )
    assert interp["voucher_type_candidate"] == "Purchase"
    assert interp["seller_name"] == "BETA POWER SYSTEMS PVT. LTD."
    assert interp["total_amount"] == "5900.00"

    # 2. SERVICE items never receive Purchase Accounts default bonus even when description mentions 'spares'
    snap = {
        "company_name": "ACME WORKS",
        "group_ancestors": {
            "Purchase Accounts": ["Purchase Accounts"],
            "Indirect Expenses": ["Indirect Expenses"],
            "Fixed Assets": ["Fixed Assets"],
        },
        "ledgers": [
            {"ledger_name": "Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Repairs & Maintenance", "parent_group": "Indirect Expenses"},
            {"ledger_name": "Freight & Packing", "parent_group": "Indirect Expenses"},
            {"ledger_name": "Printing & Stationery", "parent_group": "Indirect Expenses"},
        ],
    }
    svc_spares = classify_and_map_line_item(
        description="Service Charges for Replacing Spares & Overhaul",
        hsn="998717",
        unit="nos",
        voucher_type="Purchase",
        snapshot=snap,
    )
    assert svc_spares["item_nature"] == "SERVICE"
    assert svc_spares["ledger"] == "Repairs & Maintenance"

    svc_pack = classify_and_map_line_item(
        description="Packing and Forwarding Charges",
        hsn="996521",
        unit="",
        voucher_type="Purchase",
        snapshot=snap,
    )
    assert svc_pack["item_nature"] == "SERVICE"
    assert svc_pack["ledger"] == "Freight & Packing"

    good_ribbon = classify_and_map_line_item(
        description="Thermal Transfer Printer Ribbon Roll",
        hsn="96121010",
        unit="Nos",
        voucher_type="Purchase",
        snapshot=snap,
    )
    assert good_ribbon["item_nature"] == "PHYSICAL_GOOD"
    assert good_ribbon["ledger"] == "Printing & Stationery"


def test_combined_item_gst_table_tax_invoice_receipt_and_duplicate_ocr_gstin():
    """Combined item+GST% table sums items without treating Tax% as money, honors Receiver section & Tax Invoice / Receipt, and deduplicates 1-char GSTIN OCR typo."""
    doc = {
        "document_type": "Tax Invoice / Receipt",
        "fields": [
            {"section": "Header", "original_label": "Company Name", "generated_key": "company_name", "raw_value": "SILK SUPPLIER EMPORIUM"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33AAEFR5012M1ZB"},
            {"section": "Header", "original_label": "GSTIN", "generated_key": "gstin_2", "raw_value": "33AAAEFR5012M1ZB"},
            {"section": "Header", "original_label": "Tax Invoice No", "generated_key": "tax_invoice_no", "raw_value": "R-0001"},
            {"section": "Header", "original_label": "Invoice Date", "generated_key": "invoice_date", "raw_value": "01-Apr-25"},
            {"section": "Details of Receiver (Billed To)", "original_label": "Name", "generated_key": "name", "raw_value": "RLT INSTRUMENTATION PVT LTD (CGL)"},
            {"section": "Details of Receiver (Billed To)", "original_label": "GSTIN", "generated_key": "gstin_3", "raw_value": "33AACCR8740B1ZP"},
            {"section": "Summary", "original_label": "Sales Total Taxable Value", "generated_key": "sales_total_taxable_value", "raw_value": "11476.28"},
            {"section": "Summary", "original_label": "Sales Total CGST Amount", "generated_key": "sales_total_cgst_amount", "raw_value": "286.90"},
            {"section": "Summary", "original_label": "Sales Total SGST Amount", "generated_key": "sales_total_sgst_amount", "raw_value": "286.90"},
            {"section": "Summary", "original_label": "Grand Total", "generated_key": "grand_total", "raw_value": "12050.08"},
        ],
        "tables": [
            {
                "table_name": "Line Items",
                "headers": [
                    "SNo", "Description", "HSN Code", "Qty", "UOM", "Rate",
                    "Taxable Value", "CGST Tax%", "CGST Amount", "SGST Tax%", "SGST Amount", "Total",
                ],
                "rows": [
                    ["1", "MILL SAREE A", "52082220", "10.00", "CMS", "1011.44", "10114.36", "2.50", "252.86", "2.50", "252.86", "10620.08"],
                    ["2", "MILL SAREE B", "540710", "1.00", "PCS", "680.95", "680.96", "2.50", "17.02", "2.50", "17.02", "715.00"],
                    ["3", "MILL SAREE C", "540710", "1.00", "PCS", "680.95", "680.96", "2.50", "17.02", "2.50", "17.02", "715.00"],
                ],
            }
        ],
    }
    interp = interpret_and_validate_accounting(
        doc, client_company_name="RLT INSTRUMENTATION PVT. LTD", client_company_gstin="33AACCR8740B1ZP"
    )
    assert interp["voucher_type_candidate"] == "Purchase"
    assert interp["buyer_name"] == "RLT INSTRUMENTATION PVT LTD (CGL)"
    assert interp["buyer_gstin"] == "33AACCR8740B1ZP"
    assert interp["seller_gstin"] == "33AAEFR5012M1ZB"
    assert len(interp["line_items"]) == 3
    assert interp["subtotal_taxable"] == "11476.28"
    assert interp["total_tax"] == "573.80"
    assert interp["reconciliation"]["status"] == "matched"
    assert interp["validation_errors"] == []

    # True Receipt Voucher still classifies as Receipt
    receipt_doc = {
        "document_type": "Receipt Voucher",
        "fields": [
            {"section": "Header", "original_label": "Received From", "raw_value": "ACME BUYER"},
            {"section": "Summary", "original_label": "Total", "raw_value": "5000.00"},
        ],
    }
    rec_interp = interpret_and_validate_accounting(receipt_doc, client_company_name="ACME BUYER")
    assert rec_interp["voucher_type_candidate"] == "Receipt"


def test_accounting_mode_xml_includes_ledger_descriptions_and_multi_item_narration():
    """Accounting-only mode attaches <BASICUSERDESCRIPTION.LIST> per CapEx/OpEx ledger row and compact item summary in Narration."""
    from engine.accounting_prep import generate_voucher_xml_preview

    snap = {
        "company_name": "Test Buyer Corp",
        "group_ancestors": {
            "Purchase Accounts": ["Purchase Accounts"],
            "Indirect Expenses": ["Indirect Expenses"],
            "Fixed Assets": ["Fixed Assets"],
            "Sundry Creditors": ["Sundry Creditors"],
            "Duties & Taxes": ["Duties & Taxes"],
        },
        "ledgers": [
            {"ledger_name": "Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Office Equipment", "parent_group": "Fixed Assets"},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Sundry Creditors", "parent_group": "Sundry Creditors"},
        ],
        "stock_items": [],
        "units": [{"unit_name": "NOS"}],
    }
    doc = {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Supplier Name", "raw_value": "MIXED OFFICE SUPPLIES CO"},
            {"section": "Header", "original_label": "Invoice No", "raw_value": "MIX-101"},
            {"section": "Header", "original_label": "Invoice Date", "raw_value": "15-May-2025"},
            {"section": "Billing", "original_label": "Buyer Name", "raw_value": "Test Buyer Corp"},
            {"section": "Summary", "original_label": "Sub Total", "raw_value": "26000.00"},
            {"section": "Summary", "original_label": "CGST @ 9%", "raw_value": "2340.00"},
            {"section": "Summary", "original_label": "SGST @ 9%", "raw_value": "2340.00"},
            {"section": "Summary", "original_label": "Grand Total", "raw_value": "30680.00"},
        ],
        "tables": [
            {
                "table_name": "Items",
                "headers": ["Description", "HSN", "Qty", "Unit", "Rate", "Amount"],
                "rows": [
                    ["Executive Laser Printer", "8443", "1", "NOS", "25000.00", "25000.00"],
                    ["Printer Ink Cartridge", "3215", "2", "NOS", "500.00", "1000.00"],
                ],
            }
        ],
    }
    prop = prepare_accounting_proposal(
        batch_id="b_mix",
        file_id="v_mix",
        doc=doc,
        snapshot=snap,
        tally_cfg={"company_name": "Test Buyer Corp", "client_company_name": "Test Buyer Corp"},
        approved_mappings={},
    )
    assert "(+1 more)" in prop["proposed_narration"]
    assert "Executive Laser Printer (1 NOS)" in prop["proposed_narration"]
    assert "Printer Ink Cartridge (2 NOS)" in prop["proposed_narration"]

    entries = [
        {
            "ledger_name": r["ledger"],
            "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
            "is_party_ledger": bool(r.get("is_party_ledger")),
            "role": r.get("role") or "",
            "amount": -abs(r["debit"]) if r["debit"] > 0 else abs(r["credit"]),
            "descriptions": r.get("descriptions") or [],
        }
        for r in prop["ledger_rows"]
    ]
    prev = generate_voucher_xml_preview(
        company_name="Test Buyer Corp",
        source_doc_id="v_mix",
        voucher_type="Purchase",
        voucher_date="20250515",
        party_ledger="Sundry Creditors",
        ledger_entries=entries,
        reference="MIX-101",
        narration=prop["proposed_narration"],
        snapshot=snap,
    )
    xml_out = prev["xml"]
    assert 'OBJVIEW="Invoice Voucher View"' in xml_out
    assert "<ISINVOICE>Yes</ISINVOICE>" in xml_out
    assert "<LEDGERENTRIES.LIST>" in xml_out
    assert "<ALLLEDGERENTRIES.LIST>" not in xml_out
    assert "<ALLINVENTORYENTRIES.LIST>" not in xml_out
    assert xml_out.index("<LEDGERNAME>Sundry Creditors</LEDGERNAME>") < xml_out.index("<LEDGERNAME>Purchases</LEDGERNAME>")
    assert '<BASICUSERDESCRIPTION.LIST TYPE="String">' in xml_out
    assert "<BASICUSERDESCRIPTION>Executive Laser Printer | 1 NOS @ 25000.00 = 25,000.00</BASICUSERDESCRIPTION>" in xml_out
    assert "<BASICUSERDESCRIPTION>Printer Ink Cartridge | 2 NOS @ 500.00 = 1,000.00</BASICUSERDESCRIPTION>" in xml_out

    # Plain accounting voucher without descriptions or inventory keeps Accounting Voucher View
    entries_no_desc = [{k: v for k, v in e.items() if k != "descriptions"} for e in entries]
    prev_plain = generate_voucher_xml_preview(
        company_name="Test Buyer Corp",
        source_doc_id="v_mix",
        voucher_type="Purchase",
        voucher_date="20250515",
        party_ledger="Sundry Creditors",
        ledger_entries=entries_no_desc,
        reference="MIX-101",
        narration="Plain voucher",
        snapshot=snap,
    )
    assert 'OBJVIEW="Accounting Voucher View"' in prev_plain["xml"]
    assert "<ISINVOICE>Yes</ISINVOICE>" not in prev_plain["xml"]
    assert "<ALLLEDGERENTRIES.LIST>" in prev_plain["xml"]

    # Backend fallback enriches missing descriptions (including when counter ledger is overridden)
    from engine.accounting_prep import enrich_ledger_entries_with_descriptions

    enriched = enrich_ledger_entries_with_descriptions(entries_no_desc, prop["ledger_rows"])
    assert any(e.get("descriptions") for e in enriched if not e.get("is_party_ledger"))

    # Does not touch stock-item vouchers
    unchanged_stock = enrich_ledger_entries_with_descriptions(
        entries_no_desc,
        prop["ledger_rows"],
        inventory_entries=[{"stock_item_name": "Executive Laser Printer", "amount": 25000.0}],
    )
    assert not any(e.get("descriptions") for e in unchanged_stock)

    # Does not overwrite explicit descriptions sent by frontend
    explicit = [dict(e, descriptions=["Custom line"]) if not e.get("is_party_ledger") else dict(e) for e in entries_no_desc]
    kept = enrich_ledger_entries_with_descriptions(explicit, prop["ledger_rows"])
    assert all(e["descriptions"] == ["Custom line"] for e in kept if not e.get("is_party_ledger"))






