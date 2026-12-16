from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.accounting_prep import prepare_accounting_proposal
from engine.grouper import create_voucher_group, get_voucher_group
from engine.transaction_grouping import (
    ROLE_INWARD_CHECKLIST,
    ROLE_PRIMARY_INVOICE,
    consolidate_transaction_pages,
)


def _client_snapshot() -> dict:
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
    return {
        "company_name": "Acme Precision Works Pvt Ltd",
        "company_gstin": "33AAACA1234A1Z5",
        "ledgers": [
            {"ledger_name": "Alpha Components Pvt Ltd", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Alpha Traders", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Alpha Trader Co", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Unique Copiers & Services", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Zenith Motors Ltd", "parent_group": "Sundry Debtors"},
            {"ledger_name": "Raw Material Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Finished Goods Sales", "parent_group": "Sales Accounts"},
            {"ledger_name": "HDFC Current A/c", "parent_group": "Bank Accounts"},
            {"ledger_name": "Petty Cash", "parent_group": "Cash-in-Hand"},
            {"ledger_name": "Input CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Input SGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Output CGST 9%", "parent_group": "Duties & Taxes"},
            {"ledger_name": "Output SGST 9%", "parent_group": "Duties & Taxes"},
        ],
        "voucher_types": [
            {"voucher_type_name": v, "is_active": True}
            for v in ("Purchase", "Sales", "Payment", "Receipt", "Contra", "Journal", "Debit Note", "Credit Note")
        ],
        "group_ancestors": {g: [g] for g in groups},
    }


