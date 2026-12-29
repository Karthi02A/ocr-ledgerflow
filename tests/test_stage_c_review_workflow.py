from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.grouper import create_voucher_group, get_voucher_audit_events, get_voucher_group, update_voucher_status


def _inv_doc(invoice_no: str = "197", supplier: str = "Alpha Traders", total: str = "2006.00") -> dict:
    return {
        "document_type": "Tax Invoice",
        "fields": [
            {"section": "Header", "original_label": "Supplier Name", "raw_value": supplier, "normalized_value": supplier, "source_page": 1},
            {"section": "Header", "original_label": "Invoice No", "raw_value": invoice_no, "normalized_value": invoice_no, "source_page": 1},
            {"section": "Header", "original_label": "Dated", "raw_value": "20-Aug-2025", "normalized_value": "2025-08-20", "source_page": 1},
            {"section": "Totals", "original_label": "Grand Total", "raw_value": total, "normalized_value": total, "source_page": 1},
        ],
        "tables": [],
        "raw_ocr": {"raw_text": f"Tax Invoice {supplier} {invoice_no} {total}"},
        "review_required": False,
    }


def _inw_doc(inv_ref: str = "197", amount: str = "2006.00") -> dict:
    fields = [
        {"section": "Header", "original_label": "Company Name", "raw_value": "Buyer Pvt Ltd", "normalized_value": "Buyer Pvt Ltd", "source_page": 1},
        {"section": "Details", "original_label": "Purchase Entry Date", "raw_value": "10-09-2025", "normalized_value": "2025-09-10", "source_page": 1},
        {"section": "Details", "original_label": "Amount", "raw_value": amount, "normalized_value": amount, "source_page": 1},
    ]
    if inv_ref:
        fields.append({"section": "Details", "original_label": "Original Commercial Inv rec/Not Rec", "raw_value": inv_ref, "normalized_value": inv_ref, "source_page": 1})
    return {
        "document_type": "Material Inward Check List",
        "fields": fields,
        "tables": [],
        "raw_ocr": {"raw_text": f"MATERIAL INWARD CHECK LIST {amount}"},
        "review_required": False,
    }


class TestStageCReviewWorkflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.index_path = self.root / "upload_index.json"
        self.grouping_audit_path = self.root / "grouping_audit.jsonl"
        self.correction_audit_path = self.root / "correction_audit.jsonl"
        self.acc_prep_dir = self.root / "accounting_prep"
        self.idem_path = self.root / "idempotency_store.json"
        for d in (self.uploads_dir, self.batches_dir, self.groups_dir, self.acc_prep_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.idem_path.write_text('{"vouchers": {}}', encoding="utf-8")

        self._patches = [
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "UPLOAD_INDEX_FILE", self.index_path),
            patch.object(app_mod, "GROUPING_AUDIT_FILE", self.grouping_audit_path),
            patch.object(app_mod, "CORRECTION_AUDIT_FILE", self.correction_audit_path),
            patch.object(app_mod, "ACCOUNTING_PREP_DIR", self.acc_prep_dir),
            patch.object(app_mod, "TALLY_IDEMPOTENCY_STORE", self.idem_path),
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
        for p in reversed(self._patches):
            p.stop()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        self._tmp.cleanup()

    def _seed_groups(self, specs: list[tuple[str, dict]]) -> list[dict]:
        groups = []
        for idx, (fname, _ext) in enumerate(specs):
            fid = f"f_sc000{idx + 1}"
            (self.uploads_dir / fid).mkdir(parents=True, exist_ok=True)
            (self.uploads_dir / fid / "page_0.jpg").write_bytes(b"jpg")
            grp = create_voucher_group(
                label=fname,
                pages=[{"file_id": fid, "page_idx": 0}],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.grouping_audit_path,
            )
            groups.append(grp)
        return groups

    async def test_1_high_confidence_groups_persisted_on_batch_complete_and_no_duplicates(self):
        # 4 pages: T1 high-confidence [chk1, inv1] + T2 medium-confidence [chk2 (no inv), inv2]
        specs = [
            ("chk1.jpg", _inw_doc(inv_ref="197", amount="2006.00")),
            ("inv1.jpg", _inv_doc(invoice_no="197", supplier="Alpha Traders", total="2006.00")),
            ("chk2.jpg", _inw_doc(inv_ref="", amount="500.00")),
            ("inv2.jpg", _inv_doc(invoice_no="198", supplier="Beta Services", total="500.00")),
        ]
        groups = self._seed_groups(specs)
        docs_by_fid = {f"f_sc000{idx + 1}": ext for idx, (_, ext) in enumerate(specs)}

        async def _fake_extract(**kwargs):
            fid = str(kwargs["file_id"])
            # file_id is voucher_id; look up page file_id
            grp = get_voucher_group(fid, groups_dir=self.groups_dir)
            pfid = grp["pages"][0]["file_id"]
            return {
                "provider": "demo",
                "model_id": "demo/test",
                "latency_ms": 5.0,
                "input_tokens": 100,
                "output_tokens": 50,
                "error": None,
                "extracted": docs_by_fid[pfid],
            }

        with patch("engine.batch_queue.run_env_extraction", side_effect=_fake_extract):
            batch = bq_mod.start_batch(
                groups,
                upload_dir=self.uploads_dir,
                groups_dir=self.groups_dir,
                audit_path=self.grouping_audit_path,
                index_path=self.index_path,
            )
            await bq_mod._TASKS[batch["batch_id"]]

        bid = batch["batch_id"]
        bq_mod._BATCHES.clear()
        b_view = self.client.get(f"/api/batches/{bid}").json()
        # High-confidence [chk1, inv1] persisted into 1 consolidated voucher; medium-confidence [chk2, inv2] kept separate for review
        self.assertEqual(len(b_view["review_items"]), 3)
        auto_items = [it for it in b_view["review_items"] if it.get("grouping_origin") == "auto_grouped"]
        self.assertEqual(len(auto_items), 1)
        self.assertEqual([p["file_id"] for p in auto_items[0]["pages"]], ["f_sc0001", "f_sc0002"])

        # Re-running auto-group is idempotent (no duplicate groups created)
        r_ag2 = self.client.post("/api/vouchers/auto-group", json={"batch_id": bid, "auto_merge": True})
        self.assertEqual(r_ag2.status_code, 200)
        self.assertEqual(r_ag2.json()["auto_merged"], [])

        # Dashboard & batch grouping endpoint distinguish persisted auto-grouped vs medium-confidence suggestion
        dash = self.client.get(f"/api/dashboard?batch_id={bid}").json()
        self.assertEqual(dash["metrics"]["auto_grouped_count"], 1)
        self.assertEqual(dash["metrics"]["groups_requiring_confirmation"], 1)
        grp_rep = dash["grouping_report"]
        self.assertEqual(len(grp_rep["persisted_groups"]), 1)
        self.assertEqual(grp_rep["persisted_groups"][0]["grouping_origin"], "auto_grouped")
        self.assertEqual(len(grp_rep["suggested_groups"]), 1)
        self.assertEqual(grp_rep["suggested_groups"][0]["confidence"], "medium")

    def test_2_confirm_suggestion_persists_with_history_and_order_after_reload(self):
        bid = "b_sc0002"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        specs = [("chk2.jpg", _inw_doc(inv_ref="", amount="500.00")), ("inv2.jpg", _inv_doc(invoice_no="198", total="500.00"))]
        groups = self._seed_groups(specs)
        items = []
        for idx, (grp, (fname, ext)) in enumerate(zip(groups, specs)):
            vid = grp["voucher_id"]
            update_voucher_status(vid, "extracted", groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)
            items.append({"index": idx, "file_id": vid, "voucher_id": vid, "pages": grp["pages"], "filename": fname, "relative_path": fname, "page_count": 1, "status": "extracted"})
            (res_dir / f"{vid}.json").write_text(json.dumps({"file_id": vid, "voucher_id": vid, "filename": fname, "page_count": 1, "pages": grp["pages"], "extracted": ext}), encoding="utf-8")
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps({"batch_id": bid, "status": "completed", "total_files": 2, "total_images": 2, "items": items}), encoding="utf-8")

        g_rep = self.client.get(f"/api/batches/{bid}/grouping").json()["grouping_report"]
        self.assertEqual(len(g_rep["suggested_groups"]), 1)
        sug = g_rep["suggested_groups"][0]

        r_conf = self.client.post(
            "/api/vouchers/confirm-suggestion",
            json={"batch_id": bid, "voucher_ids": sug["voucher_ids"], "expected_page_keys": sug["expected_page_keys"]},
        )
        self.assertEqual(r_conf.status_code, 200)
        merged_id = r_conf.json()["voucher"]["voucher_id"]

        # Simulate page refresh / server reload
        bq_mod._BATCHES.clear()
        b_after = self.client.get(f"/api/batches/{bid}").json()
        self.assertEqual([it["file_id"] for it in b_after["review_items"]], [merged_id])
        self.assertEqual(b_after["review_items"][0]["grouping_origin"], "confirmed_suggestion")
        self.assertEqual([p["file_id"] for p in b_after["review_items"][0]["pages"]], ["f_sc0001", "f_sc0002"])

        # Original OCR & audit history preserved
        self.assertEqual(self.client.get(f"/api/batches/{bid}/result/{groups[0]['voucher_id']}").status_code, 200)
        audit = self.client.get(f"/api/batches/{bid}/result/{merged_id}/audit").json()["events"]
        self.assertIn("merge", [e["action"] for e in audit])

        # Stale/duplicate confirmation blocked
        r_dup = self.client.post(
            "/api/vouchers/confirm-suggestion",
            json={"batch_id": bid, "voucher_ids": sug["voucher_ids"], "expected_page_keys": sug["expected_page_keys"]},
        )
        self.assertEqual(r_dup.status_code, 400)

    def test_3_reject_suggestion_persists_across_refresh_and_blocks_reconfirm(self):
        bid = "b_sc0003"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        specs = [("chk2.jpg", _inw_doc(inv_ref="", amount="500.00")), ("inv2.jpg", _inv_doc(invoice_no="198", total="500.00"))]
        groups = self._seed_groups(specs)
        items = []
        for idx, (grp, (fname, ext)) in enumerate(zip(groups, specs)):
            vid = grp["voucher_id"]
            update_voucher_status(vid, "extracted", groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)
            items.append({"index": idx, "file_id": vid, "voucher_id": vid, "pages": grp["pages"], "filename": fname, "relative_path": fname, "page_count": 1, "status": "extracted"})
            (res_dir / f"{vid}.json").write_text(json.dumps({"file_id": vid, "voucher_id": vid, "filename": fname, "page_count": 1, "pages": grp["pages"], "extracted": ext}), encoding="utf-8")
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps({"batch_id": bid, "status": "completed", "total_files": 2, "total_images": 2, "items": items}), encoding="utf-8")

        sug = self.client.get(f"/api/batches/{bid}/grouping").json()["grouping_report"]["suggested_groups"][0]
        r_rej = self.client.post(
            "/api/vouchers/reject-suggestion",
            json={"batch_id": bid, "voucher_ids": sug["voucher_ids"], "reason": "Unrelated receipt"},
        )
        self.assertEqual(r_rej.status_code, 200)
        self.assertEqual(r_rej.json()["status"], "rejected")

        # Reload after refresh: suggestion must stay dismissed, both documents kept separate
        bq_mod._BATCHES.clear()
        g_after = self.client.get(f"/api/batches/{bid}/grouping").json()["grouping_report"]
        self.assertEqual(g_after["suggested_groups"], [])
        self.assertEqual(len(g_after["rejected_suggestions"]), 1)
        self.assertEqual(g_after["kept_separate_count"], 2)

        dash = self.client.get(f"/api/dashboard?batch_id={bid}").json()
        self.assertEqual(dash["metrics"]["groups_requiring_confirmation"], 0)
        self.assertEqual(dash["metrics"]["kept_separate_count"], 2)

        # Confirming a rejected suggestion is blocked to prevent accidental merges
        r_conf_rej = self.client.post(
            "/api/vouchers/confirm-suggestion",
            json={"batch_id": bid, "voucher_ids": sug["voucher_ids"], "expected_page_keys": sug["expected_page_keys"]},
        )
        self.assertEqual(r_conf_rej.status_code, 400)

        # Audit log recorded reject_suggestion
        evs = get_voucher_audit_events(sug["voucher_ids"][0], audit_path=self.grouping_audit_path)
        self.assertIn("reject_suggestion", [e["operation"] for e in evs])

        # Verify UI elements exist in static/index.html and static/app.js
        html = Path("static/index.html").read_text(encoding="utf-8")
        app_js = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn('id="revGroupingBanner"', html)
        self.assertIn("/api/vouchers/reject-suggestion", app_js)
        self.assertIn("Auto-Grouped (High Confidence)", app_js)
        self.assertIn("Medium Confidence", app_js)

    def test_4_nested_merge_mark_reviewed_propagates_to_leaf_pages_and_clears_stale_acc_ui(self):
        bid = "b_sc0004"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        # Page 0: inward checklist; Pages 1 & 2: two-page invoice merged first (`auto_grouped`), then merged with Page 0 (`confirmed_suggestion`)
        specs = [
            ("chk.jpg", _inw_doc(inv_ref="", amount="500.00")),
            ("inv_p1.jpg", _inv_doc(invoice_no="205", total="500.00")),
            ("inv_p2.jpg", _inv_doc(invoice_no="205", total="500.00")),
        ]
        groups = self._seed_groups(specs)
        v_chk, v_p1, v_p2 = groups[0]["voucher_id"], groups[1]["voucher_id"], groups[2]["voucher_id"]
        items = []
        for idx, (grp, (fname, ext)) in enumerate(zip(groups, specs)):
            vid = grp["voucher_id"]
            update_voucher_status(vid, "extracted", groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)
            items.append({"index": idx, "file_id": vid, "voucher_id": vid, "pages": grp["pages"], "filename": fname, "relative_path": fname, "page_count": 1, "status": "extracted"})
            (res_dir / f"{vid}.json").write_text(json.dumps({"file_id": vid, "voucher_id": vid, "filename": fname, "page_count": 1, "pages": grp["pages"], "extracted": ext}), encoding="utf-8")
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps({"batch_id": bid, "status": "completed", "total_files": 3, "total_images": 3, "items": items}), encoding="utf-8")

        # Level-1 merge (inv_p1 + inv_p2)
        m1 = self.client.post("/api/vouchers/merge", json={"voucher_ids": [v_p1, v_p2], "batch_id": bid})
        self.assertEqual(m1.status_code, 200)
        mid_vid = m1.json()["voucher"]["voucher_id"]

        # Level-2 merge (chk + mid_vid)
        m2 = self.client.post("/api/vouchers/merge", json={"voucher_ids": [v_chk, mid_vid], "batch_id": bid})
        self.assertEqual(m2.status_code, 200)
        top_vid = m2.json()["voucher"]["voucher_id"]

        # Mark only the top consolidated voucher as reviewed -> all leaf items must also become 'reviewed'
        r_rev = self.client.post(f"/api/batches/{bid}/result/{top_vid}/mark-reviewed", json={"actor": "reviewer"})
        self.assertEqual(r_rev.status_code, 200)

        man = json.loads((self.batches_dir / bid / "manifest.json").read_text(encoding="utf-8"))
        statuses_by_vid = {it["voucher_id"]: it["status"] for it in man["items"]}
        self.assertEqual(statuses_by_vid[top_vid], "reviewed")
        self.assertEqual(statuses_by_vid[mid_vid], "reviewed")
        self.assertEqual(statuses_by_vid[v_chk], "reviewed")
        self.assertEqual(statuses_by_vid[v_p1], "reviewed")
        self.assertEqual(statuses_by_vid[v_p2], "reviewed")

        # Accounting prepare must NOT return 400 on nested merged transactions
        r_prep = self.client.post("/api/accounting/prepare", json={"batch_id": bid, "file_id": top_vid})
        self.assertEqual(r_prep.status_code, 200, r_prep.text)
        self.assertTrue(r_prep.json()["review_gate_ok"])

        # Frontend clears stale Accounting DOM both before batch fetch and when prepare fails with HTTP error
        app_js = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn("loadAccountingTransactions(preferredBatchId = null) {\n  _resetAccOverrides();\n  _resetAccountingUi();", app_js)
        self.assertIn("_resetAccOverrides();\n    _resetAccountingUi();\n    $(\"accTxId\").value", app_js)


if __name__ == "__main__":
    unittest.main()
