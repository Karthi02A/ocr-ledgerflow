from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine.batch_queue as bq_mod
from engine.general_extractor import run_env_extraction


class TestDisableFallbackAndManualRetry(unittest.TestCase):
    def test_env_disable_fallback_blocks_switch_on_primary_error(self):
        called_providers: list[tuple[str, str]] = []

        async def _fake_staged(*, provider: str, model_id: str, **kwargs):
            called_providers.append((provider, model_id))
            return {
                "provider": provider,
                "model_id": model_id,
                "extracted": {"raw_text": ""},
                "raw_response": "",
                "error": "Gemini API error 429: rate limit exceeded",
                "input_tokens": 100,
                "output_tokens": 0,
                "stage_timings_ms": {},
                "from_cache": False,
            }

        cfg = {
            "provider": "gemini",
            "model_id": "gemini-3.5-flash-lite",
            "ollama_base_url": "http://localhost:11434",
            "api_key": "fake-key",
            "custom_base_url": "",
            "batch_concurrency": 1,
            "enable_fallback": False,
            "fallback_provider": "ollama",
            "fallback_model_id": "glm-ocr:latest",
            "fallback_api_key": "",
            "fallback_custom_base_url": "",
        }
        with (
            patch("engine.general_extractor.get_env_model_config", return_value=cfg),
            patch("engine.general_extractor._run_staged_pages", side_effect=_fake_staged),
        ):
            res = asyncio.run(run_env_extraction(page_jpegs=[b"fake"], file_id="f1", keys=[]))

        self.assertEqual(called_providers, [("gemini", "gemini-3.5-flash-lite")])
        self.assertEqual(res["provider"], "gemini")
        self.assertEqual(res["model_id"], "gemini-3.5-flash-lite")
        self.assertIn("429", res["error"])
        self.assertFalse(res["escalation_info"]["triggered"])

    def test_fallback_still_works_when_enabled(self):
        called_providers: list[tuple[str, str]] = []

        async def _fake_staged(*, provider: str, model_id: str, **kwargs):
            called_providers.append((provider, model_id))
            if provider == "gemini":
                return {
                    "provider": provider,
                    "model_id": model_id,
                    "extracted": {"raw_text": ""},
                    "raw_response": "",
                    "error": "Gemini API error 429",
                    "input_tokens": 10,
                    "output_tokens": 0,
                    "stage_timings_ms": {},
                    "from_cache": False,
                }
            return {
                "provider": provider,
                "model_id": model_id,
                "extracted": {"fields": [{"original_label": "Total", "raw_value": "100"}], "tables": []},
                "raw_response": "{}",
                "error": None,
                "input_tokens": 20,
                "output_tokens": 15,
                "stage_timings_ms": {},
                "from_cache": False,
            }

        cfg = {
            "provider": "gemini",
            "model_id": "gemini-3.5-flash-lite",
            "ollama_base_url": "http://localhost:11434",
            "api_key": "fake-key",
            "custom_base_url": "",
            "batch_concurrency": 1,
            "enable_fallback": True,
            "fallback_provider": "ollama",
            "fallback_model_id": "glm-ocr:latest",
            "fallback_api_key": "",
            "fallback_custom_base_url": "",
        }
        with (
            patch("engine.general_extractor.get_env_model_config", return_value=cfg),
            patch("engine.general_extractor._run_staged_pages", side_effect=_fake_staged),
        ):
            res = asyncio.run(run_env_extraction(page_jpegs=[b"fake"], file_id="f1", keys=[]))

        self.assertEqual(called_providers, [("gemini", "gemini-3.5-flash-lite"), ("ollama", "glm-ocr:latest")])
        self.assertEqual(res["provider"], "ollama")
        self.assertTrue(res["escalation_info"]["triggered"])

    def test_batch_records_failed_metadata_and_manual_retry_preserves_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batches_dir = tmp_path / "batches"
            upload_dir = tmp_path / "uploads"
            groups_dir = tmp_path / "groups"
            audit_path = tmp_path / "audit.jsonl"
            batches_dir.mkdir()
            upload_dir.mkdir()
            groups_dir.mkdir()

            batch_id = "b_retry_test"
            bdir = batches_dir / batch_id
            rdir = bdir / "results"
            rdir.mkdir(parents=True)

            # One completed item, one failed item
            (rdir / "v_ok.json").write_text(json.dumps({
                "file_id": "v_ok",
                "provider": "gemini",
                "model_id": "gemini-3.5-flash-lite",
                "extracted": {"fields": [{"original_label": "Total", "raw_value": "500"}], "tables": []},
                "error": None,
            }), encoding="utf-8")
            (rdir / "v_fail.json").write_text(json.dumps({
                "file_id": "v_fail",
                "provider": "gemini",
                "model_id": "gemini-3.5-flash-lite",
                "extracted": {},
                "error": "Gemini API error 429: quota exceeded",
            }), encoding="utf-8")

            manifest = {
                "batch_id": batch_id,
                "provider": "gemini",
                "model_id": "gemini-3.5-flash-lite",
                "concurrency": 1,
                "status": "completed",
                "total_files": 2,
                "total_images": 2,
                "completed_count": 2,
                "error_count": 1,
                "items": [
                    {
                        "index": 0,
                        "file_id": "v_ok",
                        "voucher_id": "v_ok",
                        "filename": "ok.jpg",
                        "relative_path": "ok.jpg",
                        "page_count": 1,
                        "status": "extracted",
                        "provider": "gemini",
                        "model_id": "gemini-3.5-flash-lite",
                        "retry_status": "completed",
                        "error": None,
                    },
                    {
                        "index": 1,
                        "file_id": "v_fail",
                        "voucher_id": "v_fail",
                        "filename": "fail.jpg",
                        "relative_path": "fail.jpg",
                        "page_count": 1,
                        "status": "failed",
                        "provider": "gemini",
                        "model_id": "gemini-3.5-flash-lite",
                        "retry_status": "retry_available",
                        "error": "Gemini API error 429: quota exceeded",
                    },
                ],
            }
            (bdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            with (
                patch.object(bq_mod, "BATCHES_DIR", batches_dir),
                patch.object(bq_mod, "UPLOAD_DIR", upload_dir),
                patch.object(bq_mod, "VOUCHER_GROUPS_DIR", groups_dir),
                patch.object(bq_mod, "GROUPING_AUDIT_FILE", audit_path),
                patch("engine.batch_queue.asyncio.create_task") as mock_task,
            ):
                bq_mod._BATCHES.clear()
                bq_mod._TASKS.clear()
                view = bq_mod.retry_interrupted_batch(
                    batch_id,
                    include_failed=True,
                    upload_dir=upload_dir,
                    groups_dir=groups_dir,
                    audit_path=audit_path,
                )
                mock_task.assert_called_once()
                items_by_id = {it["file_id"]: it for it in view["items"]}
                # Completed item must NOT be re-queued
                self.assertEqual(items_by_id["v_ok"]["status"], "extracted")
                # Failed item is queued for retry with same model and incremented retry_count
                self.assertEqual(items_by_id["v_fail"]["status"], "queued")
                self.assertEqual(items_by_id["v_fail"]["retry_status"], "retried")
                self.assertEqual(items_by_id["v_fail"]["retry_count"], 1)
                self.assertEqual(items_by_id["v_fail"]["provider"], "gemini")
                self.assertEqual(items_by_id["v_fail"]["model_id"], "gemini-3.5-flash-lite")