def _purchase_doc(
    *,
    supplier: str = "Alpha Components Pvt Ltd",
    date_str: str = "02-Apr-2026",
    invoice_no: str = "INV-101",
    taxable: str | None = None,
    cgst: str | None = None,
    sgst: str | None = None,
    total: str | None = "1000.00",
    doc_type: str = "Tax Invoice",
    buyer: str = "Acme Precision Works Pvt Ltd",
) -> dict:
    fields = [
        {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": supplier},
        {"original_label": "Buyer Name", "generated_key": "buyer_name", "raw_value": buyer},
        {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": invoice_no},
        {"original_label": "Dated", "generated_key": "dated", "raw_value": date_str},
    ]
    if taxable is not None:
        fields.append({"original_label": "Taxable Value", "generated_key": "taxable_value", "raw_value": taxable})
    if cgst is not None:
        fields.append({"original_label": "CGST @ 9%", "generated_key": "cgst_9", "raw_value": cgst})
    if sgst is not None:
        fields.append({"original_label": "SGST @ 9%", "generated_key": "sgst_9", "raw_value": sgst})
    if total is not None:
        fields.append({"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": total})
    return {
        "document_type": doc_type,
        "fields": fields,
        "tables": [],
        "raw_ocr": {"raw_text": doc_type},
        "review_required": False,
    }


def _inward_checklist_doc(
    *,
    supplier: str = "Unique Copiers & Services",
    date_str: str = "10-09-2025",
    amount: str = "2006.00",
    inv_ref: str = "197",
) -> dict:
    return {
        "document_type": "Material Inward Check List",
        "fields": [
            {"original_label": "Company Name", "generated_key": "company_name", "raw_value": "Acme Precision Works Pvt Ltd"},
            {"original_label": "Authorized Signatory", "generated_key": "authorized_signatory", "raw_value": f"For {supplier}"},
            {"original_label": "Original Commercial Inv rec/Not Rec", "generated_key": "invoice_no", "raw_value": inv_ref},
            {"original_label": "Purchase Entry Date", "generated_key": "purchase_entry_date", "raw_value": date_str},
            {"original_label": "Amount", "generated_key": "amount", "raw_value": amount},
        ],
        "tables": [],
        "raw_ocr": {"raw_text": "MATERIAL INWARD CHECK LIST"},
        "review_required": False,
    }


class TestAccountingSafetyGatesAndConsolidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.prep_dir = self.root / "accounting_prep"
        self.snap_path = self.root / "tally_snapshot.json"
        self.approved_path = self.root / "approved_mappings.json"
        self.app_settings_path = self.root / "app_settings.json"
        self.tally_settings_path = self.root / "tally_settings.json"
        self.grouping_audit_path = self.root / "grouping_audit.jsonl"
        self.correction_audit_path = self.root / "correction_audit.jsonl"

        for d in (self.uploads_dir, self.batches_dir, self.groups_dir, self.prep_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.snap_path.write_text(json.dumps(_client_snapshot()), encoding="utf-8")
        self.tally_settings_path.write_text(
            json.dumps({"host": "localhost", "port": 9000, "company_name": "Acme Precision Works Pvt Ltd"}),
            encoding="utf-8",
        )
        self._set_require_review(True)

        self.inv_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg").read_bytes()
        self.chk_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg").read_bytes()

        self._patches = [
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "ACCOUNTING_PREP_DIR", self.prep_dir),
            patch.object(app_mod, "TALLY_SNAPSHOT_PATH", self.snap_path),
            patch.object(app_mod, "TALLY_APPROVED_MAPPINGS_PATH", self.approved_path),
            patch.object(app_mod, "APP_SETTINGS_FILE", self.app_settings_path),
            patch.object(app_mod, "TALLY_SETTINGS_FILE", self.tally_settings_path),
            patch.object(app_mod, "GROUPING_AUDIT_FILE", self.grouping_audit_path),
            patch.object(app_mod, "CORRECTION_AUDIT_FILE", self.correction_audit_path),
            patch.object(bq_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(bq_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(bq_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(bq_mod, "GROUPING_AUDIT_FILE", self.grouping_audit_path),
            patch.object(bq_mod, "CORRECTION_AUDIT_FILE", self.correction_audit_path),
        ]
        for p in self._patches:
            p.start()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _set_require_review(self, enabled: bool) -> None:
        self.app_settings_path.write_text(
            json.dumps({"batch_concurrency": 1, "max_upload_mb": 25, "require_review_before_accounting": enabled}),
            encoding="utf-8",
        )

    def _seed_batch(self, specs: list[tuple[str, dict, str]], *, batch_id: str = "b_t30001") -> tuple[str, list[str]]:
        res_dir = self.batches_dir / batch_id / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        items = []
        vids = []
        for idx, (fname, doc, status) in enumerate(specs):
            fid = f"f_t3{idx + 1:05d}"
            fdir = self.uploads_dir / fid
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / "page_0.jpg").write_bytes(self.chk_bytes if "inw" in fname.lower() else self.inv_bytes)
            grp = create_voucher_group(
                label=fname,
                pages=[{"file_id": fid, "page_idx": 0}],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.grouping_audit_path,
            )
            vid = grp["voucher_id"]
            vids.append(vid)
            items.append({
                "index": idx,
                "file_id": vid,
                "voucher_id": vid,
                "filename": fname,
                "relative_path": fname,
                "page_count": 1,
                "pages": [{"file_id": fid, "page_idx": 0}],
                "status": status,
            })
            (res_dir / f"{vid}.json").write_text(
                json.dumps({
                    "file_id": vid,
                    "voucher_id": vid,
                    "filename": fname,
                    "page_count": 1,
                    "pages": [{"file_id": fid, "page_idx": 0, "page_url": f"/api/files/{fid}/page/0"}],
                    "extracted": copy.deepcopy(doc),
                }),
                encoding="utf-8",
            )
        (self.batches_dir / batch_id / "manifest.json").write_text(
            json.dumps({
                "batch_id": batch_id,
                "status": "completed",
                "total_files": len(items),
                "total_images": len(items),
                "completed_count": len(items),
                "error_count": 0,
                "items": items,
            }),
            encoding="utf-8",
        )
        return batch_id, vids

    def _valid_confirm_body(self, bid: str, fid: str, **overrides) -> dict:
        body = {
            "batch_id": bid,
            "file_id": fid,
            "voucher_type": "Purchase",
            "voucher_date": "20260402",
            "party_ledger": "Alpha Components Pvt Ltd",
            "reference": "INV-101",
            "narration": "Purchase - Alpha Components Pvt Ltd",
            "ledger_entries": [
                {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                {"ledger_name": "Alpha Components Pvt Ltd", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
            ],
        }
        body.update(overrides)
        return body

    # 1. Unreviewed document rejected when review is required
    def test_01_unreviewed_document_rejected_when_review_required(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "extracted")])
        r_prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": vid})
        self.assertEqual(r_prep.status_code, 400)
        self.assertIn("inv.jpg", r_prep.json()["detail"])

        r_conf = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid))
        self.assertEqual(r_conf.status_code, 400)
        self.assertIn("inv.jpg", r_conf.json()["detail"])

    # 2. Unreviewed document accepted when review is disabled, subject to all other validations
    def test_02_unreviewed_document_accepted_when_review_disabled(self):
        self._set_require_review(False)
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "extracted")])

        r_prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": vid})
        self.assertEqual(r_prep.status_code, 200)
        self.assertTrue(r_prep.json()["is_balanced"])

        r_conf = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid))
        self.assertEqual(r_conf.status_code, 200)
        self.assertEqual(r_conf.json()["status"], "ready_for_tally")

        # Other validations still apply even when review requirement is disabled
        r_bad_date = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid, voucher_date=""))
        self.assertEqual(r_bad_date.status_code, 400)

    # 3. Supporting document review enforcement
    def test_03_supporting_document_review_enforcement(self):
        inv = _purchase_doc(supplier="Unique Copiers & Services", date_str="20-Aug-2025", invoice_no="197", total="2006.00")
        inw = _inward_checklist_doc(supplier="Unique Copiers & Services", date_str="10-09-2025", amount="2006.00", inv_ref="197")
        bid, [v_inv, v_inw] = self._seed_batch([("inv197.jpg", inv, "reviewed"), ("inw197.jpg", inw, "extracted")])

        rm = self.client.post("/api/vouchers/merge", json={"voucher_ids": [v_inv, v_inw]})
        self.assertEqual(rm.status_code, 200)
        merged_id = rm.json()["voucher"]["voucher_id"]

        # Unreviewed supporting doc blocks accounting preparation & confirmation with explicit document name
        r_prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": merged_id})
        self.assertEqual(r_prep.status_code, 400)
        self.assertIn("inw197.jpg", r_prep.json()["detail"])

        r_conf = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, merged_id, party_ledger="Unique Copiers & Services", voucher_date="20250820"))
        self.assertEqual(r_conf.status_code, 400)
        self.assertIn("inw197.jpg", r_conf.json()["detail"])

        # After marking consolidated transaction reviewed, accounting passes cleanly
        r_rev = self.client.post(f"/api/batches/{bid}/result/{merged_id}/mark-reviewed", json={"actor": "tester"})
        self.assertEqual(r_rev.status_code, 200)
        r_prep2 = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": merged_id})
        self.assertEqual(r_prep2.status_code, 200)

    # 4. Blank date rejected
    def test_04_blank_date_rejected(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "reviewed")])
        r = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid, voucher_date=""))
        self.assertEqual(r.status_code, 400)
        self.assertIn("voucher_date", r.json()["detail"])

    # 5. Invalid date rejected
    def test_05_invalid_date_rejected(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "reviewed")])
        for bad_date in ("20260230", "2026-04-02", "not-a-date", "20261301"):
            r = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid, voucher_date=bad_date))
            self.assertEqual(r.status_code, 400)

    # 6. Unknown voucher type rejected
    def test_06_unknown_voucher_type_rejected(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "reviewed")])
        for bad_vt in ("Unknown", "", "InvalidType"):
            r = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid, voucher_type=bad_vt))
            self.assertEqual(r.status_code, 400)

    # 7. Unmatched party ledger rejected
    def test_07_unmatched_party_ledger_rejected(self):
        doc = _purchase_doc(supplier="Nonexistent Vendor LLP")
        bid, [vid] = self._seed_batch([("inv.jpg", doc, "reviewed")])
        r = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                party_ledger="Nonexistent Vendor LLP",
                ledger_entries=[
                    {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                    {"ledger_name": "Nonexistent Vendor LLP", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
                ],
            ),
        )
        self.assertEqual(r.status_code, 400)

    # 8. Ambiguous ledger rejected
    def test_08_ambiguous_ledger_rejected(self):
        doc = _purchase_doc(supplier="Alpha Trade")
        bid, [vid] = self._seed_batch([("inv.jpg", doc, "reviewed")])
        # Submitting ambiguous extracted name OR submitting a candidate without explicit approval is rejected
        r1 = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                party_ledger="Alpha Trade",
                ledger_entries=[
                    {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                    {"ledger_name": "Alpha Trade", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
                ],
            ),
        )
        self.assertEqual(r1.status_code, 400)

        r2 = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                party_ledger="Alpha Traders",
                ledger_entries=[
                    {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                    {"ledger_name": "Alpha Traders", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
                ],
            ),
        )
        self.assertEqual(r2.status_code, 400)

    # 9. Fuzzy-review ledger rejected unless explicitly approved
    def test_09_fuzzy_review_ledger_rejected_unless_approved(self):
        doc = _purchase_doc(supplier="Alpha Component Pvt Ltd")  # FUZZY_REVIEW -> Alpha Components Pvt Ltd
        bid, [vid] = self._seed_batch([("inv.jpg", doc, "reviewed")])
        prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": vid}).json()
        p_row = [r for r in prep["ledger_rows"] if r.get("is_party_ledger")][0]
        self.assertEqual(p_row["mapping"]["match_status"], "FUZZY_REVIEW")

        r_unapproved = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid))
        self.assertEqual(r_unapproved.status_code, 400)
        self.assertIn("FUZZY_REVIEW", r_unapproved.json()["detail"])

    # 10. Incompatible ledger rejected
    def test_10_incompatible_ledger_rejected(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "reviewed")])
        # Bank Accounts cannot be Purchase party (Sundry Creditors)
        r_bad_map = self.client.post(
            "/api/accounting/approve-mapping",
            json={
                "extracted_name": "Alpha Component Pvt Ltd",
                "target_ledger": "HDFC Current A/c",
                "voucher_type": "Purchase",
                "role": "party",
            },
        )
        self.assertEqual(r_bad_map.status_code, 400)
        self.assertIn("Incompatible", r_bad_map.json()["detail"])

        r_bad_conf = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                party_ledger="HDFC Current A/c",
                ledger_entries=[
                    {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                    {"ledger_name": "HDFC Current A/c", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0},
                ],
            ),
        )
        self.assertEqual(r_bad_conf.status_code, 400)

    # 11. Arithmetic mismatch rejected
    def test_11_arithmetic_mismatch_rejected(self):
        bad_doc = _purchase_doc(taxable="100.00", cgst="9.00", sgst="9.00", total="125.00")
        bid, [vid] = self._seed_batch([("inv_bad.jpg", bad_doc, "reviewed")])
        r = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                ledger_entries=[
                    {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -125.0},
                    {"ledger_name": "Alpha Components Pvt Ltd", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 125.0},
                ],
            ),
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Arithmetic", r.json()["detail"])

    # 12. Unbalanced debit/credit rejected
    def test_12_unbalanced_debit_credit_rejected(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "reviewed")])
        r = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                ledger_entries=[
                    {"ledger_name": "Raw Material Purchases", "is_deemed_positive": "Yes", "is_party_ledger": False, "amount": -1000.0},
                    {"ledger_name": "Alpha Components Pvt Ltd", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 950.0},
                ],
            ),
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("balance", r.json()["detail"].lower())

    # 13. Missing required transaction information rejected
    def test_13_missing_required_transaction_info_rejected(self):
        bid, [vid] = self._seed_batch([("inv.jpg", _purchase_doc(), "reviewed")])
        r_no_party = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid, party_ledger=""))
        self.assertEqual(r_no_party.status_code, 400)

        r_single_entry = self.client.post(
            "/api/accounting/confirm",
            json=self._valid_confirm_body(
                bid, vid,
                ledger_entries=[{"ledger_name": "Alpha Components Pvt Ltd", "is_deemed_positive": "No", "is_party_ledger": True, "amount": 1000.0}],
            ),
        )
        self.assertEqual(r_single_entry.status_code, 400)

    # 14. Valid manually approved mapping accepted
    def test_14_valid_manually_approved_mapping_accepted(self):
        doc = _purchase_doc(supplier="Alpha Component Pvt Ltd")
        bid, [vid] = self._seed_batch([("inv.jpg", doc, "reviewed")])

        r_appr = self.client.post(
            "/api/accounting/approve-mapping",
            json={
                "extracted_name": "Alpha Component Pvt Ltd",
                "target_ledger": "Alpha Components Pvt Ltd",
                "voucher_type": "Purchase",
                "role": "party",
                "actor": "ca_reviewer",
            },
        )
        self.assertEqual(r_appr.status_code, 200)
        self.assertEqual(r_appr.json()["badge"], "Manually Approved")

        # After approval, prepare shows MATCHED (approved_mapping) and confirm succeeds
        prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": vid}).json()
        p_row = [r for r in prep["ledger_rows"] if r.get("is_party_ledger")][0]
        self.assertEqual(p_row["mapping"]["match_status"], "MATCHED")
        self.assertEqual(p_row["mapping"]["match_method"], "approved_mapping")

        r_conf = self.client.post("/api/accounting/confirm", json=self._valid_confirm_body(bid, vid))
        self.assertEqual(r_conf.status_code, 200)
        self.assertEqual(r_conf.json()["status"], "ready_for_tally")

    def _seed_consolidated_inw_inv(self) -> tuple[str, str, str, str, dict, dict]:
        inw = _inward_checklist_doc(supplier="Unique Copiers & Services", date_str="10-09-2025", amount="2006.00", inv_ref="197")
        inv = _purchase_doc(
            supplier="Unique Copiers & Services",
            date_str="20-Aug-2025",
            invoice_no="197",
            taxable="1700.00",
            cgst="153.00",
            sgst="153.00",
            total="2006.00",
        )
        # Put Inward Checklist FIRST in batch to confirm PRIMARY_INVOICE governs regardless of order
        bid, [v_inw, v_inv] = self._seed_batch([("inw197.jpg", inw, "reviewed"), ("inv197.jpg", inv, "reviewed")])
        inw_before = copy.deepcopy(bq_mod.get_voucher_result(bid, v_inw)["extracted"])
        inv_before = copy.deepcopy(bq_mod.get_voucher_result(bid, v_inv)["extracted"])
        r_ag = self.client.post("/api/vouchers/auto-group", json={"batch_id": bid, "auto_merge": True})
        self.assertEqual(r_ag.status_code, 200)
        merged_id = r_ag.json()["auto_merged"][0]["merged_voucher_id"]
        return bid, merged_id, v_inw, v_inv, inw_before, inv_before

    # 15. Inward Checklist + Primary Invoice consolidated correctly
    def test_15_inward_checklist_plus_primary_invoice_consolidated(self):
        bid, merged_id, _, _, _, _ = self._seed_consolidated_inw_inv()
        txs = self.client.get(f"/api/accounting/transactions?batch_id={bid}").json()["transactions"]
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0]["file_id"], merged_id)

        r_prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": merged_id})
        self.assertEqual(r_prep.status_code, 200)
        prep = r_prep.json()
        self.assertTrue(prep["is_consolidated"])
        self.assertEqual(prep["primary_role"], ROLE_PRIMARY_INVOICE)
        self.assertEqual(len(prep["supporting_documents_summary"]), 1)
        self.assertEqual(prep["supporting_documents_summary"][0]["role"], ROLE_INWARD_CHECKLIST)

    # 16. Primary Invoice date remains authoritative
    def test_16_primary_invoice_date_authoritative(self):
        bid, merged_id, _, _, _, _ = self._seed_consolidated_inw_inv()
        prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": merged_id}).json()
        # Primary Invoice date (2025-08-20 -> 20250820) governs over Inward Checklist (2025-09-10)
        self.assertEqual(prep["proposed_date"], "20250820")

    # 17. Supporting document total is not duplicated
    def test_17_supporting_document_total_not_duplicated(self):
        bid, merged_id, _, _, _, _ = self._seed_consolidated_inw_inv()
        prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": merged_id}).json()
        self.assertTrue(prep["is_balanced"])
        self.assertEqual(prep["debit_total"], 2006.0)
        self.assertEqual(prep["credit_total"], 2006.0)

    # 18. Original OCR data remains unchanged
    def test_18_original_ocr_data_unchanged(self):
        bid, _, v_inw, v_inv, inw_before, inv_before = self._seed_consolidated_inw_inv()
        self.assertEqual(bq_mod.get_voucher_result(bid, v_inw)["extracted"], inw_before)
        self.assertEqual(bq_mod.get_voucher_result(bid, v_inv)["extracted"], inv_before)

    # 19. Repeated consolidation does not duplicate supporting documents
    def test_19_repeated_consolidation_idempotent(self):
        inw = _inward_checklist_doc(supplier="Unique Copiers & Services", date_str="10-09-2025", amount="2006.00", inv_ref="197")
        inv = _purchase_doc(supplier="Unique Copiers & Services", date_str="20-Aug-2025", invoice_no="197", total="2006.00")

        cons1 = consolidate_transaction_pages([inv, inw], document_id="tx_idem")
        cons2 = consolidate_transaction_pages([cons1], document_id="tx_idem")
        self.assertEqual(len(cons1["supporting_documents"]), 1)
        self.assertEqual(len(cons2["supporting_documents"]), 1)
        self.assertEqual(cons2["page_count"], 2)

        bid, [v_inw, v_inv] = self._seed_batch([("inw197.jpg", inw, "reviewed"), ("inv197.jpg", inv, "reviewed")])
        rm = self.client.post("/api/vouchers/merge", json={"voucher_ids": [v_inw, v_inv]})
        mgrp = rm.json()["voucher"]
        # Calling sync_merged_voucher_to_batches again is a clean no-op
        second = bq_mod.sync_merged_voucher_to_batches(mgrp, batches_dir=self.batches_dir, groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)
        self.assertEqual(second, [])
        res_m = bq_mod.get_voucher_result(bid, mgrp["voucher_id"])
        self.assertEqual(len(res_m["extracted"]["supporting_documents"]), 1)

    # 20. Existing merge/split/move/reorder functionality remains intact
    def test_20_merge_split_move_reorder_intact_post_consolidation(self):
        inw = _inward_checklist_doc(supplier="Unique Copiers & Services", date_str="10-09-2025", amount="2006.00", inv_ref="197")
        inv = _purchase_doc(supplier="Unique Copiers & Services", date_str="20-Aug-2025", invoice_no="197", total="2006.00")
        bid, [v_inw, v_inv] = self._seed_batch([("inw197.jpg", inw, "reviewed"), ("inv197.jpg", inv, "reviewed")])

        rm = self.client.post("/api/vouchers/merge", json={"voucher_ids": [v_inw, v_inv]})
        self.assertEqual(rm.status_code, 200)
        merged_id = rm.json()["voucher"]["voucher_id"]

        # Reorder on merged group still works
        r_reord = self.client.post(f"/api/vouchers/{merged_id}/reorder", json={"new_order": [1, 0]})
        self.assertEqual(r_reord.status_code, 200)

        # Split merged group back into 2 groups and verify batch items update cleanly
        r_split = self.client.post(f"/api/vouchers/{merged_id}/split", json={"split_after_index": 0})
        self.assertEqual(r_split.status_code, 200)
        parts = r_split.json()["vouchers"]
        self.assertEqual(len(parts), 2)
        self.assertEqual(get_voucher_group(merged_id, groups_dir=self.groups_dir)["status"], "archived")

        txs = self.client.get(f"/api/accounting/transactions?batch_id={bid}").json()["transactions"]
        self.assertEqual(len(txs), 2)

        # Move page across separated child groups remains functional
        moving_page = parts[0]["pages"][0]
        r_move = self.client.post(
            "/api/vouchers/move-page",
            json={
                "source_voucher_id": parts[0]["voucher_id"],
                "file_id": moving_page["file_id"],
                "page_idx": moving_page["page_idx"],
                "target_voucher_id": parts[1]["voucher_id"],
            },
        )
        self.assertEqual(r_move.status_code, 200)
        self.assertEqual(r_move.json()["target"]["page_count"], 2)


if __name__ == "__main__":
    unittest.main()
