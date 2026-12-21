from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.accounting_prep import prepare_accounting_proposal


def _client_snapshot(
    *,
    company_name: str = "Acme Precision Works Pvt Ltd",
    company_gstin: str = "33AAACA1234A1Z5",
    ledgers: list[dict] | None = None,
) -> dict:
    groups = [
        "Sundry Creditors",
        "Sundry Debtors",
        "Purchase Accounts",
        "Sales Accounts",
        "Direct Expenses",
        "Indirect Expenses",
        "Direct Incomes",
        "Indirect Incomes",
        "Bank Accounts",
        "Cash-in-Hand",
        "Duties & Taxes",
    ]
    default_ledgers = [
        {"ledger_name": "Alpha Components Pvt Ltd", "parent_group": "Sundry Creditors"},
        {"ledger_name": "Zenith Motors Ltd", "parent_group": "Sundry Debtors"},
        {"ledger_name": "Raw Material Purchases", "parent_group": "Purchase Accounts"},
        {"ledger_name": "Finished Goods Sales", "parent_group": "Sales Accounts"},
        {"ledger_name": "HDFC Current A/c", "parent_group": "Bank Accounts"},
        {"ledger_name": "Petty Cash", "parent_group": "Cash-in-Hand"},
        {"ledger_name": "Conveyance Expense", "parent_group": "Indirect Expenses"},
        {"ledger_name": "Consultancy Revenue", "parent_group": "Indirect Incomes"},
        {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
        {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
        {"ledger_name": "Input IGST 18%", "parent_group": "Duties & Taxes"},
        {"ledger_name": "Output CGST 9%", "parent_group": "Duties & Taxes"},
        {"ledger_name": "Output SGST 9%", "parent_group": "Duties & Taxes"},
        {"ledger_name": "Output IGST 18%", "parent_group": "Duties & Taxes"},
        {"ledger_name": "Freight Inward", "parent_group": "Direct Expenses"},
        {"ledger_name": "Discount Received", "parent_group": "Indirect Incomes"},
        {"ledger_name": "Round Off", "parent_group": "Indirect Expenses"},
    ]
    return {
        "company_name": company_name,
        "company_gstin": company_gstin,
        "ledgers": ledgers if ledgers is not None else default_ledgers,
        "voucher_types": [
            {"voucher_type_name": v, "is_active": True}
            for v in ("Purchase", "Sales", "Payment", "Receipt", "Contra", "Journal", "Debit Note", "Credit Note")
        ],
        "group_ancestors": {g: [g] for g in groups},
    }


class TestAccountingPrepClientCompatibility(unittest.TestCase):
    def _prep(self, doc: dict, snap: dict | None = None, **overrides) -> dict:
        return prepare_accounting_proposal(
            batch_id="b_test0001",
            file_id="f_test0001",
            doc=doc,
            snapshot=snap if snap is not None else _client_snapshot(),
            tally_cfg={"company_name": (snap or {}).get("company_name", "")},
            approved_mappings={"mappings": {}},
            **overrides,
        )

    def test_01_purchase_client_company_different_ledger_names(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "AC-101"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "2500.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertEqual(res["proposed_voucher_type"], "Purchase")
        self.assertTrue(res["is_balanced"])
        self.assertEqual(res["debit_total"], 2500.0)
        self.assertEqual(res["credit_total"], 2500.0)
        ledgers = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertIn("Raw Material Purchases", ledgers)
        self.assertEqual(ledgers["Raw Material Purchases"]["mapping"]["match_status"], "MATCHED")
        self.assertIn("Alpha Components Pvt Ltd", ledgers)
        self.assertEqual(ledgers["Alpha Components Pvt Ltd"]["mapping"]["match_status"], "MATCHED")

    def test_02_sales_client_company_different_ledger_names(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Zenith Motors Ltd"},
                {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "SLS-09"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "5000.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertEqual(res["proposed_voucher_type"], "Sales")
        self.assertTrue(res["is_balanced"])
        ledgers = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(ledgers["Zenith Motors Ltd"]["debit"], 5000.0)
        self.assertEqual(ledgers["Finished Goods Sales"]["credit"], 5000.0)

    def test_03_expense_payment_with_cash_ledger(self):
        doc = {
            "document_type": "Payment Voucher",
            "fields": [
                {"original_label": "Paid To", "generated_key": "paid_to", "raw_value": "Petty Cash"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "350.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Payment Voucher"},
        }
        res = self._prep(doc)
        self.assertEqual(res["proposed_voucher_type"], "Payment")
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Conveyance Expense"]["debit"], 350.0)
        self.assertEqual(by_led["Petty Cash"]["credit"], 350.0)
        self.assertEqual(by_led["Petty Cash"]["mapping"]["match_status"], "MATCHED")

    def test_04_payment_with_bank_ledger(self):
        doc = {
            "document_type": "Payment Voucher",
            "fields": [
                {"original_label": "Party", "generated_key": "party", "raw_value": "HDFC Current A/c"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "1200.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Payment Voucher"},
        }
        res = self._prep(doc)
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["HDFC Current A/c"]["credit"], 1200.0)
        self.assertEqual(by_led["HDFC Current A/c"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Conveyance Expense"]["debit"], 1200.0)

    def test_05_receipt_with_bank_ledger(self):
        doc = {
            "document_type": "Receipt Voucher",
            "fields": [
                {"original_label": "Party", "generated_key": "party", "raw_value": "HDFC Current A/c"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "4500.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Receipt Voucher"},
        }
        res = self._prep(doc)
        self.assertEqual(res["proposed_voucher_type"], "Receipt")
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["HDFC Current A/c"]["debit"], 4500.0)
        self.assertEqual(by_led["HDFC Current A/c"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Consultancy Revenue"]["credit"], 4500.0)

    def test_06_contra_between_cash_and_bank(self):
        doc = {
            "document_type": "Contra Voucher",
            "fields": [
                {"original_label": "Party", "generated_key": "party", "raw_value": "HDFC Current A/c"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "2000.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Contra Voucher"},
        }
        res = self._prep(doc)
        self.assertEqual(res["proposed_voucher_type"], "Contra")
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["HDFC Current A/c"]["debit"], 2000.0)
        self.assertEqual(by_led["Petty Cash"]["credit"], 2000.0)
        self.assertEqual(by_led["HDFC Current A/c"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Petty Cash"]["mapping"]["match_status"], "MATCHED")

    def test_07_purchase_with_cgst_and_sgst(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "1700.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "153.00"},
                {"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": "153.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "2006.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Input CGST 9%"]["debit"], 153.0)
        self.assertEqual(by_led["Input CGST 9%"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Input SGST 9%"]["debit"], 153.0)
        self.assertEqual(by_led["Input SGST 9%"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Alpha Components Pvt Ltd"]["credit"], 2006.0)

    def test_08_sales_with_cgst_and_sgst(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Zenith Motors Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "1000.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "90.00"},
                {"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": "90.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "1180.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertEqual(res["proposed_voucher_type"], "Sales")
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Output CGST 9%"]["credit"], 90.0)
        self.assertEqual(by_led["Output CGST 9%"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Output SGST 9%"]["credit"], 90.0)
        self.assertEqual(by_led["Output SGST 9%"]["mapping"]["match_status"], "MATCHED")
        self.assertEqual(by_led["Zenith Motors Ltd"]["debit"], 1180.0)

    def test_09_purchase_with_igst(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "1000.00"},
                {"original_label": "IGST @ 18%", "generated_key": "igst_18", "raw_value": "180.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "1180.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertTrue(res["is_balanced"])
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Input IGST 18%"]["debit"], 180.0)
        self.assertEqual(by_led["Input IGST 18%"]["mapping"]["match_status"], "MATCHED")

    def test_10_ambiguous_gst_ledger_mapping(self):
        snap = _client_snapshot(
            ledgers=[
                {"ledger_name": "Alpha Components Pvt Ltd", "parent_group": "Sundry Creditors"},
                {"ledger_name": "Raw Material Purchases", "parent_group": "Purchase Accounts"},
                {"ledger_name": "Input CGST 9% - TN", "parent_group": "Duties & Taxes"},
                {"ledger_name": "Input CGST 9% - KA", "parent_group": "Duties & Taxes"},
            ]
        )
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "1000.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "90.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "1090.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc, snap=snap)
        tax_rows = [r for r in res["ledger_rows"] if r.get("role") == "tax"]
        self.assertEqual(len(tax_rows), 1)
        self.assertEqual(tax_rows[0]["mapping"]["match_status"], "AMBIGUOUS")
        self.assertIsNone(tax_rows[0]["mapping"]["matched_ledger"])
        self.assertTrue(tax_rows[0]["mapping"]["requires_human_approval"])
        self.assertEqual(len(tax_rows[0]["mapping"]["alternative_candidates"]), 2)

    def test_11_freight_and_additional_charges(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "1000.00"},
                {"original_label": "Freight Charges", "generated_key": "freight_charges", "raw_value": "150.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "90.00"},
                {"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": "90.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "1330.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertTrue(res["is_balanced"])
        self.assertEqual(res["debit_total"], 1330.0)
        self.assertEqual(res["credit_total"], 1330.0)
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Freight Inward"]["debit"], 150.0)

    def test_12_discount_balanced(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "1000.00"},
                {"original_label": "Discount Received", "generated_key": "discount_received", "raw_value": "50.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "90.00"},
                {"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": "90.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "1130.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertTrue(res["is_balanced"])
        self.assertEqual(res["debit_total"], 1180.0)
        self.assertEqual(res["credit_total"], 1180.0)
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Discount Received"]["credit"], 50.0)
        self.assertEqual(by_led["Alpha Components Pvt Ltd"]["credit"], 1130.0)

    def test_13_round_off_positive_and_negative(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "100.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "9.30"},
                {"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": "9.30"},
                {"original_label": "Round Off", "generated_key": "round_off", "raw_value": "0.40"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "119.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertTrue(res["is_balanced"])
        self.assertEqual(res["debit_total"], 119.0)
        self.assertEqual(res["credit_total"], 119.0)
        by_led = {r["ledger"]: r for r in res["ledger_rows"]}
        self.assertEqual(by_led["Round Off"]["debit"], 0.4)

    def test_14_arithmetic_mismatch_blocks_unbalanced_entries(self):
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": "100.00"},
                {"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": "9.00"},
                {"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": "9.00"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "125.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc)
        self.assertTrue(res["arithmetic_blocked"])
        self.assertFalse(res["is_balanced"])
        self.assertEqual(res["ledger_rows"], [])
        self.assertTrue(any("Arithmetic mismatch" in e for e in res["accounting"]["validation_errors"]))
        # Original extracted totals remain preserved in interpretation
        self.assertEqual(res["accounting"]["total_amount"], "125.00")

    def test_15_no_compatible_counter_ledger_returns_unresolved(self):
        snap = _client_snapshot(
            ledgers=[
                {"ledger_name": "Alpha Components Pvt Ltd", "parent_group": "Sundry Creditors"},
            ]
        )
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "Acme Precision Works Pvt Ltd"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "500.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        res = self._prep(doc, snap=snap)
        counter_rows = [r for r in res["ledger_rows"] if not r.get("is_party_ledger")]
        self.assertEqual(len(counter_rows), 1)
        self.assertEqual(counter_rows[0]["mapping"]["match_status"], "UNMATCHED")
        self.assertTrue(counter_rows[0]["mapping"]["requires_human_approval"])
        self.assertTrue(len(res["unresolved_warnings"]) >= 1)

    def test_16_client_company_gstin_passed_into_interpretation(self):
        # Buyer name does NOT match company_name textually, only Buyer GSTIN matches snapshot company_gstin
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Components Pvt Ltd"},
                {"original_label": "Supplier GSTIN", "generated_key": "supplier_gstin", "raw_value": "29AABCS1429B1ZS"},
                {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": "APW Division Unit II"},
                {"original_label": "Buyer GSTIN", "generated_key": "buyer_gstin", "raw_value": "33AAACA1234A1Z5"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "02-Apr-2026"},
                {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "750.00"},
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "batches"
            snap_p = root / "snap.json"
            snap_p.write_text(json.dumps(_client_snapshot()), encoding="utf-8")
            res_dir = bdir / "b_gstin01" / "results"
            res_dir.mkdir(parents=True, exist_ok=True)
            (bdir / "b_gstin01" / "manifest.json").write_text(
                json.dumps({"batch_id": "b_gstin01", "status": "completed", "items": [{"index": 0, "file_id": "f_g1", "filename": "g.jpg", "status": "reviewed"}]}),
                encoding="utf-8",
            )
            (res_dir / "f_g1.json").write_text(json.dumps({"file_id": "f_g1", "extracted": doc}), encoding="utf-8")
            with patch.object(app_mod, "BATCHES_DIR", bdir), patch.object(bq_mod, "BATCHES_DIR", bdir), \
                 patch.object(app_mod, "TALLY_SNAPSHOT_PATH", snap_p), patch.object(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", root / "app.json"), \
                 patch.object(app_mod, "ACCOUNTING_DRAFTS_DIR", root / "drafts"), \
                 patch.object(app_mod, "_get_tally_settings", return_value={"company_name": "Acme Precision Works Pvt Ltd"}):
                client = TestClient(app_mod.app)
                r = client.post(
                    "/api/accounting/prepare",
                    json={"batch_id": "b_gstin01", "file_id": "f_g1", "counter_ledger_override": "Raw Material Purchases"},
                )
                self.assertEqual(r.status_code, 200)
                body = r.json()
                self.assertEqual(body["proposed_voucher_type"], "Purchase")
                self.assertEqual(body["tally_company_gstin"], "33AAACA1234A1Z5")
                self.assertEqual(body["accounting"]["party_role_provisional"], "client_is_buyer")

    def test_17_narration_skips_invoice_disclaimers_and_custom_tally_voucher_types_included(self):
        from engine.accounting_prep import _extract_narration_from_doc, get_tally_capabilities

        doc_disclaimer = {
            "fields": [
                {"original_label": "Notes", "generated_key": "notes", "raw_value": "This is Computer genarated bill Seal & Sign not required"},
            ]
        }
        self.assertEqual(_extract_narration_from_doc(doc_disclaimer, {}), "")

        doc_real = {
            "fields": [
                {"original_label": "Notes", "generated_key": "notes", "raw_value": "Annual broadband lease renewal for factory"},
            ]
        }
        self.assertEqual(_extract_narration_from_doc(doc_real, {}), "Annual broadband lease renewal for factory")

        snap = _client_snapshot()
        snap["voucher_types"] = [
            {"voucher_type_name": "Purchase", "underlying_type": "Purchase", "is_active": True, "affects_stock": False},
            {"voucher_type_name": "GST Purchase", "underlying_type": "Purchase", "is_active": True, "affects_stock": False},
            {"voucher_type_name": "Attendance", "underlying_type": "Attendance", "is_active": False, "affects_stock": False},
        ]
        caps = get_tally_capabilities(snap, "Purchase")
        self.assertEqual(caps["active_voucher_types"], ["Purchase", "GST Purchase"])
        self.assertEqual(caps["total_voucher_types_count"], 3)

        doc_margin_note = {
            "fields": [
                {"section": "Handwritten Notes Top", "original_label": "Note", "field_key": "note", "raw_value": "RLTS - Malva", "uncertain": True, "mapping_status": "uncertain"},
            ]
        }
        self.assertEqual(_extract_narration_from_doc(doc_margin_note, {}), "")


if __name__ == "__main__":
    unittest.main()
