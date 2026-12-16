from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image, ImageEnhance

import app as app_mod
import engine.batch_queue as bq_mod
from engine.grouper import (
    create_voucher_group,
    get_voucher_audit_events,
    get_voucher_group,
    list_active_voucher_groups,
    merge_vouchers,
    move_page,
    register_upload_and_check_duplicates,
    reorder_voucher_pages,
    split_voucher,
)


def _make_jpeg_bytes(seed_bytes: bytes, brightness: float = 1.0) -> bytes:
    img = Image.open(io.BytesIO(seed_bytes)).convert("RGB")
    if brightness != 1.0:
        img = ImageEnhance.Brightness(img).enhance(brightness)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class TestDuplicateDetectionAndGrouping(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.groups_dir = self.root / "voucher_groups"
        self.index_path = self.root / "upload_index.json"
        self.audit_path = self.root / "grouping_audit.jsonl"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.groups_dir.mkdir(parents=True, exist_ok=True)

        self.inv_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg").read_bytes()
        self.chk_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg").read_bytes()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_upload(self, file_id: str, pages: list[bytes]) -> None:
        folder = self.uploads_dir / file_id
        folder.mkdir(parents=True, exist_ok=True)
        for idx, b in enumerate(pages):
            (folder / f"page_{idx}.jpg").write_bytes(b)

    def test_exact_duplicate_near_duplicate_and_false_positive_handling(self):
        # 1. Original invoice upload
        d1 = register_upload_and_check_duplicates(
            file_id="f_orig0001",
            filename="invoice.jpg",
            raw_bytes=self.inv_bytes,
            page_jpegs=[self.inv_bytes],
            index_path=self.index_path,
        )
        self.assertFalse(d1["is_duplicate_file"])
        self.assertEqual(d1["possible_duplicate_pages"], [])

        # 2. Exact same file re-uploaded -> SHA-256 match
        d2 = register_upload_and_check_duplicates(
            file_id="f_dup00002",
            filename="invoice_copy.jpg",
            raw_bytes=self.inv_bytes,
            page_jpegs=[self.inv_bytes],
            index_path=self.index_path,
        )
        self.assertTrue(d2["is_duplicate_file"])
        self.assertEqual(d2["duplicate_of_file_id"], "f_orig0001")
        self.assertEqual(len(d2["possible_duplicate_pages"]), 1)

        # 3. Near-duplicate page (re-encoded/slightly darkened invoice) -> flagged, never rejected
        reencoded = _make_jpeg_bytes(self.inv_bytes, brightness=0.95)
        d3 = register_upload_and_check_duplicates(
            file_id="f_near0003",
            filename="invoice_rescan.jpg",
            raw_bytes=reencoded,
            page_jpegs=[reencoded],
            index_path=self.index_path,
        )
        self.assertFalse(d3["is_duplicate_file"])
        self.assertEqual(len(d3["possible_duplicate_pages"]), 1)
        self.assertLessEqual(d3["possible_duplicate_pages"][0]["hamming_distance"], 4)

        # 4. Distinct document (inward checklist) -> NO false positive duplicate
        d4 = register_upload_and_check_duplicates(
            file_id="f_chk00004",
            filename="checklist.jpg",
            raw_bytes=self.chk_bytes,
            page_jpegs=[self.chk_bytes],
            index_path=self.index_path,
        )
        self.assertFalse(d4["is_duplicate_file"])
        self.assertEqual(d4["possible_duplicate_pages"], [])

    def test_merge_split_reorder_move_and_audit_integrity(self):
        self._write_upload("f_inv00001", [self.inv_bytes])
        self._write_upload("f_chk00002", [self.chk_bytes])

        g_inv = create_voucher_group(
            label="Invoice 203",
            pages=[{"file_id": "f_inv00001", "page_idx": 0}],
            actor="uploader_1",
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )
        g_chk = create_voucher_group(
            label="Checklist",
            pages=[{"file_id": "f_chk00002", "page_idx": 0}],
            actor="uploader_1",
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )

        # Duplicate ownership prevented
        with self.assertRaises(ValueError):
            create_voucher_group(
                label="Duplicate Owner",
                pages=[{"file_id": "f_inv00001", "page_idx": 0}],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.audit_path,
            )

        # Merge
        merged = merge_vouchers(
            [g_inv["voucher_id"], g_chk["voucher_id"]],
            actor="reviewer_a",
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )
        self.assertEqual(merged["page_count"], 2)
        self.assertEqual(len(list_active_voucher_groups(self.groups_dir)), 1)

        # Reorder [1, 0]
        reordered = reorder_voucher_pages(
            merged["voucher_id"],
            [1, 0],
            actor="reviewer_a",
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )
        self.assertEqual(reordered["pages"][0]["file_id"], "f_chk00002")
        self.assertEqual(reordered["pages"][1]["file_id"], "f_inv00001")

        # Split after index 0
        parts = split_voucher(
            merged["voucher_id"],
            0,
            actor="reviewer_b",
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0]["pages"][0]["file_id"], "f_chk00002")
        self.assertEqual(parts[1]["pages"][0]["file_id"], "f_inv00001")

        # Move page from parts[1] into parts[0] -> parts[1] becomes archived
        moved = move_page(
            source_voucher_id=parts[1]["voucher_id"],
            file_id="f_inv00001",
            page_idx=0,
            target_voucher_id=parts[0]["voucher_id"],
            target_index=0,
            actor="reviewer_c",
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )
        self.assertEqual(moved["source"]["status"], "archived")
        self.assertEqual(moved["target"]["page_count"], 2)
        self.assertEqual(moved["target"]["pages"][0]["file_id"], "f_inv00001")

        # Original uploaded files remain untouched on disk
        self.assertTrue((self.uploads_dir / "f_inv00001" / "page_0.jpg").exists())
        self.assertTrue((self.uploads_dir / "f_chk00002" / "page_0.jpg").exists())

        # Audit log is append-only with actor, timestamp, operation, before_pages, after_pages
        events = get_voucher_audit_events(audit_path=self.audit_path)
        ops = [e["operation"] for e in events]
        self.assertEqual(ops, ["create", "create", "merge", "reorder", "split", "move"])
        for ev in events:
            self.assertTrue(ev["event_id"].startswith("evt_"))
            self.assertTrue(ev["timestamp"])
            self.assertTrue(ev["actor"])
            self.assertIn("before_pages", ev)
            self.assertIn("after_pages", ev)

    def test_atomic_failure_recovery_preserves_original_groups(self):
        self._write_upload("f_a0000001", [self.inv_bytes, self.chk_bytes])
        grp = create_voucher_group(
            label="Two-Page Voucher",
            pages=[
                {"file_id": "f_a0000001", "page_idx": 0},
                {"file_id": "f_a0000001", "page_idx": 1},
            ],
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.audit_path,
        )

        # Invalid reorder fails cleanly without altering group
        with self.assertRaises(ValueError):
            reorder_voucher_pages(
                grp["voucher_id"],
                [0, 0],
                groups_dir=self.groups_dir,
                upload_dir=self.uploads_dir,
                audit_path=self.audit_path,
            )

        # Simulate I/O failure mid-commit during split -> rollback restores original
        with patch("engine.grouper._atomic_write_json", side_effect=[None, OSError("disk full")]):
            with self.assertRaises(OSError):
                split_voucher(
                    grp["voucher_id"],
                    0,
                    groups_dir=self.groups_dir,
                    upload_dir=self.uploads_dir,
                    audit_path=self.audit_path,
                )

        intact = get_voucher_group(grp["voucher_id"], groups_dir=self.groups_dir)
        self.assertEqual(intact["status"], "uploaded")
        self.assertEqual(intact["page_count"], 2)
        self.assertEqual(len(list_active_voucher_groups(self.groups_dir)), 1)


