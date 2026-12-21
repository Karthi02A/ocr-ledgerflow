import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq
import engine.grouper as grp_mod


class TestBatchErrorRecoveryAndGrouping(unittest.IsolatedAsyncioTestCase):
    async def test_mid_batch_failure_retry_and_automatic_regrouping_on_vouchers_11_20(self):
        ref_dir = Path("data/reference_datasets/vouchers_11_20")
        if not (ref_dir / "manifest.json").exists():
            self.skipTest("vouchers_11_20 reference dataset not present")

        expected = json.loads((ref_dir / "expected_transactions.json").read_text(encoding="utf-8"))
        exp_sets = {tuple(tx["pages"]) for tx in expected}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            batches_dir = tmp_path / "batches"
            groups_dir = tmp_path / "voucher_groups"
            idx_path = tmp_path / "upload_index.json"
            audit_path = tmp_path / "grouping_audit.jsonl"
            for d in (uploads_dir, batches_dir, groups_dir):
                d.mkdir(parents=True, exist_ok=True)

            bq._BATCHES.clear()
            bq._TASKS.clear()

            saved_by_fid: dict[str, dict] = {}
            pno_by_vid: dict[str, int] = {}
            voucher_groups = []
            for pjson in sorted((ref_dir / "pages").glob("page_*.json")):
                pdata = json.loads(pjson.read_text(encoding="utf-8"))
                pno = int(pdata["page_number"])
                fid = f"f_ref{pno:02d}"
                saved_by_fid[fid] = copy.deepcopy(pdata["extracted"])

                up = uploads_dir / fid
                up.mkdir(parents=True, exist_ok=True)
                (up / "page_0.jpg").write_bytes(b"\xff\xd8\xff\xe0dummy-jpg")

                vg = grp_mod.create_voucher_group(
                    label=f"vouchers_11_20_p{pno:02d}.jpg",
                    pages=[{"file_id": fid, "page_idx": 0, "page_url": f"/api/files/{fid}/page/0"}],
                    groups_dir=groups_dir,
                    upload_dir=uploads_dir,
                    audit_path=audit_path,
                )
                vid = vg["voucher_id"]
                pno_by_vid[vid] = pno
                pno_by_vid[fid] = pno
                voucher_groups.append({
                    "file_id": vid,
                    "voucher_id": vid,
                    "filename": vg["label"],
                    "relative_path": vg["label"],
                    "pages": vg["pages"],
                    "page_count": 1,
                })

            fid_by_vid = {vg["voucher_id"]: vg["pages"][0]["file_id"] for vg in voucher_groups}
            fail_on_first_pass = {"f_ref02", "f_ref11"}
            ocr_calls: list[str] = []

            async def _mock_run_env_extraction(*, page_jpegs, file_id, **_kw):
                real_fid = fid_by_vid.get(file_id, file_id)
                ocr_calls.append(real_fid)
                if real_fid in fail_on_first_pass:
                    fail_on_first_pass.remove(real_fid)
                    return {
                        "file_id": file_id,
                        "provider": "gemini",
                        "model_id": "gemini-3.5-flash-lite",
                        "error": "API error 429: Rate limit exceeded",
                        "extracted": None,
                    }
                return {
                    "file_id": file_id,
                    "provider": "gemini",
                    "model_id": "gemini-3.5-flash-lite",
                    "error": None,
                    "extracted": copy.deepcopy(saved_by_fid[real_fid]),
                    "input_tokens": 100,
                    "output_tokens": 100,
                    "latency_ms": 5.0,
                }

            with (
                patch.object(bq, "UPLOAD_DIR", uploads_dir),
                patch.object(bq, "BATCHES_DIR", batches_dir),
                patch.object(bq, "VOUCHER_GROUPS_DIR", groups_dir),
                patch.object(bq, "UPLOAD_INDEX_FILE", idx_path),
                patch.object(bq, "GROUPING_AUDIT_FILE", audit_path),
                patch.object(app_mod, "UPLOAD_DIR", uploads_dir),
                patch.object(app_mod, "BATCHES_DIR", batches_dir),
                patch.object(app_mod, "VOUCHER_GROUPS_DIR", groups_dir),
                patch.object(app_mod, "UPLOAD_INDEX_FILE", idx_path),
                patch.object(app_mod, "GROUPING_AUDIT_FILE", audit_path),
                patch.object(bq, "run_env_extraction", side_effect=_mock_run_env_extraction),
                patch.object(bq, "_TRANSIENT_OCR_MARKERS", ()),
            ):
                # 1. Start batch -> wait for worker to finish
                batch = bq.start_batch(
                    files=voucher_groups,
                    upload_dir=uploads_dir,
                    groups_dir=groups_dir,
                    audit_path=audit_path,
                )
                bid = batch["batch_id"]
                task = bq._TASKS.get(bid)
                if task:
                    await task

                b_after_pass1 = bq.get_batch(bid)
                self.assertEqual(b_after_pass1["status"], "completed")
                self.assertEqual(b_after_pass1["error_count"], 2)
                self.assertGreater(b_after_pass1["completed_count"], 0)
                self.assertEqual(len(ocr_calls), 21)

                # 2. Retry ONLY failed items -> wait for worker -> must NOT rerun the 19 completed items
                ocr_calls.clear()
                bq.retry_interrupted_batch(
                    bid,
                    include_failed=True,
                    upload_dir=uploads_dir,
                    groups_dir=groups_dir,
                    audit_path=audit_path,
                )
                task2 = bq._TASKS.get(bid)
                if task2:
                    await task2

                self.assertEqual(set(ocr_calls), {"f_ref02", "f_ref11"})
                b_after_retry = bq.get_batch(bid)
                self.assertEqual(b_after_retry["status"], "completed")
                self.assertEqual(b_after_retry["error_count"], 0)
                self.assertEqual(b_after_retry["completed_count"], len(b_after_retry["review_items"]))
                self.assertTrue(b_after_retry["auto_grouped_on_complete"])

                # 3. Verify all 10/10 expected transactions recovered via Dashboard grouping endpoint
                client = TestClient(app_mod.app)
                dash = client.get(f"/api/dashboard?batch_id={bid}").json()
                gr = dash["grouping_report"]

                def _to_pno(vid_str: str) -> int:
                    return pno_by_vid[vid_str]

                persisted_sets = {
                    tuple(sorted(_to_pno(sv) for sv in g["source_voucher_ids"]))
                    for g in gr.get("persisted_groups", [])
                }
                sug_sets = {
                    tuple(sorted(_to_pno(sv) for sv in s["voucher_ids"]))
                    for s in gr.get("suggested_groups", [])
                }
                self.assertEqual(len(persisted_sets), 8)
                self.assertEqual(len(sug_sets), 2)
                self.assertEqual(persisted_sets | sug_sets, exp_sets)
