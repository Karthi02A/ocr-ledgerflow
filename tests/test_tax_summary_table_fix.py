from __future__ import annotations

import unittest
from decimal import Decimal

from engine.accounting import interpret_and_validate_accounting
from engine.accounting_prep import prepare_accounting_proposal


def _f(label: str, key: str, raw: str, norm=None, section: str = "Header") -> dict:
    return {
        "section": section,
        "original_label": label,
        "generated_key": key,
        "raw_value": raw,
        "normalized_value": raw if norm is None else norm,
        "mapping_status": "mapped",
        "validation_errors": [],
        "review_required": False,
    }


def _make_snapshot() -> dict:
    return {
        "company_name": "Synthetic Client Co",
        "synced_at": "2026-12-16T00:00:00+00:00",
        "groups": [
            {"name": "Sundry Creditors", "parent": "Current Liabilities"},
            {"name": "Purchase Accounts", "parent": "Direct Expenses"},
            {"name": "Duties & Taxes", "parent": "Current Liabilities"},
        ],
        "ledgers": [
            {"ledger_name": "Vendor Alpha", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Local Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input IGST 18%", "parent_group": "Duties & Taxes"},
        ],
        "voucher_types": [{"voucher_type_name": "Purchase", "parent": "Purchase", "is_active": True}],
    }


class TestTaxSummaryTableFix(unittest.TestCase):
    def test_headerless_tax_summary_table_with_service_charge_and_field_taxes(self):
        """Reproduces headerless HSN tax summary + numbered service charge + field_taxes."""
        doc = {
            "document_id": "syn_inv_1",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-901"),
                _f("Dated", "dated", "20-Aug-2025", "2025-08-20"),
                _f("Seller Name", "seller_name", "Vendor Alpha"),
                _f("Buyer Name", "buyer_name", "Synthetic Client Co"),
                _f("OUTPUT CGST @ 9%", "output_cgst_9", "153.00", 153.0, section="Summary"),
                _f("OUTPUT SGST @ 9%", "output_sgst_9", "153.00", 153.0, section="Summary"),
                _f("Total Amount", "total_amount", "2,006.00", 2006.0, section="Summary"),
                _f("Amount in Words", "amount_in_words", "Two Thousand and Six Only", section="Summary"),
            ],
            "tables": [
                {
                    "table_name": "Table 1",
                    "headers": None,
                    "rows": [
                        ["1", "Hardware Refill", "8443", "1", "1200.00", "", "", "1,200.00"],
                        ["2", "Service Charge", "", "1", "500.00", "", "", "500.00"],
                    ],
                },
                {
                    "table_name": "Table 2",
                    "headers": None,
                    "rows": [
                        ["8443", "1,700.00", "9%", "153.00", "9%", "153.00"],
                        ["Total", "1,700.00", "", "153.00", "", "153.00"],
                    ],
                },
            ],
        }
        res = interpret_and_validate_accounting(doc, client_company_name="Synthetic Client Co")
        self.assertEqual(res["subtotal_taxable"], "1700.00")
        self.assertEqual(res["total_tax"], "306.00")
        self.assertEqual(res["total_charges"], "0.00")
        self.assertEqual(res["total_amount"], "2006.00")
        self.assertEqual(res["reconciliation"]["status"], "matched")
        self.assertEqual(res["reconciliation"]["expected_total"], "2006.00")
        self.assertEqual(len(res["line_items"]), 2)
        self.assertEqual(res["validation_errors"], [])

    def test_explicit_header_tax_summary_table(self):
        doc = {
            "document_id": "syn_inv_2",
            "document_type": "Tax Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-902"),
                _f("Dated", "dated", "2025-09-01"),
                _f("Seller Name", "seller_name", "Vendor Alpha"),
                _f("Buyer Name", "buyer_name", "Synthetic Client Co"),
                _f("Total Amount", "total_amount", "1180.00"),
            ],
            "tables": [
                {
                    "table_name": "Items",
                    "headers": ["Description", "HSN", "Qty", "Rate", "Amount"],
                    "rows": [["Printer Cartridge", "8443", "2", "500.00", "1000.00"]],
                },
                {
                    "table_name": "Tax Summary",
                    "headers": ["HSN", "Taxable Value", "CGST 9%", "SGST 9%"],
                    "rows": [
                        ["8443", "1000.00", "90.00", "90.00"],
                        ["Total", "1000.00", "90.00", "90.00"],
                    ],
                },
            ],
        }
        res = interpret_and_validate_accounting(doc, client_company_name="Synthetic Client Co")
        self.assertEqual(res["subtotal_taxable"], "1000.00")
        self.assertEqual(res["total_tax"], "180.00")
        self.assertEqual(res["reconciliation"]["status"], "matched")
        self.assertEqual(len(res["line_items"]), 1)

    def test_item_table_with_gst_percentage_column_preserved(self):
        """Item table with a GST% column must NOT be misclassified as a tax summary table."""
        doc = {
            "document_id": "syn_inv_3",
            "document_type": "Tax Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-903"),
                _f("Dated", "dated", "2025-09-02"),
                _f("Seller Name", "seller_name", "Vendor Alpha"),
                _f("Buyer Name", "buyer_name", "Synthetic Client Co"),
                _f("CGST", "cgst", "90.00"),
                _f("SGST", "sgst", "90.00"),
                _f("Total Amount", "total_amount", "1180.00"),
            ],
            "tables": [
                {
                    "table_name": "Table 1",
                    "headers": None,
                    "rows": [
                        ["1", "Toner Drum", "8443", "1", "1000.00", "18%", "1000.00"],
                    ],
                }
            ],
        }
        res = interpret_and_validate_accounting(doc, client_company_name="Synthetic Client Co")
        self.assertEqual(len(res["line_items"]), 1)
        self.assertEqual(res["subtotal_taxable"], "1000.00")
        self.assertEqual(res["total_tax"], "180.00")
        self.assertEqual(res["reconciliation"]["status"], "matched")

    def test_igst_headerless_tax_summary_invoice(self):
        doc = {
            "document_id": "syn_inv_4",
            "document_type": "Tax Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-904"),
                _f("Dated", "dated", "2025-09-03"),
                _f("Seller Name", "seller_name", "Vendor Alpha"),
                _f("Buyer Name", "buyer_name", "Synthetic Client Co"),
                _f("IGST @ 18%", "igst_18", "360.00"),
                _f("Total Amount", "total_amount", "2360.00"),
            ],
            "tables": [
                {
                    "table_name": "Table 1",
                    "headers": None,
                    "rows": [["1", "Annual Maintenance", "9987", "1", "2000.00", "2000.00"]],
                },
                {
                    "table_name": "Table 2",
                    "headers": None,
                    "rows": [
                        ["9987", "2,000.00", "18%", "360.00"],
                        ["Total", "2,000.00", "", "360.00"],
                    ],
                },
            ],
        }
        res = interpret_and_validate_accounting(doc, client_company_name="Synthetic Client Co")
        self.assertEqual(res["subtotal_taxable"], "2000.00")
        self.assertEqual(res["total_tax"], "360.00")
        self.assertEqual(len(res["line_items"]), 1)
        self.assertEqual(res["reconciliation"]["status"], "matched")

    def test_multiple_genuine_line_items_and_no_tax_summary_table(self):
        doc = {
            "document_id": "syn_inv_5",
            "document_type": "Tax Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-905"),
                _f("Dated", "dated", "2025-09-04"),
                _f("Seller Name", "seller_name", "Vendor Alpha"),
                _f("Buyer Name", "buyer_name", "Synthetic Client Co"),
                _f("CGST 9%", "cgst", "135.00"),
                _f("SGST 9%", "sgst", "135.00"),
                _f("Total Amount", "total_amount", "1770.00"),
            ],
            "tables": [
                {
                    "table_name": "Items",
                    "headers": ["Description", "Qty", "Rate", "Amount"],
                    "rows": [
                        ["Paper Reams", "5", "200.00", "1000.00"],
                        ["Binding Clips", "10", "50.00", "500.00"],
                    ],
                }
            ],
        }
        res = interpret_and_validate_accounting(doc, client_company_name="Synthetic Client Co")
        self.assertEqual(len(res["line_items"]), 2)
        self.assertEqual(res["subtotal_taxable"], "1500.00")
        self.assertEqual(res["total_tax"], "270.00")
        self.assertEqual(res["reconciliation"]["status"], "matched")

    def test_accounting_preparation_reconciles_with_master_snapshot(self):
        doc = {
            "document_id": "syn_inv_prep",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-906"),
                _f("Dated", "dated", "20-Aug-2025", "2025-08-20"),
                _f("Seller Name", "seller_name", "Vendor Alpha"),
                _f("Buyer Name", "buyer_name", "Synthetic Client Co"),
                _f("OUTPUT CGST @ 9%", "output_cgst_9", "153.00", 153.0),
                _f("OUTPUT SGST @ 9%", "output_sgst_9", "153.00", 153.0),
                _f("Total Amount", "total_amount", "2006.00", 2006.0),
            ],
            "tables": [
                {
                    "table_name": "Table 1",
                    "headers": None,
                    "rows": [
                        ["1", "Hardware Refill", "8443", "1", "1200.00", "", "", "1200.00"],
                        ["2", "Service Charge", "", "1", "500.00", "", "", "500.00"],
                    ],
                },
                {
                    "table_name": "Table 2",
                    "headers": None,
                    "rows": [
                        ["8443", "1,700.00", "9%", "153.00", "9%", "153.00"],
                        ["Total", "1,700.00", "", "153.00", "", "153.00"],
                    ],
                },
            ],
        }
        result = prepare_accounting_proposal(
            batch_id="b_syn",
            file_id="v_syn",
            doc=doc,
            snapshot=_make_snapshot(),
            tally_cfg={"company_name": "Synthetic Client Co"},
            approved_mappings={},
            voucher_type_override="Purchase",
        )
        self.assertEqual(result["debit_total"], 2006.0)
        self.assertEqual(result["credit_total"], 2006.0)
        self.assertTrue(result["is_balanced"])
        self.assertEqual(result["blocking_errors"], [])