class TestStep3ApiAndBatchIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.index_path = self.root / "upload_index.json"
        self.audit_path = self.root / "grouping_audit.jsonl"
        for d in (self.uploads_dir, self.batches_dir, self.groups_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.inv_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg").read_bytes()
        self.chk_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg").read_bytes()

        self._patches = [
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "UPLOAD_INDEX_FILE", self.index_path),
            patch.object(app_mod, "GROUPING_AUDIT_FILE", self.audit_path),
            patch.object(bq_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(bq_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(bq_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(bq_mod, "GROUPING_AUDIT_FILE", self.audit_path),
        ]
        for p in self._patches:
            p.start()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        self._tmp.cleanup()

    def test_upload_size_limit_and_invalid_ids(self):
        client = TestClient(app_mod.app)

        # Oversized single upload -> HTTP 413
        with patch.object(app_mod, "MAX_UPLOAD_BYTES", 1024):
            resp = client.post(
                "/api/files/upload-batch",
                files=[("files", ("big.jpg", b"x" * 2048, "image/jpeg"))],
                data={"split_pdf": "true"},
            )
            self.assertEqual(resp.status_code, 413)

        # Invalid voucher_ids / path traversal rejected across all Step 3 endpoints
        for bad in ("v_bad.id", "..evil", "bad$id"):
            self.assertEqual(client.get(f"/api/vouchers/{bad}").status_code, 400)
            self.assertEqual(client.get(f"/api/vouchers/{bad}/audit").status_code, 400)
            self.assertEqual(
                client.post(f"/api/vouchers/{bad}/split", json={"split_after_index": 0}).status_code,
                400,
            )
            self.assertEqual(
                client.post(f"/api/vouchers/{bad}/reorder", json={"new_order": [0]}).status_code,
                400,
            )
            self.assertEqual(
                client.post(f"/api/vouchers/{bad}/approve", json={}).status_code,
                400,
            )
        self.assertEqual(
            client.post("/api/vouchers/merge", json={"voucher_ids": ["../a", "v_12345678"]}).status_code,
            400,
        )
        self.assertEqual(
            client.post(
                "/api/vouchers/move-page",
                json={
                    "source_voucher_id": "../a",
                    "file_id": "f_12345678",
                    "page_idx": 0,
                    "target_voucher_id": "v_12345678",
                },
            ).status_code,
            400,
        )

    async def test_api_upload_merge_batch_and_legacy_files_compat(self):
        client = TestClient(app_mod.app)

        # 1. Upload two distinct files
        r1 = client.post(
            "/api/files/upload-batch",
            files=[
                ("files", ("invoice.jpg", self.inv_bytes, "image/jpeg")),
                ("files", ("checklist.jpg", self.chk_bytes, "image/jpeg")),
            ],
            data={"split_pdf": "true"},
        )
        self.assertEqual(r1.status_code, 200)
        up1 = r1.json()["uploaded"]
        self.assertEqual(len(up1), 2)
        v1, v2 = up1[0]["voucher_id"], up1[1]["voucher_id"]

        # 2. Merge them into one multi-page voucher
        rm = client.post("/api/vouchers/merge", json={"voucher_ids": [v1, v2], "actor": "tester"})
        self.assertEqual(rm.status_code, 200)
        merged = rm.json()["voucher"]
        self.assertEqual(merged["page_count"], 2)

        # 3. Run batch on merged voucher in demo mode
        demo_cfg = {
            "provider": "demo",
            "model_id": "demo/mock-v1",
            "ollama_base_url": "http://localhost:11434",
            "api_key": "",
            "custom_base_url": "",
            "batch_concurrency": 1,
        }
        with patch("engine.general_extractor.get_env_model_config", return_value=demo_cfg), patch(
            "engine.batch_queue.get_env_model_config", return_value=demo_cfg
        ):
            batch = bq_mod.start_batch(
                [merged],
                upload_dir=self.uploads_dir,
                groups_dir=self.groups_dir,
                audit_path=self.audit_path,
            )
            await bq_mod._TASKS[batch["batch_id"]]

        res = bq_mod.get_voucher_result(batch["batch_id"], merged["voucher_id"])
        self.assertIsNotNone(res)
        self.assertEqual(res["page_count"], 2)
        self.assertEqual(res["extracted"]["page_count"], 2)
        grp_after = get_voucher_group(merged["voucher_id"], groups_dir=self.groups_dir)
        self.assertIn(grp_after["status"], ("extracted", "review_required"))

        # 4. Approve explicitly
        ra = client.post(f"/api/vouchers/{merged['voucher_id']}/approve", json={"actor": "approver_1"})
        self.assertEqual(ra.status_code, 200)
        self.assertEqual(ra.json()["voucher"]["status"], "approved")

        # 5. Legacy `files` payload compatibility (file_id only, no voucher_id/pages)
        legacy_fid = up1[0]["file_id"]
        with patch("engine.general_extractor.get_env_model_config", return_value=demo_cfg), patch(
            "engine.batch_queue.get_env_model_config", return_value=demo_cfg
        ):
            legacy_batch = bq_mod.start_batch(
                [{"file_id": legacy_fid, "filename": "invoice.jpg", "page_count": 1}],
                upload_dir=self.uploads_dir,
                groups_dir=self.groups_dir,
                audit_path=self.audit_path,
            )
            await bq_mod._TASKS[legacy_batch["batch_id"]]
        legacy_res = bq_mod.get_voucher_result(legacy_batch["batch_id"], legacy_fid)
        self.assertIsNotNone(legacy_res)
        self.assertEqual(legacy_res["page_count"], 1)

    async def test_staged_vs_committed_duplicate_scope_and_clear_staged(self):
        client = TestClient(app_mod.app)

        # 1. Upload two copies in the same staged session -> second copy shows current_upload scope
        r1 = client.post(
            "/api/files/upload-batch",
            files=[
                ("files", ("inv_a.jpg", self.inv_bytes, "image/jpeg")),
                ("files", ("inv_b.jpg", self.inv_bytes, "image/jpeg")),
            ],
            data={"split_pdf": "true"},
        )
        self.assertEqual(r1.status_code, 200)
        up = r1.json()["uploaded"]
        self.assertEqual(up[0]["duplicate_warnings"], [])
        self.assertEqual(up[1]["duplicate_warnings"][0]["duplicate_scope"], "current_upload")

        # 2. Clear staged uploads without running batch -> index cleared -> re-uploading has no false duplicate
        clr = client.post("/api/files/clear-staged", json={"file_ids": [up[0]["file_id"], up[1]["file_id"]]})
        self.assertEqual(clr.status_code, 200)
        self.assertEqual(clr.json()["removed"], 2)

        r2 = client.post(
            "/api/files/upload-batch",
            files=[("files", ("inv_fresh.jpg", self.inv_bytes, "image/jpeg"))],
            data={"split_pdf": "true"},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["uploaded"][0]["duplicate_warnings"], [])

        # 3. Run batch on staged upload -> commits hash; subsequent upload shows previous_batch scope
        demo_cfg = {
            "provider": "demo",
            "model_id": "demo/mock-v1",
            "ollama_base_url": "http://localhost:11434",
            "api_key": "",
            "custom_base_url": "",
            "batch_concurrency": 1,
        }
        with patch("engine.general_extractor.get_env_model_config", return_value=demo_cfg), patch(
            "engine.batch_queue.get_env_model_config", return_value=demo_cfg
        ):
            batch = bq_mod.start_batch(
                [r2.json()["uploaded"][0]],
                upload_dir=self.uploads_dir,
                groups_dir=self.groups_dir,
                audit_path=self.audit_path,
                index_path=self.index_path,
            )
            await bq_mod._TASKS[batch["batch_id"]]

        r3 = client.post(
            "/api/files/upload-batch",
            files=[("files", ("inv_later.jpg", self.inv_bytes, "image/jpeg"))],
            data={"split_pdf": "true"},
        )
        self.assertEqual(r3.status_code, 200)
        w3 = r3.json()["uploaded"][0]["duplicate_warnings"]
        self.assertEqual(w3[0]["duplicate_scope"], "previous_batch")


if __name__ == "__main__":
    unittest.main()
