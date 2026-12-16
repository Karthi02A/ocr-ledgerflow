from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app import app
from engine.batch_queue import validate_safe_id
from engine.extractor import extract_voucher
from engine.general_extractor import (
    file_to_page_jpegs,
    parse_json_output,
    run_env_extraction,
    run_general_extraction,
)
from engine.llm_client import (
    call_gemini_images,
    call_ollama_images,
    call_openai_compat_images,
    clean_api_key,
    generate_vision_completion,
)
from engine.models import list_all_presets
from engine.normalizer import normalize_amount_str, normalize_date_str, normalize_field_value
from engine.schemas import ExtractionRequestConfig


class TestNormalizerAndParsing(unittest.TestCase):
    def test_normalize_date_str(self):
        self.assertEqual(normalize_date_str("22-Aug-2025"), ("2025-08-22", True))
        self.assertEqual(normalize_date_str("10.09.25"), ("2025-09-10", True))
        self.assertEqual(normalize_date_str("10/09/2025"), ("2025-09-10", True))
        self.assertEqual(normalize_date_str(""), (None, False))
        self.assertEqual(normalize_date_str("not-a-date"), (None, False))

    def test_normalize_amount_str(self):
        self.assertEqual(normalize_amount_str("708/-"), (708.0, True))
        self.assertEqual(normalize_amount_str("708."), (708.0, True))
        self.assertEqual(normalize_amount_str("Rs. 1,250.50"), (1250.5, True))
        self.assertEqual(normalize_amount_str("₹600"), (600.0, True))
        self.assertEqual(normalize_amount_str(""), (None, False))
        self.assertEqual(normalize_amount_str("."), (None, False))
        self.assertEqual(normalize_amount_str("abc"), (None, False))

    def test_normalize_field_value_preserves_unparsed_date_with_error(self):
        val, errs = normalize_field_value("Purchase Entry Date", "203 / 10.09.25")
        self.assertEqual(val, "203 / 10.09.25")
        self.assertTrue(len(errs) == 1)

    def test_parse_json_output_handles_fences_and_fallback(self):
        fenced = "```json\n{\"document_type\": \"Invoice\", \"total\": 708}\n```"
        self.assertEqual(parse_json_output(fenced), {"document_type": "Invoice", "total": 708})
        self.assertEqual(parse_json_output("plain text only"), {"raw_text": "plain text only"})

    def test_file_to_page_jpegs_on_sample_image(self):
        sample = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg")
        self.assertTrue(sample.exists())
        pages = file_to_page_jpegs(sample.read_bytes(), sample.name, max_dim=1200)
        self.assertEqual(len(pages), 1)
        self.assertTrue(pages[0].startswith(b"\xff\xd8"))


