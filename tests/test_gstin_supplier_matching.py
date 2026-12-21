from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engine.accounting_prep import prepare_accounting_proposal, validate_confirm_submission
from tally_integration_poc.ledger_mapper import map_ledger_name, save_approved_mapping, load_approved_mappings


def _snap(ledgers: list[dict] | None = None) -> dict:
    return {
        "company_name": "Client Demo Co",
        "synced_at": "2026-12-16T00:00:00+00:00",
        "groups": [
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Sundry Debtors", "parent_group": "Current Assets"},
            {"group_name": "Purchase Accounts", "parent_group": "Direct Expenses"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
            {"group_name": "Bank Accounts", "parent_group": "Current Assets"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities"],
            "Sundry Debtors": ["Sundry Debtors", "Current Assets"],
            "Purchase Accounts": ["Purchase Accounts", "Direct Expenses"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities"],
            "Bank Accounts": ["Bank Accounts", "Current Assets"],
        },
        "ledgers": ledgers if ledgers is not None else [
            {"ledger_name": "Unique Copiers & Services", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
            {"ledger_name": "Local Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
        ],
        "voucher_types": [{"voucher_type_name": "Purchase", "parent": "Purchase", "is_active": True}],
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


class TestGstinSupplierMatching(unittest.TestCase):
    def test_exact_gstin_and_matching_name(self):
        res = map_ledger_name(
            extracted_name="M/s. Unique Copiers & Services",
            extracted_gstin="33CVQPS5316G2Z9",
            snapshot=_snap(),
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(res["match_status"], "MATCHED")
        self.assertEqual(res["match_method"], "gstin_exact")
        self.assertEqual(res["matched_ledger"], "Unique Copiers & Services")
        self.assertFalse(res["requires_human_approval"])

    def test_exact_gstin_but_different_supplier_name_requires_approval_and_blocks_confirm(self):
        snap = _snap([
            {"ledger_name": "UCS Chennai Vendor", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
            {"ledger_name": "Local Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
        ])
        res = map_ledger_name(
            extracted_name="M/s. Unique Copiers & Services",
            extracted_gstin="33CVQPS5316G2Z9",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(res["match_status"], "GSTIN_REVIEW")
        self.assertEqual(res["match_method"], "gstin_name_differs")
        self.assertEqual(res["matched_ledger"], "UCS Chennai Vendor")
        self.assertTrue(res["requires_human_approval"])

        doc = {
            "document_id": "d_gstin_diff",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "197"),
                _f("Dated", "dated", "2025-08-20"),
                _f("Seller Name", "seller_name", "M/s. Unique Copiers & Services"),
                _f("Seller GSTIN", "seller_gstin", "33CVQPS5316G2Z9"),
                _f("Buyer Name", "buyer_name", "Client Demo Co"),
                _f("CGST 9%", "cgst", "90.00"),
                _f("SGST 9%", "sgst", "90.00"),
                _f("Total Amount", "total_amount", "1180.00"),
            ],
            "tables": [{"headers": ["Description", "Qty", "Rate", "Amount"], "rows": [["Service", "1", "1000.00", "1000.00"]]}],
        }
        prop = prepare_accounting_proposal(
            batch_id="b1",
            file_id="f1",
            doc=doc,
            snapshot=snap,
            tally_cfg={"company_name": "Client Demo Co"},
            approved_mappings={},
            voucher_type_override="Purchase",
        )
        self.assertFalse(prop["can_confirm"])
        self.assertTrue(any("GSTIN_REVIEW" in e for e in prop["blocking_errors"]))

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                validate_confirm_submission(
                    batch_id="b1",
                    file_id="f1",
                    batch={"items": [{"file_id": "f1", "status": "reviewed"}]},
                    res={"extracted": doc, "status": "reviewed"},
                    snapshot=snap,
                    tally_cfg={"company_name": "Client Demo Co"},
                    require_review=False,
                    voucher_type="Purchase",
                    voucher_date="20250820",
                    party_ledger="UCS Chennai Vendor",
                    ledger_entries=[
                        {"ledger_name": "Local Purchases", "is_deemed_positive": "Yes", "amount": 1000.0},
                        {"ledger_name": "Input CGST 9%", "is_deemed_positive": "Yes", "amount": 90.0},
                        {"ledger_name": "Input SGST 9%", "is_deemed_positive": "Yes", "amount": 90.0},
                        {"ledger_name": "UCS Chennai Vendor", "is_deemed_positive": "No", "amount": 1180.0, "is_party_ledger": True},
                    ],
                    approved_path=Path(tmp) / "approved.json",
                )

    def test_no_gstin_match_falls_back_to_name_matching(self):
        snap = _snap([
            {"ledger_name": "Alpha Supplies", "parent_group": "Sundry Creditors", "gstin": "29ABCDE1234F1Z5"},
        ])
        res = map_ledger_name(
            extracted_name="Alpha Supplies",
            extracted_gstin="33CVQPS5316G2Z9",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(res["match_status"], "MATCHED")
        self.assertEqual(res["match_method"], "exact_name")

    def test_multiple_gstin_matches_returns_ambiguous(self):
        snap = _snap([
            {"ledger_name": "Unique Copiers Branch 1", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
            {"ledger_name": "Unique Copiers Branch 2", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
        ])
        res = map_ledger_name(
            extracted_name="Unique Copiers",
            extracted_gstin="33CVQPS5316G2Z9",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(res["match_status"], "AMBIGUOUS")
        self.assertEqual(len(res["alternative_candidates"]), 2)
        self.assertTrue(res["requires_human_approval"])

    def test_incompatible_group_never_maps_by_gstin_alone(self):
        snap = _snap([
            {"ledger_name": "Customer With Same GSTIN", "parent_group": "Sundry Debtors", "gstin": "33CVQPS5316G2Z9"},
        ])
        res = map_ledger_name(
            extracted_name="Some Supplier",
            extracted_gstin="33CVQPS5316G2Z9",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(res["match_status"], "INCOMPATIBLE_GROUP")
        self.assertIsNone(res["matched_ledger"])
        self.assertTrue(res["requires_human_approval"])

    def test_missing_or_malformed_gstin_falls_back_safely(self):
        snap = _snap([
            {"ledger_name": "Unique Copiers & Services", "parent_group": "Sundry Creditors", "gstin": ""},
        ])
        r_missing = map_ledger_name(
            extracted_name="Unique Copiers & Service",
            extracted_gstin="",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(r_missing["match_status"], "FUZZY_REVIEW")
        self.assertTrue(r_missing["requires_human_approval"])

        r_bad = map_ledger_name(
            extracted_name="Unrelated Name",
            extracted_gstin="BAD-GSTIN-123",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(r_bad["match_status"], "UNMATCHED")

    def test_approved_mapping_revalidated_against_current_masters(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = Path(tmp) / "approved.json"
            save_approved_mapping(
                company_name="Client Demo Co",
                extracted_name="M/s. Unique Copiers & Services",
                target_ledger="UCS Chennai Vendor",
                role="party",
                approved_path=ap,
            )
            approved = load_approved_mappings(ap)

            snap_valid = _snap([
                {"ledger_name": "UCS Chennai Vendor", "parent_group": "Sundry Creditors", "gstin": "33CVQPS5316G2Z9"},
            ])
            r_ok = map_ledger_name(
                extracted_name="M/s. Unique Copiers & Services",
                extracted_gstin="33CVQPS5316G2Z9",
                snapshot=snap_valid,
                voucher_type="Purchase",
                role="party",
                approved_mappings=approved,
            )
            self.assertEqual(r_ok["match_status"], "MATCHED")
            self.assertEqual(r_ok["match_method"], "approved_mapping")

            # If target ledger is deleted or moved to incompatible group, approved mapping is NOT blindly reused
            snap_removed = _snap([
                {"ledger_name": "Other Vendor", "parent_group": "Sundry Creditors", "gstin": "29ABCDE1234F1Z5"},
            ])
            r_stale = map_ledger_name(
                extracted_name="M/s. Unique Copiers & Services",
                extracted_gstin="33CVQPS5316G2Z9",
                snapshot=snap_removed,
                voucher_type="Purchase",
                role="party",
                approved_mappings=approved,
            )
            self.assertEqual(r_stale["match_status"], "UNMATCHED")
            self.assertNotEqual(r_stale["matched_ledger"], "UCS Chennai Vendor")

    def test_no_accidental_mapping_to_unrelated_ledger(self):
        snap = _snap([
            {"ledger_name": "Test Supplier A", "parent_group": "Sundry Creditors", "gstin": ""},
        ])
        res = map_ledger_name(
            extracted_name="M/s. Unique Copiers & Services",
            extracted_gstin="33CVQPS5316G2Z9",
            snapshot=snap,
            voucher_type="Purchase",
            role="party",
        )
        self.assertEqual(res["match_status"], "UNMATCHED")
        self.assertIsNone(res["matched_ledger"])
