from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.batch_queue import recover_interrupted_batches, retry_interrupted_batch
from engine.grouper import create_voucher_group


class TestDashboardPerformanceAndImportCounts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.prep_dir = self.root / "accounting_prep"
        self.index_path = self.root / "upload_index.json"
        self.grouping_audit_path = self.root / "grouping_audit.jsonl"
        self.correction_audit_path = self.root / "correction_audit.jsonl"
        self.idem_store_path = self.root / "idempotency_store.json"
        for d in (self.uploads_dir, self.batches_dir, self.groups_dir, self.prep_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.inv_bytes = Path("tests/fixtures/synthetic_invoice.jpg").read_bytes()
        self.chk_bytes = Path("tests/fixtures/synthetic_checklist.jpg").read_bytes()

        self._patches = [
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "ACCOUNTING_PREP_DIR", self.prep_dir),
            patch.object(app_mod, "UPLOAD_INDEX_FILE", self.index_path),
            patch.object(app_mod, "GROUPING_AUDIT_FILE", self.grouping_audit_path),
            patch.object(app_mod, "CORRECTION_AUDIT_FILE", self.correction_audit_path),
            patch.object(app_mod, "TALLY_IDEMPOTENCY_STORE", self.idem_store_path),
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

    def tearDown(self) -> None:
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _seed_batch_with_two_docs(self) -> tuple[str, str, str]:
        f1, f2 = "f_dash1111", "f_dash2222"
        (self.uploads_dir / f1).mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / f2).mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / f1 / "page_0.jpg").write_bytes(self.chk_bytes)
        (self.uploads_dir / f2 / "page_0.jpg").write_bytes(self.inv_bytes)

        g1 = create_voucher_group(
            label="chk.jpg",
            pages=[{"file_id": f1, "page_idx": 0}],
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.grouping_audit_path,
        )
        g2 = create_voucher_group(
            label="inv.jpg",
            pages=[{"file_id": f2, "page_idx": 0}],
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.grouping_audit_path,
        )
        v1, v2 = g1["voucher_id"], g2["voucher_id"]
        bid = "b_dash1234"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        (self.batches_dir / bid / "manifest.json").write_text(
            json.dumps(
                {
                    "batch_id": bid,
                    "status": "completed",
                    "total_files": 2,
                    "total_images": 2,
                    "completed_count": 2,
                    "error_count": 0,
                    "started_at": "2026-12-16T05:00:00+00:00",
                    "finished_at": "2026-12-16T05:00:10+00:00",
                    "items": [
                        {"index": 0, "file_id": v1, "voucher_id": v1, "filename": "chk.jpg", "status": "extracted"},
                        {"index": 1, "file_id": v2, "voucher_id": v2, "filename": "inv.jpg", "status": "extracted"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        (res_dir / f"{v1}.json").write_text(
            json.dumps(
                {
                    "file_id": v1,
                    "voucher_id": v1,
                    "extracted": {
                        "document_type": "MATERIAL INWARD CHECK LIST",
                        "fields": [
                            {"original_label": "Amount", "generated_key": "amount", "raw_value": "2006.00"},
                            {"original_label": "Authorized Signatory", "generated_key": "authorized_signatory", "raw_value": "For Unique Copiers And Services"},
                        ],
                        "tables": [],
                        "raw_ocr": {"raw_text": "MATERIAL INWARD CHECK LIST 2006.00"},
                    },
                }
            ),
            encoding="utf-8",
        )
        (res_dir / f"{v2}.json").write_text(
            json.dumps(
                {
                    "file_id": v2,
                    "voucher_id": v2,
                    "extracted": {
                        "document_type": "Invoice",
                        "fields": [
                            {"original_label": "Company Name", "generated_key": "company_name", "raw_value": "M/s. UNIQUE COPIERS & SERVICES"},
                            {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "197"},
                            {"original_label": "Total Amount", "generated_key": "total_amount", "raw_value": "2006.00"},
                        ],
                        "tables": [],
                        "raw_ocr": {"raw_text": "INVOICE 197 2006.00"},
                    },
                }
            ),
            encoding="utf-8",
        )
        return bid, v1, v2

    def test_dashboard_reuses_grouping_cache_and_invalidates_on_change(self):
        bid, v1, v2 = self._seed_batch_with_two_docs()
        client = TestClient(app_mod.app)

        real_analyze = app_mod.analyze_and_group_vouchers
        with patch.object(app_mod, "analyze_and_group_vouchers", wraps=real_analyze) as spy:
            r1 = client.get("/api/dashboard")
            self.assertEqual(r1.status_code, 200)
            self.assertFalse(r1.json()["grouping_report_cached"])
            self.assertEqual(spy.call_count, 1)

            # Repeated Dashboard calls reuse cached summary without calling analyze_and_group_vouchers again
            r2 = client.get("/api/dashboard")
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.json()["grouping_report_cached"])
            self.assertEqual(spy.call_count, 1)

            # Mutate via correction -> invalidates summary cache and triggers fresh recompute
            rc = client.post(
                f"/api/batches/{bid}/result/{v1}/correct",
                json={
                    "corrected_extracted": {
                        "document_type": "MATERIAL INWARD CHECK LIST",
                        "fields": [
                            {"original_label": "Amount", "generated_key": "amount", "raw_value": "2006.00"},
                            {"original_label": "Authorized Signatory", "generated_key": "authorized_signatory", "raw_value": "For Unique Copiers And Services"},
                        ],
                        "tables": [],
                        "raw_ocr": {"raw_text": "MATERIAL INWARD CHECK LIST 2006.00"},
                    },
                    "mark_reviewed": True,
                },
            )
            self.assertEqual(rc.status_code, 200)

            r3 = client.get("/api/dashboard")
            self.assertEqual(r3.status_code, 200)
            self.assertFalse(r3.json()["grouping_report_cached"])
            self.assertEqual(r3.json()["metrics"]["transactions_ready_for_accounting"], 1)
            self.assertEqual(spy.call_count, 2)

            # Mutate grouping via merge -> invalidates summary cache and updates counts
            rm = client.post("/api/vouchers/merge", json={"voucher_ids": [v1, v2]})
            self.assertEqual(rm.status_code, 200)

            r4 = client.get("/api/dashboard")
            self.assertEqual(r4.status_code, 200)
            self.assertFalse(r4.json()["grouping_report_cached"])
            self.assertEqual(r4.json()["metrics"]["accounting_transactions"], 1)

            # Subsequent call uses cached summary again
            r5 = client.get("/api/dashboard")
            self.assertTrue(r5.json()["grouping_report_cached"])

    def test_dashboard_counts_only_app_imported_vouchers_preserving_poc_records(self):
        self._seed_batch_with_two_docs()
        # Store has 2 standalone POC vouchers + 1 application voucher committed, plus 1 pending app voucher
        poc_and_app_store = {
            "vouchers": {
                "VOCR-POC00000001": {"voucher_uid": "VOCR-POC00000001", "state": "COMMITTED"},
                "VOCR-POC00000002": {"voucher_uid": "VOCR-POC00000002", "state": "COMMITTED"},
                "VOCR-APP00000001": {"voucher_uid": "VOCR-APP00000001", "state": "COMMITTED"},
            }
        }
        self.idem_store_path.write_text(json.dumps(poc_and_app_store, indent=2), encoding="utf-8")

        (self.prep_dir / "b_dash1234__v_1.json").write_text(
            json.dumps({"batch_id": "b_dash1234", "file_id": "v_1", "voucher_uid": "VOCR-APP00000001", "ready_for_tally": True}),
            encoding="utf-8",
        )
        (self.prep_dir / "b_dash1234__v_2.json").write_text(
            json.dumps({"batch_id": "b_dash1234", "file_id": "v_2", "voucher_uid": "VOCR-APP00000002", "ready_for_tally": True}),
            encoding="utf-8",
        )

        client = TestClient(app_mod.app)
        res = client.get("/api/dashboard").json()
        self.assertEqual(res["metrics"]["vouchers_ready_for_tally"], 2)
        self.assertEqual(res["metrics"]["successfully_imported_vouchers"], 1)
        self.assertEqual(res["metrics"]["poc_imported_vouchers"], 2)

        # POC records in idempotency store remain untouched
        store_after = json.loads(self.idem_store_path.read_text(encoding="utf-8"))
        self.assertEqual(len(store_after["vouchers"]), 3)

    def test_dashboard_returns_zero_when_no_active_batches_even_with_staged_uploads(self):
        fid = "f_staged01"
        (self.uploads_dir / fid).mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / fid / "page_0.jpg").write_bytes(self.inv_bytes)
        g = create_voucher_group(
            label="staged_only.jpg",
            pages=[{"file_id": fid, "page_idx": 0}],
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.grouping_audit_path,
        )
        client = TestClient(app_mod.app)
        dash = client.get("/api/dashboard").json()
        self.assertIsNone(dash["selected_batch"])
        self.assertEqual(dash["metrics"]["total_uploaded_pages"], 0)
        self.assertEqual(dash["metrics"]["identified_documents"], 0)
        self.assertEqual(dash["metrics"]["accounting_transactions"], 0)

        # Clearing staged uploads removes the uploaded VoucherGroup and unreferenced upload folder
        clr = client.post("/api/files/clear-staged", json={"file_ids": [fid]})
        self.assertEqual(clr.status_code, 200)
        self.assertFalse((self.groups_dir / f"{g['voucher_id']}.json").exists())
        self.assertFalse((self.uploads_dir / fid).exists())


class TestBatchCrashRecoveryAndRetry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.audit_path = self.root / "grouping_audit.jsonl"
        for d in (self.uploads_dir, self.batches_dir, self.groups_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.img_bytes = Path("tests/fixtures/synthetic_checklist.jpg").read_bytes()

        self._patches = [
            patch.object(bq_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(bq_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(bq_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(bq_mod, "GROUPING_AUDIT_FILE", self.audit_path),
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "GROUPING_AUDIT_FILE", self.audit_path),
        ]
        for p in self._patches:
            p.start()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()

    def tearDown(self) -> None:
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _seed_interrupted_batch(self) -> tuple[str, list[str]]:
        fids = ["f_rec00001", "f_rec00002", "f_rec00003", "f_rec00004"]
        vids = []
        for idx, fid in enumerate(fids):
            (self.uploads_dir / fid).mkdir(parents=True, exist_ok=True)
            (self.uploads_dir / fid / "page_0.jpg").write_bytes(self.img_bytes)
            g = create_voucher_group(
                label=f"doc_{idx + 1}.jpg",
                pages=[{"file_id": fid, "page_idx": 0}],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.audit_path,
            )
            vids.append(g["voucher_id"])

        bid = "b_crashed1"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)

        # Item 0: completed before crash (already has saved result JSON)
        (res_dir / f"{vids[0]}.json").write_text(
            json.dumps(
                {
                    "file_id": vids[0],
                    "voucher_id": vids[0],
                    "latency_ms": 120.0,
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "error": None,
                    "extracted": {"document_type": "Checklist", "fields": [], "tables": [], "review_required": False},
                }
            ),
            encoding="utf-8",
        )
        # Item 1: failed before crash (error result on disk)
        (res_dir / f"{vids[1]}.json").write_text(
            json.dumps({"file_id": vids[1], "voucher_id": vids[1], "error": "TimeoutError: API timeout", "extracted": None}),
            encoding="utf-8",
        )
        # Items 2 & 3: processing and queued when server crashed (no result JSON)
        manifest = {
            "batch_id": bid,
            "provider": "gemini",
            "model_id": "gemini-3.5-flash-lite",
            "concurrency": 1,
            "status": "running",
            "total_files": 4,
            "total_images": 4,
            "completed_count": 1,
            "error_count": 1,
            "avg_latency_ms": 120.0,
            "total_elapsed_ms": 500.0,
            "started_at": "2026-12-16T05:00:00+00:00",
            "finished_at": None,
            "items": [
                {"index": 0, "file_id": vids[0], "voucher_id": vids[0], "pages": [{"file_id": fids[0], "page_idx": 0}], "filename": "doc_1.jpg", "relative_path": "doc_1.jpg", "page_count": 1, "status": "extracted", "latency_ms": 120.0, "input_tokens": 100, "output_tokens": 50, "error": None},
                {"index": 1, "file_id": vids[1], "voucher_id": vids[1], "pages": [{"file_id": fids[1], "page_idx": 0}], "filename": "doc_2.jpg", "relative_path": "doc_2.jpg", "page_count": 1, "status": "failed", "latency_ms": 200.0, "input_tokens": 0, "output_tokens": 0, "error": "TimeoutError: API timeout"},
                {"index": 2, "file_id": vids[2], "voucher_id": vids[2], "pages": [{"file_id": fids[2], "page_idx": 0}], "filename": "doc_3.jpg", "relative_path": "doc_3.jpg", "page_count": 1, "status": "processing", "latency_ms": None, "input_tokens": 0, "output_tokens": 0, "error": None},
                {"index": 3, "file_id": vids[3], "voucher_id": vids[3], "pages": [{"file_id": fids[3], "page_idx": 0}], "filename": "doc_4.jpg", "relative_path": "doc_4.jpg", "page_count": 1, "status": "queued", "latency_ms": None, "input_tokens": 0, "output_tokens": 0, "error": None},
            ],
        }
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return bid, vids

    def test_startup_recovery_and_safe_retry_without_rerunning_completed(self):
        bid, vids = self._seed_interrupted_batch()

        recovered = recover_interrupted_batches(
            batches_dir=self.batches_dir,
            groups_dir=self.groups_dir,
            audit_path=self.audit_path,
        )
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["status"], "interrupted")
        self.assertEqual(recovered[0]["completed"], 1)
        self.assertEqual(recovered[0]["errors"], 1)
        self.assertEqual(recovered[0]["interrupted"], 2)

        saved_manifest = json.loads((self.batches_dir / bid / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_manifest["status"], "interrupted")
        self.assertEqual(saved_manifest["items"][0]["status"], "extracted")
        self.assertEqual(saved_manifest["items"][1]["status"], "failed")
        self.assertEqual(saved_manifest["items"][2]["status"], "interrupted")
        self.assertEqual(saved_manifest["items"][3]["status"], "interrupted")
        self.assertEqual(saved_manifest["recovery_history"][0]["action"], "startup_recovery")

        # Now retry only interrupted items inside an event loop
        called_fids: list[str] = []

        async def fake_extract(*, file_id: str, **kwargs):
            called_fids.append(file_id)
            if file_id == vids[3]:
                return {
                    "provider": "demo",
                    "model_id": "demo",
                    "extracted": None,
                    "error": "Simulated API failure on doc_4",
                    "latency_ms": 25.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                }
            return {
                "provider": "demo",
                "model_id": "demo",
                "extracted": {"document_type": "Checklist", "fields": [{"original_label": "Amt", "raw_value": "500"}], "tables": [], "review_required": False},
                "error": None,
                "latency_ms": 30.0,
                "input_tokens": 50,
                "output_tokens": 20,
            }

        async def _run_retry():
            with patch("engine.batch_queue.run_env_extraction", side_effect=fake_extract):
                retry_interrupted_batch(
                    bid,
                    include_failed=False,
                    upload_dir=self.uploads_dir,
                    groups_dir=self.groups_dir,
                    audit_path=self.audit_path,
                )
                task = bq_mod._TASKS.get(bid)
                if task:
                    await task

        asyncio.run(_run_retry())

        # Completed item (vids[0]) and already-failed item (vids[1]) were NOT rerun
        self.assertEqual(set(called_fids), {vids[2], vids[3]})

        final_manifest = json.loads((self.batches_dir / bid / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(final_manifest["status"], "completed")
        self.assertEqual(final_manifest["completed_count"], 2)
        self.assertEqual(final_manifest["error_count"], 2)
        self.assertEqual(final_manifest["interrupted_count"], 0)
        # Original completed result on disk remains untouched
        res0 = json.loads((self.batches_dir / bid / "results" / f"{vids[0]}.json").read_text(encoding="utf-8"))
        self.assertEqual(res0["latency_ms"], 120.0)

    def test_stale_running_batch_with_all_terminal_items_auto_finalizes_and_syncs_grouping(self):
        fids = ["f_stale001", "f_stale002"]
        vids = []
        for idx, fid in enumerate(fids):
            (self.uploads_dir / fid).mkdir(parents=True, exist_ok=True)
            (self.uploads_dir / fid / "page_0.jpg").write_bytes(self.img_bytes)
            g = create_voucher_group(
                label=f"stale_{idx + 1}.jpg",
                pages=[{"file_id": fid, "page_idx": 0}],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.audit_path,
            )
            vids.append(g["voucher_id"])

        bid = "b_stale001"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)

        (res_dir / f"{vids[0]}.json").write_text(
            json.dumps(
                {
                    "file_id": vids[0],
                    "voucher_id": vids[0],
                    "latency_ms": 100.0,
                    "input_tokens": 50,
                    "output_tokens": 30,
                    "error": None,
                    "extracted": {
                        "document_type": "Tax Invoice",
                        "fields": [
                            {"original_label": "Invoice No", "generated_key": "invoice_number", "raw_value": "INV-9001"},
                            {"original_label": "Seller", "generated_key": "seller_name", "raw_value": "ALPHA SUPPLIES"},
                            {"original_label": "GSTIN", "generated_key": "gstin", "raw_value": "33AASFA2066J1ZC"},
                            {"original_label": "Grand Total", "generated_key": "total", "raw_value": "1416.00"},
                        ],
                        "tables": [],
                        "review_required": False,
                        "raw_ocr": {"raw_text": "TAX INVOICE INV-9001 ALPHA SUPPLIES 33AASFA2066J1ZC 1416.00"},
                    },
                }
            ),
            encoding="utf-8",
        )
        (res_dir / f"{vids[1]}.json").write_text(
            json.dumps(
                {
                    "file_id": vids[1],
                    "voucher_id": vids[1],
                    "latency_ms": 90.0,
                    "input_tokens": 40,
                    "output_tokens": 25,
                    "error": None,
                    "extracted": {
                        "document_type": "Material Inward Check List",
                        "fields": [
                            {"original_label": "Invoice No", "generated_key": "invoice_number", "raw_value": "INV-9001"},
                            {"original_label": "Supplier", "generated_key": "supplier_name", "raw_value": "ALPHA SUPPLIES"},
                            {"original_label": "Amount", "generated_key": "amount", "raw_value": "1416.00"},
                        ],
                        "tables": [],
                        "review_required": True,
                        "raw_ocr": {"raw_text": "MATERIAL INWARD CHECK LIST INV-9001 ALPHA SUPPLIES 1416.00"},
                    },
                }
            ),
            encoding="utf-8",
        )

        manifest = {
            "batch_id": bid,
            "provider": "demo",
            "model_id": "demo",
            "status": "running",
            "total_files": 2,
            "total_images": 2,
            "completed_count": None,
            "error_count": None,
            "interrupted_count": 0,
            "avg_latency_ms": 0.0,
            "total_elapsed_ms": 0.0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": None,
            "items": [
                {
                    "index": 0,
                    "file_id": vids[0],
                    "voucher_id": vids[0],
                    "pages": [{"file_id": fids[0], "page_idx": 0}],
                    "filename": "stale_1.jpg",
                    "relative_path": "stale_1.jpg",
                    "page_count": 1,
                    "status": "extracted",
                },
                {
                    "index": 1,
                    "file_id": vids[1],
                    "voucher_id": vids[1],
                    "pages": [{"file_id": fids[1], "page_idx": 0}],
                    "filename": "stale_2.jpg",
                    "relative_path": "stale_2.jpg",
                    "page_count": 1,
                    "status": "review_required",
                },
            ],
        }
        (self.batches_dir / bid / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        client = TestClient(app_mod.app)
        dash = client.get(f"/api/dashboard?batch_id={bid}").json()
        self.assertEqual(dash["selected_batch"]["status"], "completed")
        self.assertEqual(dash["metrics"]["accounting_transactions"], 1)
        self.assertEqual(dash["metrics"]["pending_extraction_reviews"], 1)
        self.assertEqual(dash["metrics"]["auto_grouped_count"], 1)

        batch_resp = client.get(f"/api/batches/{bid}").json()
        self.assertEqual(batch_resp["status"], "completed")
        self.assertTrue(batch_resp.get("auto_grouped_on_complete"))
        self.assertEqual(len(batch_resp["review_items"]), 1)

    def test_running_batch_with_in_flight_items_is_not_prematurely_finalized_by_get_batch(self):
        fid = "f_inflight1"
        (self.uploads_dir / fid).mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / fid / "page_0.jpg").write_bytes(self.img_bytes)
        g = create_voucher_group(
            label="inflight.jpg",
            pages=[{"file_id": fid, "page_idx": 0}],
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )
        vid = g["voucher_id"]
        bid = "b_inflight1"
        (self.batches_dir / bid).mkdir(parents=True, exist_ok=True)
        (self.batches_dir / bid / "manifest.json").write_text(
            json.dumps(
                {
                    "batch_id": bid,
                    "provider": "demo",
                    "model_id": "demo",
                    "status": "running",
                    "total_files": 1,
                    "total_images": 1,
                    "completed_count": 0,
                    "error_count": 0,
                    "interrupted_count": 0,
                    "avg_latency_ms": 0.0,
                    "total_elapsed_ms": 0.0,
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "items": [
                        {
                            "index": 0,
                            "file_id": vid,
                            "voucher_id": vid,
                            "pages": [{"file_id": fid, "page_idx": 0}],
                            "filename": "inflight.jpg",
                            "relative_path": "inflight.jpg",
                            "page_count": 1,
                            "status": "queued",
                        }
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        batch_view = bq_mod.get_batch(bid)
        self.assertIsNotNone(batch_view)
        self.assertEqual(batch_view["status"], "running")


if __name__ == "__main__":
    unittest.main()
