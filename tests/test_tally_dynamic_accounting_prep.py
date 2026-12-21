from __future__ import annotations

from datetime import datetime, timezone
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
from engine.accounting_prep import (
    generate_voucher_xml_preview,
    get_tally_capabilities,
    prepare_accounting_proposal,
)
from engine.transaction_grouping import consolidate_transaction_pages

_TALLY_POC = Path(__file__).resolve().parent.parent / "tally_integration_poc"
if str(_TALLY_POC) not in sys.path:
    sys.path.insert(0, str(_TALLY_POC))

from ledger_mapper import map_stock_item_name, map_unit_name  # noqa: E402


def _sample_inventory_snapshot() -> dict:
    return {
        "company_name": "Client Inventory Co",
        "company_gstin": "33AACCR8740B1ZP",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "groups": [
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Purchase Accounts", "parent_group": "Primary"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
            {"group_name": "Bank Accounts", "parent_group": "Current Assets"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities"],
            "Purchase Accounts": ["Purchase Accounts"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities"],
            "Bank Accounts": ["Bank Accounts", "Current Assets"],
        },
        "ledgers": [
            {"ledger_name": "Alpha Suppliers", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
            {"ledger_name": "Local Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST @ 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "HDFC Bank", "parent_group": "Bank Accounts"},
        ],
        "voucher_types": [
            {"voucher_type_name": "Purchase", "underlying_type": "Purchase", "is_active": True, "affects_stock": True},
            {"voucher_type_name": "Payment", "underlying_type": "Payment", "is_active": True, "affects_stock": False},
            {"voucher_type_name": "Journal", "underlying_type": "Journal", "is_active": True, "affects_stock": False},
        ],
        "units": [
            {"unit_name": "Nos", "formal_name": "Numbers"},
            {"unit_name": "Mtr", "formal_name": "Meters"},
        ],
        "stock_items": [
            {"stock_item_name": "Shielded Wire 2C", "parent_group": "Wires", "base_units": "Mtr"},
            {"stock_item_name": "Toner Cartridge 2870", "parent_group": "Consumables", "base_units": "Nos"},
        ],
    }


class TestTallyDynamicAccountingPrep(unittest.TestCase):
    def test_1_tally_capabilities_vary_by_voucher_type_and_inventory(self):
        inv_snap = _sample_inventory_snapshot()
        cap_purch = get_tally_capabilities(inv_snap, "Purchase", has_tax_lines=True)
        self.assertTrue(cap_purch["has_inventory"])
        self.assertEqual(cap_purch["inventory_mode"], "inventory")
        self.assertTrue(cap_purch["gst_enabled"])
        self.assertEqual(cap_purch["active_voucher_types"], ["Purchase", "Payment", "Journal"])
        self.assertTrue(any(f["key"] == "inventory_items" and f["enabled"] for f in cap_purch["dynamic_fields"]))

        cap_pay = get_tally_capabilities(inv_snap, "Payment", has_tax_lines=False)
        self.assertFalse(cap_pay["gst_enabled"])
        self.assertFalse(cap_pay["voucher_affects_stock"])
        self.assertFalse(any(f["key"] == "inventory_items" for f in cap_pay["dynamic_fields"]))

    def test_2_stock_item_and_unit_confidence_matching_never_invents_or_auto_approves_fuzzy(self):
        snap = _sample_inventory_snapshot()
        exact = map_stock_item_name("Shielded Wire 2C", snap)
        self.assertEqual(exact["match_status"], "MATCHED")
        self.assertFalse(exact["requires_human_approval"])

        norm = map_stock_item_name("  toner cartridge 2870 ", snap)
        self.assertEqual(norm["match_status"], "MATCHED")

        fuzzy = map_stock_item_name("Toner Cartridge 287", snap)
        self.assertEqual(fuzzy["match_status"], "FUZZY_REVIEW")
        self.assertTrue(fuzzy["requires_human_approval"])

        unmatched = map_stock_item_name("Completely Unknown Item", snap)
        self.assertEqual(unmatched["match_status"], "UNMATCHED")

        u_norm = map_unit_name("Numbers", snap)
        self.assertEqual(u_norm["match_status"], "MATCHED")
        self.assertEqual(u_norm["matched_unit"], "Nos")

        no_stock = map_stock_item_name("Anything", {"stock_items": []})
        self.assertEqual(no_stock["match_status"], "NO_STOCK_MASTERS")

    def test_3_prepare_proposal_maps_stock_items_and_generates_xml_preview(self):
        snap = _sample_inventory_snapshot()
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"section": "Header", "original_label": "Supplier Name", "raw_value": "Alpha Suppliers"},
                {"section": "Header", "original_label": "Supplier GSTIN", "raw_value": "33CVQPS5316G2Z9"},
                {"section": "Header", "original_label": "Invoice No", "raw_value": "INV-101"},
                {"section": "Header", "original_label": "Dated", "raw_value": "20-Aug-2025"},
                {"section": "Totals", "original_label": "Sub Total", "raw_value": "1000.00"},
                {"section": "Totals", "original_label": "CGST @ 9%", "raw_value": "90.00"},
                {"section": "Totals", "original_label": "SGST @ 9%", "raw_value": "90.00"},
                {"section": "Totals", "original_label": "Grand Total", "raw_value": "1180.00"},
            ],
            "tables": [
                {
                    "table_name": "Line Items",
                    "headers": ["Description", "HSN", "Qty", "Unit", "Rate", "Amount"],
                    "rows": [["Shielded Wire 2C", "8544", "10", "Meters", "100.00", "1000.00"]],
                }
            ],
        }
        prop = prepare_accounting_proposal(
            batch_id="b_dyn1",
            file_id="v_dyn1",
            doc=doc,
            snapshot=snap,
            tally_cfg={"company_name": "Client Inventory Co"},
            approved_mappings={},
            voucher_type_override="Purchase",
        )
        self.assertTrue(prop["can_confirm"])
        self.assertEqual(len(prop["stock_item_rows"]), 1)
        self.assertEqual(prop["stock_item_rows"][0]["stock_item_mapping"]["match_status"], "MATCHED")
        self.assertEqual(prop["stock_item_rows"][0]["unit_mapping"]["matched_unit"], "Mtr")

        client = TestClient(app_mod.app)
        entries = [
            {
                "ledger_name": r["ledger"],
                "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
                "is_party_ledger": bool(r["is_party_ledger"]),
                "amount": -abs(r["debit"]) if r["debit"] > 0 else abs(r["credit"]),
            }
            for r in prop["ledger_rows"]
        ]
        with patch.object(app_mod, "load_tally_snapshot", return_value=snap):
            r_xml = client.post(
                "/api/accounting/xml-preview",
                json={
                    "batch_id": "b_dyn1",
                    "file_id": "v_dyn1",
                    "voucher_type": "Purchase",
                    "voucher_date": "20250820",
                    "party_ledger": "Alpha Suppliers",
                    "reference": "INV-101",
                    "narration": "Purchase - Alpha Suppliers",
                    "ledger_entries": entries,
                },
            )
            self.assertEqual(r_xml.status_code, 200)
            body = r_xml.json()
            self.assertTrue(body["voucher_uid"].startswith("VOCR-"))
            self.assertIn("<SVCURRENTCOMPANY>Client Inventory Co</SVCURRENTCOMPANY>", body["xml"])
            self.assertIn("<LEDGERNAME>Alpha Suppliers</LEDGERNAME>", body["xml"])

            # Unbalanced entries rejected with 400
            r_bad = client.post(
                "/api/accounting/xml-preview",
                json={
                    "batch_id": "b_dyn1",
                    "file_id": "v_dyn1",
                    "voucher_type": "Purchase",
                    "voucher_date": "20250820",
                    "party_ledger": "Alpha Suppliers",
                    "ledger_entries": entries[:1],
                },
            )
            self.assertEqual(r_bad.status_code, 400)

    def test_4_vouchers_11_20_dynamic_prep_and_xml_preview(self):
        ref_dir = Path("data/reference_datasets/vouchers_11_20")
        snap_path = Path("tally_integration_poc/output/master_snapshot.json")
        if not (ref_dir / "manifest.json").exists() or not snap_path.exists():
            self.skipTest("vouchers_11_20 or synced master_snapshot.json not present")

        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        expected = json.loads((ref_dir / "expected_transactions.json").read_text(encoding="utf-8"))

        balanced_xml_count = 0
        for tx in expected:
            docs = [
                json.loads((ref_dir / "pages" / f"page_{pno:04d}.json").read_text(encoding="utf-8"))["extracted"]
                for pno in tx["pages"]
            ]
            cons = docs[0] if len(docs) == 1 else consolidate_transaction_pages(docs, document_id=tx["transaction_id"])
            prop = prepare_accounting_proposal(
                batch_id="ref_vouchers_11_20",
                file_id=tx["transaction_id"],
                doc=cons,
                snapshot=snap,
                tally_cfg={"company_name": snap["company_name"]},
                approved_mappings={},
                voucher_type_override="Purchase",
            )
            self.assertEqual(prop["tally_capabilities"]["inventory_mode"], "accounting_only")
            if prop["is_balanced"] and prop["proposed_date"] and len(prop["ledger_rows"]) >= 2:
                entries = [
                    {
                        "ledger_name": r["ledger"] or "Unmapped",
                        "is_deemed_positive": "Yes" if r["debit"] > 0 else "No",
                        "is_party_ledger": bool(r["is_party_ledger"]),
                        "amount": -abs(r["debit"]) if r["debit"] > 0 else abs(r["credit"]),
                    }
                    for r in prop["ledger_rows"]
                    if r["debit"] > 0 or r["credit"] > 0
                ]
                xp = generate_voucher_xml_preview(
                    company_name=snap["company_name"],
                    source_doc_id=f"ref__{tx['transaction_id']}",
                    voucher_type=prop["proposed_voucher_type"],
                    voucher_date=prop["proposed_date"],
                    party_ledger=prop["proposed_party"] or "Unmapped",
                    ledger_entries=entries,
                    narration=prop["proposed_narration"],
                )
                self.assertIn("<ENVELOPE>", xp["xml"])
                balanced_xml_count += 1
        self.assertEqual(balanced_xml_count, 10)

    def test_5_duplicate_tax_dedup_across_total_tax_column_and_item_plus_field_taxes(self):
        from engine.accounting import interpret_and_validate_accounting

        # Pattern A (T13): HSN Tax Summary has Total Tax Amount column alongside CGST/SGST fields
        doc_a = {
            "document_type": "Tax Invoice",
            "fields": [
                {"section": "Header", "original_label": "Supplier Name", "raw_value": "Vendor A"},
                {"section": "Header", "original_label": "Invoice No", "raw_value": "A-1"},
                {"section": "Header", "original_label": "Dated", "raw_value": "30-Jul-25"},
                {"section": "Summary", "original_label": "CGST 9%", "raw_value": "450.00"},
                {"section": "Summary", "original_label": "SGST 9%", "raw_value": "450.00"},
                {"section": "Summary", "original_label": "Grand Total", "raw_value": "5900.00"},
            ],
            "tables": [
                {
                    "table_name": "Tax Summary",
                    "headers": ["Taxable Value", "CGST Rate", "CGST Amount", "SGST Rate", "SGST Amount", "Total Tax Amount"],
                    "rows": [["5000.00", "9%", "450.00", "9%", "450.00", "900.00"]],
                }
            ],
        }
        res_a = interpret_and_validate_accounting(doc_a)
        self.assertEqual(float(res_a["total_tax"]), 900.00)
        self.assertEqual(res_a["reconciliation"]["status"], "matched")

        # Pattern B (T15): Per-item CGST/SGST columns sum to same total as summary CGST/SGST fields
        doc_b = {
            "document_type": "Tax Invoice",
            "fields": [
                {"section": "Header", "original_label": "Supplier Name", "raw_value": "Vendor B"},
                {"section": "Header", "original_label": "Invoice No", "raw_value": "B-1"},
                {"section": "Header", "original_label": "Dated", "raw_value": "31-Jul-25"},
                {"section": "Summary", "original_label": "Sub Total", "raw_value": "8700.00"},
                {"section": "Summary", "original_label": "CGST9 (9%)", "raw_value": "783.00"},
                {"section": "Summary", "original_label": "SGST9 (9%)", "raw_value": "783.00"},
                {"section": "Summary", "original_label": "Total", "raw_value": "10266.00"},
            ],
            "tables": [
                {
                    "table_name": "Line Items",
                    "headers": ["#", "Item", "Qty", "Rate", "CGST %", "CGST Amt", "SGST %", "SGST Amt", "Amount"],
                    "rows": [
                        ["1", "Wire", "200", "42", "9%", "756.00", "9%", "756.00", "8400.00"],
                        ["2", "Shipping", "1", "300", "9%", "27.00", "9%", "27.00", "300.00"],
                    ],
                }
            ],
        }
        res_b = interpret_and_validate_accounting(doc_b)
        self.assertEqual(float(res_b["total_tax"]), 1566.00)
        self.assertEqual(res_b["reconciliation"]["status"], "matched")


if __name__ == "__main__":
    unittest.main()
