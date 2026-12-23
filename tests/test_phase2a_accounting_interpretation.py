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

