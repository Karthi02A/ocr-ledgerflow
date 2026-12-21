from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine.accounting_prep import (
    prepare_accounting_proposal,
    validate_confirm_submission,
    validate_gst_treatment,
    validate_tally_snapshot,
)
from tally_integration_poc.master_sync import load_snapshot, sync_masters


def _valid_gstin_for_state(state_code: str, pan_body: str = "ABCDE1234F") -> str:
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    prefix = f"{state_code}{pan_body}1Z"
    total = 0
    for idx, ch in enumerate(prefix):
        val = chars.index(ch)
        prod = val * (1 if idx % 2 == 0 else 2)
        total += (prod // 36) + (prod % 36)
    chk = chars[(36 - (total % 36)) % 36]
    return prefix + chk


def _snap(
    *,
    company_name: str = "Client Demo Co",
    company_gstin: str = "",
    synced_at: str | None = None,
) -> dict:
    return {
        "company_name": company_name,
        "company_gstin": company_gstin,
        "synced_at": synced_at if synced_at is not None else datetime.now(timezone.utc).isoformat(),
        "groups": [
            {"group_name": "Sundry Creditors", "parent_group": "Current Liabilities"},
            {"group_name": "Purchase Accounts", "parent_group": "Direct Expenses"},
            {"group_name": "Duties & Taxes", "parent_group": "Current Liabilities"},
        ],
        "group_ancestors": {
            "Sundry Creditors": ["Sundry Creditors", "Current Liabilities"],
            "Purchase Accounts": ["Purchase Accounts", "Direct Expenses"],
            "Duties & Taxes": ["Duties & Taxes", "Current Liabilities"],
        },
        "ledgers": [
            {"ledger_name": "Unique Copiers & Services", "parent_group": "Sundry Creditors", "gstin": _valid_gstin_for_state("33", "CVQPS5316G")},
            {"ledger_name": "Interstate Vendor", "parent_group": "Sundry Creditors", "gstin": _valid_gstin_for_state("29", "AABCU9603R")},
            {"ledger_name": "Local Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input IGST 18%", "parent_group": "Duties & Taxes"},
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


class TestSnapshotAndGstValidation(unittest.TestCase):
    def test_stale_snapshot_warning_with_configurable_env(self):
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        snap = _snap(synced_at=old_ts)
        with patch.dict(os.environ, {"TALLY_SNAPSHOT_MAX_AGE_HOURS": "2"}, clear=False):
            res = validate_tally_snapshot(snap, {"company_name": "Client Demo Co"})
        self.assertTrue(res["valid"])
        self.assertTrue(res["is_stale"])
        self.assertTrue(any("stale" in w.lower() for w in res["warnings"]))

    def test_missing_or_invalid_timestamp_warning(self):
        snap_missing = _snap(synced_at="")
        r1 = validate_tally_snapshot(snap_missing, {"company_name": "Client Demo Co"})
        self.assertTrue(r1["is_stale"])
        self.assertTrue(any("missing" in w.lower() for w in r1["warnings"]))

        snap_bad = _snap(synced_at="not-a-timestamp")
        r2 = validate_tally_snapshot(snap_bad, {"company_name": "Client Demo Co"})
        self.assertTrue(r2["is_stale"])
        self.assertTrue(any("invalid" in w.lower() for w in r2["warnings"]))

    def test_company_mismatch_blocks_proposal_and_confirm(self):
        snap = _snap(company_name="Other Tally Co")
        res = validate_tally_snapshot(snap, {"company_name": "Client Demo Co"})
        self.assertFalse(res["valid"])
        self.assertTrue(res["company_mismatch"])
        self.assertTrue(any("Other Tally Co" in e and "Client Demo Co" in e for e in res["blocking_errors"]))

        doc = {
            "document_id": "d_cmp",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "197"),
                _f("Dated", "dated", "2025-08-20"),
                _f("Seller Name", "seller_name", "Unique Copiers & Services"),
                _f("Total Amount", "total_amount", "1000.00"),
            ],
            "tables": [{"headers": ["Description", "Qty", "Rate", "Amount"], "rows": [["Item", "1", "1000.00", "1000.00"]]}],
        }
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
                    party_ledger="Unique Copiers & Services",
                    ledger_entries=[
                        {"ledger_name": "Local Purchases", "is_deemed_positive": "Yes", "amount": 1000.0},
                        {"ledger_name": "Unique Copiers & Services", "is_deemed_positive": "No", "amount": 1000.0, "is_party_ledger": True},
                    ],
                    approved_path=Path(tmp) / "approved.json",
                )

    def test_failed_sync_preserves_existing_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "master_snapshot.json"
            existing = _snap(company_name="Client Demo Co")
            sp.write_text(__import__("json").dumps(existing), encoding="utf-8")

            res = sync_masters(
                company_name="Client Demo Co",
                snapshot_path=sp,
                post_fn=lambda _: {"ok": False, "error": "Tally unreachable", "root": None},
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res["preserved_previous"])
            self.assertEqual(load_snapshot(sp)["company_name"], "Client Demo Co")

    def test_valid_intra_state_and_mismatch_warning(self):
        comp_g = _valid_gstin_for_state("33", "AAACA1234A")
        sup_g = _valid_gstin_for_state("33", "CVQPS5316G")
        ok = validate_gst_treatment(
            interp={"seller_gstin": sup_g},
            company_gstin=comp_g,
            voucher_type="Purchase",
            tax_lines=[{"tax_type": "CGST"}, {"tax_type": "SGST"}],
        )
        self.assertEqual(ok["supply_type"], "intra_state")
        self.assertEqual(ok["warnings"], [])

        bad = validate_gst_treatment(
            interp={"seller_gstin": sup_g},
            company_gstin=comp_g,
            voucher_type="Purchase",
            tax_lines=[{"tax_type": "IGST"}],
        )
        self.assertEqual(bad["supply_type"], "intra_state")
        self.assertTrue(any("Intra-state GST mismatch" in w for w in bad["warnings"]))

    def test_valid_inter_state_and_mismatch_warning(self):
        comp_g = _valid_gstin_for_state("33", "AAACA1234A")
        sup_g = _valid_gstin_for_state("29", "AABCU9603R")
        ok = validate_gst_treatment(
            interp={"seller_gstin": sup_g},
            company_gstin=comp_g,
            voucher_type="Purchase",
            tax_lines=[{"tax_type": "IGST"}],
        )
        self.assertEqual(ok["supply_type"], "inter_state")
        self.assertEqual(ok["warnings"], [])

        bad = validate_gst_treatment(
            interp={"seller_gstin": sup_g},
            company_gstin=comp_g,
            voucher_type="Purchase",
            tax_lines=[{"tax_type": "CGST"}, {"tax_type": "SGST"}],
        )
        self.assertEqual(bad["supply_type"], "inter_state")
        self.assertTrue(any("Inter-state GST mismatch" in w for w in bad["warnings"]))

    def test_missing_or_malformed_gstin_returns_explicit_warning(self):
        missing = validate_gst_treatment(
            interp={"seller_gstin": ""},
            company_gstin="",
            voucher_type="Purchase",
            tax_lines=[{"tax_type": "CGST"}, {"tax_type": "SGST"}],
        )
        self.assertEqual(missing["supply_type"], "undetermined")
        self.assertTrue(any("missing" in w.lower() for w in missing["warnings"]))

        malformed = validate_gst_treatment(
            interp={"seller_gstin": "BADGSTIN123"},
            company_gstin=_valid_gstin_for_state("33", "AAACA1234A"),
            voucher_type="Purchase",
            tax_lines=[{"tax_type": "CGST"}, {"tax_type": "SGST"}],
        )
        self.assertEqual(malformed["supply_type"], "undetermined")
        self.assertTrue(any("malformed" in w.lower() for w in malformed["warnings"]))

    def test_prepare_proposal_integrates_snapshot_and_gst_without_breaking_mapping(self):
        comp_g = _valid_gstin_for_state("33", "AAACA1234A")
        sup_g = _valid_gstin_for_state("33", "CVQPS5316G")
        snap = _snap(company_name="Client Demo Co", company_gstin=comp_g)
        doc = {
            "document_id": "d_p3",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "197"),
                _f("Dated", "dated", "2025-08-20"),
                _f("Seller Name", "seller_name", "Unique Copiers & Services"),
                _f("Seller GSTIN", "seller_gstin", sup_g),
                _f("Buyer Name", "buyer_name", "Client Demo Co"),
                _f("CGST 9%", "cgst", "153.00"),
                _f("SGST 9%", "sgst", "153.00"),
                _f("Total Amount", "total_amount", "2006.00"),
            ],
            "tables": [{"headers": ["Description", "Qty", "Rate", "Amount"], "rows": [["Item", "1", "1700.00", "1700.00"]]}],
        }
        prop = prepare_accounting_proposal(
            batch_id="b_p3",
            file_id="f_p3",
            doc=doc,
            snapshot=snap,
            tally_cfg={"company_name": "Client Demo Co"},
            approved_mappings={},
            voucher_type_override="Purchase",
        )
        self.assertTrue(prop["snapshot_validation"]["valid"])
        self.assertFalse(prop["snapshot_validation"]["is_stale"])
        self.assertEqual(prop["gst_validation"]["supply_type"], "intra_state")
        self.assertEqual(prop["gst_validation"]["warnings"], [])
        self.assertTrue(prop["can_confirm"])
        self.assertTrue(prop["is_balanced"])
