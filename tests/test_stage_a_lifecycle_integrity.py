from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.grouper import (
    create_voucher_group,
    get_voucher_group,
    list_active_voucher_groups,
    merge_vouchers,
    split_voucher,
    update_voucher_status,
)
from engine.transaction_grouping import analyze_and_group_vouchers, confirm_suggested_group


def _inv_doc(invoice_no: str = "197", supplier: str = "Unique Copiers & Services", total: str = "2006.00") -> dict:
    return {
        "document_type": "Tax Invoice",
        "fields": [
            {"original_label": "Supplier Name", "raw_value": supplier, "normalized_value": supplier, "source_page": 1, "section": "Header"},
            {"original_label": "Invoice No", "raw_value": invoice_no, "normalized_value": invoice_no, "source_page": 1, "section": "Header"},
            {"original_label": "Dated", "raw_value": "20-Aug-2025", "normalized_value": "2025-08-20", "source_page": 1, "section": "Header"},
            {"original_label": "Total Amount", "raw_value": total, "normalized_value": total, "source_page": 1, "section": "Totals"},
        ],
        "tables": [],
        "raw_ocr": {"raw_text": f"TAX INVOICE\n{supplier}\nInvoice No {invoice_no}\nTotal {total}"},
        "review_required": False,
    }


def _inw_doc(inv_ref: str = "197", supplier: str = "Unique Copiers & Services", amount: str = "2006.00") -> dict:
    fields = [
        {"original_label": "Company Name", "raw_value": "RLT INSTRUMENTATION PVT. LTD.", "normalized_value": "RLT INSTRUMENTATION PVT. LTD.", "source_page": 1, "section": "Header"},
        {"original_label": "Purchase Entry Date", "raw_value": "10-09-2025", "normalized_value": "2025-09-10", "source_page": 1, "section": "Details"},
        {"original_label": "Amount", "raw_value": amount, "normalized_value": amount, "source_page": 1, "section": "Details"},
    ]
    if supplier:
        fields.insert(1, {"original_label": "Supplier Name", "raw_value": supplier, "normalized_value": supplier, "source_page": 1, "section": "Header"})
    if inv_ref:
        fields.append(
            {"original_label": "Original Commercial Inv rec/Not Rec", "raw_value": f"{inv_ref}/Received", "normalized_value": inv_ref, "source_page": 1, "section": "Details"}
        )
    return {
        "document_type": "Material Inward Check List",
        "fields": fields,
        "tables": [],
        "raw_ocr": {"raw_text": f"MATERIAL INWARD CHECK LIST\nAmount {amount}"},
        "review_required": False,
    }


class TestStageALifecycleAndIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.index_path = self.root / "upload_index.json"
        self.grouping_audit_path = self.root / "grouping_audit.jsonl"
        self.correction_audit_path = self.root / "correction_audit.jsonl"
        for d in (self.uploads_dir, self.batches_dir, self.groups_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._patches = [
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "UPLOAD_INDEX_FILE", self.index_path),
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
        for p in reversed(self._patches):
            p.stop()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        self._tmp.cleanup()

    def _seed_batch(self, specs: list[tuple[str, dict, str]]) -> tuple[str, list[str]]:
        bid = "b_stagea01"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        items = []
        vids = []
        for idx, (fname, ext_doc, status) in enumerate(specs):
            fid = f"f_sa000{idx + 1}"
            fdir = self.uploads_dir / fid
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / "page_0.jpg").write_bytes(b"fake-jpg")
            grp = create_voucher_group(
                label=fname,
                pages=[{"file_id": fid, "page_idx": 0}],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.grouping_audit_path,
            )
            vid = grp["voucher_id"]
            update_voucher_status(vid, status, groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)
            vids.append(vid)
            items.append(
                {
                    "index": idx,
                    "file_id": vid,
                    "voucher_id": vid,
                    "pages": [{"file_id": fid, "page_idx": 0, "page_url": f"/api/files/{fid}/page/0"}],
                    "filename": fname,
                    "relative_path": fname,
                    "page_count": 1,
                    "status": status,
                    "latency_ms": 10.0,
                    "input_tokens": 100,
                    "output_tokens": 50,
                }
            )
            (res_dir / f"{vid}.json").write_text(
                json.dumps(
                    {
                        "file_id": vid,
                        "voucher_id": vid,
                        "filename": fname,
                        "page_count": 1,
                        "pages": [{"file_id": fid, "page_idx": 0, "page_url": f"/api/files/{fid}/page/0"}],
                        "extracted": ext_doc,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        manifest = {
            "batch_id": bid,
            "provider": "gemini",
            "model_id": "gemini-3.5-flash-lite",
            "status": "completed",
            "total_files": len(items),
            "total_images": len(items),
            "completed_count": len(items),
            "error_count": 0,
            "items": items,
        }
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return bid, vids

    def test_1_archived_source_vouchers_cannot_be_reactivated(self):
        bid, [v_inw, v_inv] = self._seed_batch([("chk.jpg", _inw_doc(), "extracted"), ("inv.jpg", _inv_doc(), "extracted")])
        r_ag = self.client.post("/api/vouchers/auto-group", json={"batch_id": bid, "auto_merge": True})
        self.assertEqual(r_ag.status_code, 200)
        merged_id = r_ag.json()["auto_merged"][0]["merged_voucher_id"]

        # Direct status reactivation blocked
        with self.assertRaises(ValueError):
            update_voucher_status(v_inw, "reviewed", groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)

        # API approve, correct, and mark-reviewed blocked for archived source vouchers
        self.assertEqual(self.client.post(f"/api/vouchers/{v_inw}/approve", json={"actor": "tester"}).status_code, 400)
        self.assertEqual(
            self.client.post(f"/api/batches/{bid}/result/{v_inw}/correct", json={"corrected_extracted": _inw_doc(), "mark_reviewed": True}).status_code,
            400,
        )
        self.assertEqual(self.client.post(f"/api/batches/{bid}/result/{v_inv}/mark-reviewed", json={"actor": "tester"}).status_code, 400)

        # Simulate interrupted manifest & run crash recovery -> archived parents stay archived
        mpath = self.batches_dir / bid / "manifest.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["status"] = "running"
        mdata["items"][0]["status"] = "processing"
        mpath.write_text(json.dumps(mdata, indent=2), encoding="utf-8")
        bq_mod._BATCHES.clear()
        bq_mod.recover_interrupted_batches(batches_dir=self.batches_dir, groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)

        self.assertEqual(get_voucher_group(v_inw, groups_dir=self.groups_dir)["status"], "archived")
        self.assertEqual(get_voucher_group(v_inv, groups_dir=self.groups_dir)["status"], "archived")
        active = list_active_voucher_groups(self.groups_dir)
        self.assertEqual([g["voucher_id"] for g in active], [merged_id])

        # Legitimate split remains operational on active merged voucher
        r_split = self.client.post(f"/api/vouchers/{merged_id}/split", json={"split_after_index": 0})
        self.assertEqual(r_split.status_code, 200)
        self.assertEqual(get_voucher_group(merged_id, groups_dir=self.groups_dir)["status"], "archived")
        self.assertEqual(len(list_active_voucher_groups(self.groups_dir)), 2)

    def test_2_consolidated_sources_excluded_from_review_and_history_preserved(self):
        bid, [v_inw, v_inv] = self._seed_batch([("chk.jpg", _inw_doc(), "extracted"), ("inv.jpg", _inv_doc(), "extracted")])
        # Record a pre-merge correction event on source v_inw
        r_corr = self.client.post(
            f"/api/batches/{bid}/result/{v_inw}/correct",
            json={"corrected_extracted": _inw_doc(amount="2006"), "reason": "pre-merge edit"},
        )
        self.assertEqual(r_corr.status_code, 200)

        r_ag = self.client.post("/api/vouchers/auto-group", json={"batch_id": bid, "auto_merge": True})
        self.assertEqual(r_ag.status_code, 200)
        merged_id = r_ag.json()["auto_merged"][0]["merged_voucher_id"]

        b_view = self.client.get(f"/api/batches/{bid}").json()
        review_ids = [it["file_id"] for it in b_view["review_items"]]
        self.assertEqual(review_ids, [merged_id])
        self.assertEqual(b_view["total_files"], 1)

        # Original result and consolidated audit lineage remain accessible
        self.assertEqual(self.client.get(f"/api/batches/{bid}/result/{v_inw}").status_code, 200)
        audit = self.client.get(f"/api/batches/{bid}/result/{merged_id}/audit").json()["events"]
        actions = [e["action"] for e in audit]
        self.assertIn("merge", actions)
        self.assertIn("correct", actions)

        # Frontend review controllers use active review_items filtering
        app_js = Path("static/app.js").read_text(encoding="utf-8")
        review_js = Path("static/review.js").read_text(encoding="utf-8")
        self.assertIn("batch.review_items", app_js)
        self.assertIn("currentBatch.review_items", review_js)
        self.assertIn("Original Record &amp; Grouping History", app_js)

    def test_3_move_and_reorder_stay_synchronized_after_reload(self):
        bid, [v_inw, v_inv, v_extra] = self._seed_batch([
            ("chk.jpg", _inw_doc(), "extracted"),
            ("inv.jpg", _inv_doc(), "extracted"),
            ("extra.jpg", _inv_doc(invoice_no="205", supplier="Beta Traders", total="500.00"), "extracted"),
        ])
        rm = self.client.post("/api/vouchers/merge", json={"voucher_ids": [v_inw, v_inv]})
        self.assertEqual(rm.status_code, 200)
        merged_id = rm.json()["voucher"]["voucher_id"]

        # Save user correction on merged voucher before reorder (flat payload matching frontend flattenExtractedDoc)
        merged_res = self.client.get(f"/api/batches/{bid}/result/{merged_id}").json()
        raw_ext = merged_res["extracted"]
        corr = {
            "document_type": raw_ext["document_type"],
            "fields": json.loads(json.dumps(raw_ext["fields"])),
            "tables": json.loads(json.dumps(raw_ext.get("tables") or [])),
            "supporting_documents": json.loads(json.dumps(raw_ext.get("supporting_documents") or [])),
        }
        corr["fields"][0]["raw_value"] = "Edited Value"
        self.assertEqual(
            self.client.post(f"/api/batches/{bid}/result/{merged_id}/correct", json={"corrected_extracted": corr}).status_code,
            200,
        )

        # Reorder [1, 0] -> reload batch from disk (_BATCHES.clear()) and verify
        r_reord = self.client.post(f"/api/vouchers/{merged_id}/reorder", json={"new_order": [1, 0]})
        self.assertEqual(r_reord.status_code, 200)
        bq_mod._BATCHES.clear()

        b_reloaded = self.client.get(f"/api/batches/{bid}").json()
        m_item = next(it for it in b_reloaded["review_items"] if it["file_id"] == merged_id)
        self.assertEqual([p["file_id"] for p in m_item["pages"]], ["f_sa0002", "f_sa0001"])
        res_reloaded = self.client.get(f"/api/batches/{bid}/result/{merged_id}").json()
        self.assertEqual([p["file_id"] for p in res_reloaded["pages"]], ["f_sa0002", "f_sa0001"])
        self.assertEqual(res_reloaded["extracted"]["pages"][0]["document_type"], "Tax Invoice")
        self.assertEqual(res_reloaded["extracted"]["pages"][1]["document_type"], "Material Inward Check List")
        self.assertEqual(res_reloaded["corrected_extracted"]["fields"][0]["raw_value"], "Edited Value")
        self.assertEqual(res_reloaded["corrected_extracted"]["fields"][0]["source_page"], 2)
        self.assertEqual(res_reloaded["corrected_extracted"]["supporting_documents"][0]["source_page"], 2)

        # Move f_sa0001 page from merged_id to v_extra -> verify manifest, results, and accounting sync after reload
        r_move = self.client.post(
            "/api/vouchers/move-page",
            json={
                "source_voucher_id": merged_id,
                "file_id": "f_sa0001",
                "page_idx": 0,
                "target_voucher_id": v_extra,
            },
        )
        self.assertEqual(r_move.status_code, 200)
        bq_mod._BATCHES.clear()

        b_after_move = self.client.get(f"/api/batches/{bid}").json()
        by_id = {it["file_id"]: it for it in b_after_move["review_items"]}
        self.assertEqual(by_id[merged_id]["page_count"], 1)
        self.assertEqual([p["file_id"] for p in by_id[merged_id]["pages"]], ["f_sa0002"])
        self.assertEqual(by_id[v_extra]["page_count"], 2)
        self.assertEqual([p["file_id"] for p in by_id[v_extra]["pages"]], ["f_sa0003", "f_sa0001"])

        res_src = self.client.get(f"/api/batches/{bid}/result/{merged_id}").json()
        res_dst = self.client.get(f"/api/batches/{bid}/result/{v_extra}").json()
        self.assertEqual(res_src["page_count"], 1)
        self.assertEqual(res_src["extracted"]["document_type"], "Tax Invoice")
        self.assertEqual(res_dst["page_count"], 2)
        self.assertEqual(len(res_dst["extracted"]["supporting_documents"]), 1)

        # Emptying merged_id by moving its last page to v_extra retires merged_id
        r_move_last = self.client.post(
            "/api/vouchers/move-page",
            json={
                "source_voucher_id": merged_id,
                "file_id": "f_sa0002",
                "page_idx": 0,
                "target_voucher_id": v_extra,
            },
        )
        self.assertEqual(r_move_last.status_code, 200)
        self.assertEqual(r_move_last.json()["source"]["status"], "archived")
        bq_mod._BATCHES.clear()
        b_after_empty = self.client.get(f"/api/batches/{bid}").json()
        self.assertEqual([it["file_id"] for it in b_after_empty["review_items"]], [v_extra])

    def test_4_merge_and_split_preserve_original_pdf_scan_order(self):
        # Checklist (page 0) comes BEFORE Invoice (page 1) in PDF scan order
        bid, [v_chk, v_inv] = self._seed_batch([
            ("scan_page_0_chk.jpg", _inw_doc(inv_ref="197"), "extracted"),
            ("scan_page_1_inv.jpg", _inv_doc(invoice_no="197"), "extracted"),
        ])

        r_ag = self.client.post("/api/vouchers/auto-group", json={"batch_id": bid, "auto_merge": True})
        self.assertEqual(r_ag.status_code, 200)
        merged_meta = r_ag.json()["auto_merged"][0]
        # Must NOT reverse [v_chk, v_inv] into [v_inv, v_chk]
        self.assertEqual(merged_meta["source_voucher_ids"], [v_chk, v_inv])

        merged_id = merged_meta["merged_voucher_id"]
        m_grp = get_voucher_group(merged_id, groups_dir=self.groups_dir)
        self.assertEqual([p["file_id"] for p in m_grp["pages"]], ["f_sa0001", "f_sa0002"])
        res_m = self.client.get(f"/api/batches/{bid}/result/{merged_id}").json()
        self.assertEqual([p["file_id"] for p in res_m["pages"]], ["f_sa0001", "f_sa0002"])
        self.assertEqual(res_m["extracted"]["document_type"], "Tax Invoice")

        # Suggested group order also preserves scan order when checklist precedes invoice
        recs = [
            {"voucher_id": "v_p1", "group": {"pages": [{"file_id": "f_p1", "page_idx": 0}]}, "extracted": _inw_doc(inv_ref="", supplier="")},
            {"voucher_id": "v_p2", "group": {"pages": [{"file_id": "f_p2", "page_idx": 0}]}, "extracted": _inv_doc(invoice_no="999")},
        ]
        sug_res = analyze_and_group_vouchers(recs, auto_merge=False, groups_dir=self.groups_dir, upload_dir=self.uploads_dir, audit_path=self.grouping_audit_path)
        self.assertEqual(sug_res["suggested_groups"][0]["voucher_ids"], ["v_p1", "v_p2"])

        # Split preserves original scan order: Part 1 gets page 0 (f_sa0001), Part 2 gets page 1 (f_sa0002)
        r_sp = self.client.post(f"/api/vouchers/{merged_id}/split", json={"split_after_index": 0})
        self.assertEqual(r_sp.status_code, 200)
        parts = r_sp.json()["vouchers"]
        self.assertEqual([p["pages"][0]["file_id"] for p in parts], ["f_sa0001", "f_sa0002"])
        bq_mod._BATCHES.clear()
        b_post_split = self.client.get(f"/api/batches/{bid}").json()
        self.assertEqual([it["file_id"] for it in b_post_split["review_items"]], [parts[0]["voucher_id"], parts[1]["voucher_id"]])

    def test_5_historical_manifests_without_review_items_or_page_ocr_map_compatible(self):
        bid = "b_hist001"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / "f_h1").mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / "f_h2").mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / "f_h1" / "page_0.jpg").write_bytes(b"h1")
        (self.uploads_dir / "f_h2" / "page_0.jpg").write_bytes(b"h2")

        g1 = create_voucher_group(label="p1", pages=[{"file_id": "f_h1", "page_idx": 0}], groups_dir=self.groups_dir, upload_dir=self.uploads_dir, audit_path=self.grouping_audit_path)
        g2 = create_voucher_group(label="p2", pages=[{"file_id": "f_h2", "page_idx": 0}], groups_dir=self.groups_dir, upload_dir=self.uploads_dir, audit_path=self.grouping_audit_path)
        gm = merge_vouchers([g1["voucher_id"], g2["voucher_id"]], groups_dir=self.groups_dir, upload_dir=self.uploads_dir, audit_path=self.grouping_audit_path)
        update_voucher_status(gm["voucher_id"], "reviewed", groups_dir=self.groups_dir, audit_path=self.grouping_audit_path)

        # Write a legacy-style manifest WITHOUT `review_items` and a legacy consolidated result WITHOUT `page_ocr_map`
        legacy_manifest = {
            "batch_id": bid,
            "status": "completed",
            "total_files": 1,
            "total_images": 2,
            "completed_count": 1,
            "error_count": 0,
            "items": [
                {"index": 0, "file_id": g1["voucher_id"], "voucher_id": g1["voucher_id"], "pages": [{"file_id": "f_h1", "page_idx": 0}], "filename": "h1.jpg", "relative_path": "h1.jpg", "page_count": 1, "status": "reviewed", "consolidated_into": gm["voucher_id"]},
                {"index": 1, "file_id": g2["voucher_id"], "voucher_id": g2["voucher_id"], "pages": [{"file_id": "f_h2", "page_idx": 0}], "filename": "h2.jpg", "relative_path": "h2.jpg", "page_count": 1, "status": "reviewed", "consolidated_into": gm["voucher_id"]},
                {"index": 2, "file_id": gm["voucher_id"], "voucher_id": gm["voucher_id"], "pages": [{"file_id": "f_h1", "page_idx": 0}, {"file_id": "f_h2", "page_idx": 0}], "filename": "h1+h2", "relative_path": "h1+h2", "page_count": 2, "status": "reviewed", "consolidated": True, "merged_from": [g1["voucher_id"], g2["voucher_id"]]},
            ],
        }
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps(legacy_manifest, indent=2), encoding="utf-8")
        cons_legacy = {
            "document_type": "Tax Invoice",
            "primary_role": "PRIMARY_INVOICE",
            "supporting_documents": [{"source_page": 1, "role": "INWARD_CHECKLIST"}],
            "pages": [_inw_doc(), _inv_doc()],
            "fields": _inv_doc()["fields"],
            "tables": [],
        }
        (res_dir / f"{gm['voucher_id']}.json").write_text(
            json.dumps(
                {
                    "file_id": gm["voucher_id"],
                    "voucher_id": gm["voucher_id"],
                    "filename": "h1+h2",
                    "page_count": 2,
                    "pages": [
                        {"file_id": "f_h1", "page_idx": 0, "page_url": "/api/files/f_h1/page/0"},
                        {"file_id": "f_h2", "page_idx": 0, "page_url": "/api/files/f_h2/page/0"},
                    ],
                    "extracted": cons_legacy,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # Compatibility check: get_batch dynamically builds review_items, reorder & split backfill from legacy pages
        b_view = self.client.get(f"/api/batches/{bid}").json()
        self.assertEqual([it["file_id"] for it in b_view["review_items"]], [gm["voucher_id"]])
        r_reord = self.client.post(f"/api/vouchers/{gm['voucher_id']}/reorder", json={"new_order": [1, 0]})
        self.assertEqual(r_reord.status_code, 200)
        res_after = self.client.get(f"/api/batches/{bid}/result/{gm['voucher_id']}").json()
        self.assertEqual([p["file_id"] for p in res_after["pages"]], ["f_h2", "f_h1"])
        self.assertIn("page_ocr_map", res_after)
        self.assertEqual(len(self.client.get(f"/api/accounting/transactions?batch_id={bid}").json()["transactions"]), 1)


if __name__ == "__main__":
    unittest.main()
