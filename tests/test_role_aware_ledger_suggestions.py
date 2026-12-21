from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
from engine.accounting_prep import (
    compatible_ledgers_for_role,
    get_compatible_ledgers_by_role,
    prepare_accounting_proposal,
)
from tally_integration_poc.ledger_mapper import load_approved_mappings, map_ledger_name, save_approved_mapping


def _full_snapshot(*, include_tax: bool = True, include_settlement: bool = True) -> dict:
    ledgers = [
        {"ledger_name": "Unique Copiers & Services", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
        {"ledger_name": "Zenith Customer Ltd", "parent_group": "Sundry Debtors", "gstin": "29ABCDE1234F1Z5"},
        {"ledger_name": "Local Purchases", "parent_group": "Purchase Accounts"},
        {"ledger_name": "Office Expenses", "parent_group": "Indirect Expenses"},
        {"ledger_name": "Consultancy Sales", "parent_group": "Sales Accounts"},
        {"ledger_name": "Round Off", "parent_group": "Indirect Expenses"},
    ]
    if include_tax:
        ledgers.extend([
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
        ])
    if include_settlement:
        ledgers.extend([
            {"ledger_name": "HDFC Bank", "parent_group": "Bank Accounts"},
            {"ledger_name": "Petty Cash", "parent_group": "Cash-in-Hand"},
        ])
    return {
        "company_name": "Client Demo Co",
        "synced_at": "2026-12-16T00:00:00+00:00",
        "groups": [
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Sundry Debtors", "parent_group": "Current Assets"},
            {"group_name": "Purchase Accounts", "parent_group": "Direct Expenses"},
            {"group_name": "Indirect Expenses", "parent_group": "Primary"},
            {"group_name": "Sales Accounts", "parent_group": "Direct Incomes"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
            {"group_name": "Bank Accounts", "parent_group": "Current Assets"},
            {"group_name": "Cash-in-Hand", "parent_group": "Current Assets"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities"],
            "Sundry Debtors": ["Sundry Debtors", "Current Assets"],
            "Purchase Accounts": ["Purchase Accounts", "Direct Expenses"],
            "Indirect Expenses": ["Indirect Expenses", "Primary"],
            "Sales Accounts": ["Sales Accounts", "Direct Incomes"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities"],
            "Bank Accounts": ["Bank Accounts", "Current Assets"],
            "Cash-in-Hand": ["Cash-in-Hand", "Current Assets"],
        },
        "ledgers": ledgers,
        "voucher_types": [
            {"voucher_type_name": "Purchase", "parent": "Purchase", "is_active": True},
            {"voucher_type_name": "Sales", "parent": "Sales", "is_active": True},
            {"voucher_type_name": "Payment", "parent": "Payment", "is_active": True},
        ],
    }


def _f(label: str, key: str, raw: str) -> dict:
    return {
        "section": "Header",
        "original_label": label,
        "generated_key": key,
        "raw_value": raw,
        "normalized_value": raw,
        "mapping_status": "mapped",
        "validation_errors": [],
        "review_required": False,
    }


class TestRoleAwareLedgerSuggestions(unittest.TestCase):
    def test_role_filtering_for_purchase_sales_and_payment(self):
        snap = _full_snapshot()

        p_roles = get_compatible_ledgers_by_role(snap, "Purchase")
        self.assertEqual(p_roles["party"], ["Unique Copiers & Services"])
        self.assertEqual(p_roles["tax"], ["Input CGST 9%", "Input SGST 9%"])
        self.assertIn("Local Purchases", p_roles["expense_or_purchase"])
        self.assertIn("Office Expenses", p_roles["expense_or_purchase"])
        self.assertIn("Round Off", p_roles["round_off"])
        # Tax excludes party and expense ledgers
        self.assertNotIn("Unique Copiers & Services", p_roles["tax"])
        self.assertNotIn("Local Purchases", p_roles["tax"])
        # Party excludes tax and settlement ledgers
        self.assertNotIn("Input CGST 9%", p_roles["party"])
        self.assertNotIn("HDFC Bank", p_roles["party"])

        s_roles = get_compatible_ledgers_by_role(snap, "Sales")
        self.assertEqual(s_roles["party"], ["Zenith Customer Ltd"])
        self.assertEqual(s_roles["income_or_sales"], ["Consultancy Sales"])

        pay_roles = get_compatible_ledgers_by_role(snap, "Payment")
        self.assertEqual(pay_roles["settlement"], ["HDFC Bank", "Petty Cash"])
        self.assertNotIn("Unique Copiers & Services", pay_roles["settlement"])
        self.assertNotIn("Input CGST 9%", pay_roles["settlement"])

    def test_empty_compatible_ledgers_for_missing_tax_and_settlement(self):
        snap_no_tax = _full_snapshot(include_tax=False, include_settlement=False)
        self.assertEqual(compatible_ledgers_for_role(snap_no_tax, "Purchase", "tax"), [])
        self.assertEqual(compatible_ledgers_for_role(snap_no_tax, "Payment", "settlement"), [])

        doc = {
            "document_id": "d_empty_tax",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "197"),
                _f("Dated", "dated", "2025-08-20"),
                _f("Seller Name", "seller_name", "Unique Copiers & Services"),
                _f("Seller GSTIN", "seller_gstin", "33CVQPS5316G2Z9"),
                _f("CGST 9%", "cgst", "153.00"),
                _f("Total Amount", "total_amount", "1853.00"),
            ],
            "tables": [{"headers": ["Description", "Qty", "Rate", "Amount"], "rows": [["Item", "1", "1700.00", "1700.00"]]}],
        }
        prop = prepare_accounting_proposal(
            batch_id="b1",
            file_id="f1",
            doc=doc,
            snapshot=snap_no_tax,
            tally_cfg={"company_name": "Client Demo Co"},
            approved_mappings={},
            voucher_type_override="Purchase",
        )
        tax_rows = [r for r in prop["ledger_rows"] if r["role_tag"] == "tax"]
        self.assertEqual(len(tax_rows), 1)
        self.assertEqual(tax_rows[0]["compatible_ledgers"], [])

    def test_frontend_uses_per_row_datalist_and_role_tag_priority(self):
        js_text = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn("tallyLedgerOptions_${idx}", js_text)
        self.assertIn("No compatible Tally ledgers found for role", js_text)
        self.assertIn(
            'role: row.role_tag || row.role || (row.is_party_ledger ? "party" : "expense_or_purchase")',
            js_text,
        )

    def test_backend_rejects_incompatible_selection_even_if_bypassing_ui(self):
        snap = _full_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            ap = Path(tmp) / "approved.json"
            with (
                patch.object(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", ap),
                patch.object(app_mod, "load_tally_snapshot", return_value=snap),
            ):
                client = TestClient(app_mod.app)
                bad = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "CGST",
                    "target_ledger": "HDFC Bank",
                    "voucher_type": "Purchase",
                    "role": "tax",
                })
                self.assertEqual(bad.status_code, 400)

    def test_gstin_and_approved_mapping_regression_preserved(self):
        snap = _full_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            ap = Path(tmp) / "approved.json"
            save_approved_mapping(
                company_name="Client Demo Co",
                extracted_name="Vendor Alias",
                target_ledger="Unique Copiers & Services",
                role="party",
                approved_path=ap,
            )
            approved = load_approved_mappings(ap)
            r1 = map_ledger_name(
                extracted_name="Vendor Alias",
                snapshot=snap,
                voucher_type="Purchase",
                role="party",
                approved_mappings=approved,
            )
            self.assertEqual(r1["match_status"], "MATCHED")
            self.assertEqual(r1["match_method"], "approved_mapping")

            r2 = map_ledger_name(
                extracted_name="M/s. Unique Copiers & Services",
                extracted_gstin="33CVQPS5316G2Z9",
                snapshot=snap,
                voucher_type="Purchase",
                role="party",
            )
            self.assertEqual(r2["match_status"], "MATCHED")
            self.assertEqual(r2["match_method"], "gstin_exact")