class TestModelPresetsAndSecurity(unittest.TestCase):
    def test_presets_include_existing_and_new_models(self):
        ids = {p.id for p in list_all_presets()}
        for expected in (
            "demo-mock",
            "openrouter-gemini-25-flash",
            "openrouter-gemini-25-flash-lite",
            "gemini-25-flash-lite",
            "gemini-38-flash",
            "openrouter-gpt-41-mini",
        ):
            self.assertIn(expected, ids)

    def test_validate_safe_id(self):
        self.assertEqual(validate_safe_id("f_1234abcd", "file_id"), "f_1234abcd")
        self.assertEqual(validate_safe_id("b_deadbeef", "batch_id"), "b_deadbeef")
        for bad in ("", "../secret", "a/b", "a\\b", "id with spaces", "f_123.json"):
            with self.assertRaises(ValueError):
                validate_safe_id(bad, "test_id")

    def test_api_rejects_traversal_ids(self):
        client = TestClient(app)
        resp = client.get("/api/env-model")
        self.assertEqual(resp.status_code, 200)

        for bad_id in ("f_bad.id", "bad$id", "..secret"):
            self.assertEqual(client.get(f"/api/files/{bad_id}/page/0").status_code, 400)
            self.assertEqual(client.get(f"/api/batches/{bad_id}").status_code, 400)
            self.assertEqual(client.get(f"/api/batches/{bad_id}/result/f_1234abcd").status_code, 400)
            self.assertEqual(client.get(f"/api/batches/b_1234abcd/result/{bad_id}").status_code, 400)
            self.assertEqual(client.get(f"/api/batches/{bad_id}/download").status_code, 400)
            self.assertEqual(client.get(f"/api/batches/{bad_id}/timing-csv").status_code, 400)

        # URL-encoded slash is normalized/rejected by router (404) or validator (400)
        self.assertIn(client.get("/api/files/..%2Fsecret/page/0").status_code, (400, 404))
        self.assertIn(client.get("/api/batches/..%2Fsecret").status_code, (400, 404))

        self.assertEqual(client.get("/api/files/f_1234abcd/page/-1").status_code, 400)
        self.assertEqual(
            client.post("/api/batches/start", json={"files": [{"file_id": "../evil"}]}).status_code,
            400,
        )
        self.assertEqual(client.get("/api/batches/b_00000000").status_code, 404)
        self.assertEqual(client.get("/api/batches/b_00000000/result/f_1234abcd").status_code, 404)
        self.assertEqual(client.get("/api/batches/b_00000000/download").status_code, 404)
        self.assertEqual(client.get("/api/batches/b_00000000/timing-csv").status_code, 404)


