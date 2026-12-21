from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
from engine.accounting_prep import prepare_accounting_proposal, validate_and_save_manual_mapping
from tally_integration_poc.ledger_mapper import load_approved_mappings


def _snapshot() -> dict:
    return {
        "company_name": "Client Demo Co",
        "synced_at": "2026-12-16T00:00:00+00:00",
        "groups": [
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Purchase Accounts", "parent_group": "Direct Expenses"},
            {"group_name": "Indirect Expenses", "parent_group": "Primary"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
            {"group_name": "Bank Accounts", "parent_group": "Current Assets"},
            {"group_name": "Cash-in-Hand", "parent_group": "Current Assets"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities"],
            "Purchase Accounts": ["Purchase Accounts", "Direct Expenses"],
            "Indirect Expenses": ["Indirect Expenses", "Primary"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities"],
            "Bank Accounts": ["Bank Accounts", "Current Assets"],
            "Cash-in-Hand": ["Cash-in-Hand", "Current Assets"],
        },
        "ledgers": [
            {"ledger_name": "Acme Traders", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Material Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Rounding Adjustment", "parent_group": "Indirect Expenses"},
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "HDFC Bank", "parent_group": "Bank Accounts"},
            {"ledger_name": "Petty Cash", "parent_group": "Cash-in-Hand"},
        ],
        "voucher_types": [
            {"voucher_type_name": "Purchase", "parent": "Purchase", "is_active": True},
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


class TestLedgerMappingApproval(unittest.TestCase):
    def test_frontend_uses_role_tag_first(self):
        js_text = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn(
            'role: row.role_tag || row.role || (row.is_party_ledger ? "party" : "expense_or_purchase")',
            js_text,
        )

    def test_cgst_sgst_supplier_purchase_settlement_roundoff_and_rejection(self):
        snap = _snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            approved_path = Path(tmp) / "approved_mappings.json"

            with (
                patch.object(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", approved_path),
                patch.object(app_mod, "load_tally_snapshot", return_value=snap),
            ):
                client = TestClient(app_mod.app)

                # 1. CGST & SGST approval (role="tax")
                r_cgst = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "CGST",
                    "target_ledger": "Input CGST 9%",
                    "voucher_type": "Purchase",
                    "role": "tax",
                })
                self.assertEqual(r_cgst.status_code, 200)
                self.assertEqual(r_cgst.json()["mapping"]["target_ledger"], "Input CGST 9%")

                r_sgst = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "SGST",
                    "target_ledger": "Input SGST 9%",
                    "voucher_type": "Purchase",
                    "role": "tax",
                })
                self.assertEqual(r_sgst.status_code, 200)

                # 2. Supplier approval (role="party")
                r_party = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "M/s. Acme Global",
                    "target_ledger": "Acme Traders",
                    "voucher_type": "Purchase",
                    "role": "party",
                })
                self.assertEqual(r_party.status_code, 200)

                # 3. Purchase / expense approval (role="expense_or_purchase")
                r_exp = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "Consumables",
                    "target_ledger": "Material Purchases",
                    "voucher_type": "Purchase",
                    "role": "expense_or_purchase",
                })
                self.assertEqual(r_exp.status_code, 200)

                # 4. Settlement approval (role="settlement")
                r_set = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "Bank Transfer",
                    "target_ledger": "HDFC Bank",
                    "voucher_type": "Payment",
                    "role": "settlement",
                })
                self.assertEqual(r_set.status_code, 200)

                # 5. Round-off approval (role="round_off")
                r_rnd = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "Round Off",
                    "target_ledger": "Rounding Adjustment",
                    "voucher_type": "Purchase",
                    "role": "round_off",
                })
                self.assertEqual(r_rnd.status_code, 200)

                # 6. Incompatible ledger rejection (Duties & Taxes rejected for party; Bank rejected for tax)
                r_bad1 = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "CGST",
                    "target_ledger": "Input CGST 9%",
                    "voucher_type": "Purchase",
                    "role": "expense_or_purchase",
                })
                self.assertEqual(r_bad1.status_code, 400)

                r_bad2 = client.post("/api/accounting/approve-mapping", json={
                    "extracted_name": "Supplier",
                    "target_ledger": "HDFC Bank",
                    "voucher_type": "Purchase",
                    "role": "party",
                })
                self.assertEqual(r_bad2.status_code, 400)

                # 7. Reuse of previously approved mappings in prepare_accounting_proposal
                approved = load_approved_mappings(approved_path)
                doc = {
                    "document_id": "d_reuse",
                    "document_type": "Invoice",
                    "fields": [
                        _f("Invoice No", "invoice_no", "INV-55"),
                        _f("Dated", "dated", "2025-09-10"),
                        _f("Seller Name", "seller_name", "M/s. Acme Global"),
                        _f("Buyer Name", "buyer_name", "Client Demo Co"),
                        _f("OUTPUT CGST @ 9%", "output_cgst_9", "90.00"),
                        _f("OUTPUT SGST @ 9%", "output_sgst_9", "90.00"),
                        _f("Total Amount", "total_amount", "1180.00"),
                    ],
                    "tables": [
                        {
                            "headers": ["Description", "Qty", "Rate", "Amount"],
                            "rows": [["Parts", "1", "1000.00", "1000.00"]],
                        }
                    ],
                }
                prop = prepare_accounting_proposal(
                    batch_id="b_syn",
                    file_id="v_syn",
                    doc=doc,
                    snapshot=snap,
                    tally_cfg={"company_name": "Client Demo Co"},
                    approved_mappings=approved,
                    voucher_type_override="Purchase",
                )
                self.assertTrue(prop["is_balanced"])
                self.assertTrue(prop["can_confirm"])
                self.assertEqual(prop["blocking_errors"], [])
                row_map = {r["ledger"]: r for r in prop["ledger_rows"]}
                self.assertEqual(row_map["Acme Traders"]["mapping"]["match_method"], "approved_mapping")
                self.assertEqual(row_map["Input CGST 9%"]["mapping"]["match_method"], "approved_mapping")
                self.assertEqual(row_map["Input SGST 9%"]["mapping"]["match_method"], "approved_mapping")