class TestLLMClientAndDemoPipeline(unittest.IsolatedAsyncioTestCase):
    def test_clean_api_key(self):
        self.assertEqual(clean_api_key("  Bearer sk-123  "), "sk-123")
        self.assertEqual(clean_api_key(None), "")

    async def test_missing_api_keys_raise_clear_errors(self):
        with self.assertRaises(ValueError):
            await generate_vision_completion(
                provider="openrouter",
                model_id="google/gemini-2.5-flash-lite",
                page_jpegs=[b"jpg"],
                system_prompt="sys",
                user_prompt="usr",
                api_key="",
            )
        with self.assertRaises(ValueError):
            await generate_vision_completion(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                page_jpegs=[b"jpg"],
                system_prompt="sys",
                user_prompt="usr",
                api_key="",
            )
        with self.assertRaises(ValueError):
            await generate_vision_completion(
                provider="unsupported",
                model_id="x",
                page_jpegs=[b"jpg"],
                system_prompt="sys",
                user_prompt="usr",
            )

    async def test_mocked_provider_clients(self):
        seen_gemini_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "generativelanguage.googleapis.com" in url:
                self.assertEqual(request.headers.get("x-goog-api-key"), "gem-key")
                seen_gemini_payloads.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(
                    200,
                    json={
                        "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
                        "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30},
                    },
                )
            if "/api/chat" in url:
                return httpx.Response(
                    200,
                    json={
                        "message": {"content": '{"ok": "ollama"}'},
                        "prompt_eval_count": 90,
                        "eval_count": 20,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"ok": "openai"}'}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 25},
                },
            )

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def mocked_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        with patch("engine.llm_client.httpx.AsyncClient", side_effect=mocked_client):
            txt, inp, out = await call_openai_compat_images(
                "https://openrouter.ai/api/v1", "or-key", "m1", [b"abc"], "sys", "usr"
            )
            self.assertEqual(json.loads(txt), {"ok": "openai"})
            self.assertEqual((inp, out), (100, 25))

            txt, inp, out = await call_ollama_images(
                "http://localhost:11434", "glm-ocr:latest", [b"abc"], "sys", "usr"
            )
            self.assertEqual(json.loads(txt), {"ok": "ollama"})
            self.assertEqual((inp, out), (90, 20))

            txt, inp, out = await call_gemini_images(
                "gem-key", "gemini-3.8-flash", [b"abc"], "sys", "usr"
            )
            self.assertEqual(json.loads(txt), {"ok": True})
            self.assertEqual((inp, out), (120, 30))
            gen_cfg = seen_gemini_payloads[0]["generationConfig"]
            self.assertEqual(gen_cfg["maxOutputTokens"], 8192)
            self.assertEqual(gen_cfg["thinkingConfig"], {"thinkingLevel": "low"})

    async def test_retry_on_429_recovers_on_subsequent_200(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(
                    429,
                    json={"error": {"code": "1305", "message": "overloaded"}},
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"recovered": true}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def mocked_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        async def _no_sleep(_sec):
            return None

        with patch("engine.llm_client.httpx.AsyncClient", side_effect=mocked_client), patch(
            "engine.llm_client.asyncio.sleep", side_effect=_no_sleep
        ):
            txt, inp, out = await call_openai_compat_images(
                "https://api.z.ai/api/paas/v4", "k", "glm-4.6v-flash", [b"abc"], "sys", "usr"
            )
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(json.loads(txt), {"recovered": True})
        self.assertEqual((inp, out), (10, 5))

    async def test_run_env_extraction_demo_pipeline(self):
        sample = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg")
        pages = file_to_page_jpegs(sample.read_bytes(), sample.name, max_dim=1000)
        with patch(
            "engine.general_extractor.get_env_model_config",
            return_value={
                "provider": "demo",
                "model_id": "demo/mock-v1",
                "ollama_base_url": "http://localhost:11434",
                "api_key": "",
                "custom_base_url": "",
                "batch_concurrency": 1,
            },
        ):
            res = await run_env_extraction(page_jpegs=pages, file_id="f_test0001", keys=[])
        self.assertIsNone(res["error"])
        self.assertEqual(res["provider"], "demo")
        self.assertIn("sections", res["extracted"])
        self.assertGreater(len(res["extracted"]["fields"]), 0)

    async def test_backward_compat_custom_openrouter_and_extractor(self):
        sample = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg")
        pages = file_to_page_jpegs(sample.read_bytes(), sample.name, max_dim=800)

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "generativelanguage.googleapis.com" in url:
                return httpx.Response(
                    200,
                    json={
                        "candidates": [{"content": {"parts": [{"text": '{"voucher_type": "Purchase", "total_amount": 708.0}'}]}}],
                        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 15},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"voucher_type": "Purchase", "total_amount": 708.0}'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 15},
                },
            )

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def mocked_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        with patch("engine.llm_client.httpx.AsyncClient", side_effect=mocked_client):
            # 1. Existing custom model from data/custom_models.json
            if any(p.id == "custom-custom-glm-4-6v-flash" for p in list_all_presets()):
                res_custom = await run_general_extraction(
                    page_jpegs=pages,
                    file_id="f_test0002",
                    keys=["voucher_type", "total_amount"],
                    model_preset_id="custom-custom-glm-4-6v-flash",
                    api_key="test-custom-key",
                )
                self.assertIsNone(res_custom["error"])
                self.assertEqual(res_custom["provider"], "custom")
                self.assertEqual(res_custom["extracted"]["total_amount"], 708.0)

            # 2. Existing OpenRouter two-stage preset
            res_2stage = await run_general_extraction(
                page_jpegs=pages,
                file_id="f_test0003",
                keys=["voucher_type", "total_amount"],
                model_preset_id="openrouter-deepseek-v3-2stage",
                api_key="test-or-key",
            )
            self.assertIsNone(res_2stage["error"])
            self.assertEqual(res_2stage["input_tokens"], 100)

            # 3. Legacy extract_voucher() compatibility with new gemini preset
            res_legacy = await extract_voucher(
                image_bytes=pages[0],
                voucher_id="v_test",
                config=ExtractionRequestConfig(model_preset_id="gemini-25-flash-lite", api_key="test-gem-key"),
            )
            self.assertIsNone(res_legacy.error)
            self.assertEqual(res_legacy.extracted.total_amount, 708.0)


if __name__ == "__main__":
    unittest.main()
