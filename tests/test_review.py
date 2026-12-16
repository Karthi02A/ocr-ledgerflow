from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import app as app_mod
import engine.batch_queue as bq_mod
from engine.general_extractor import run_env_extraction


def _make_png_bytes(color: tuple[int, int, int] = (240, 240, 245)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 420), color=color).save(buf, format="PNG")
    return buf.getvalue()


class TestGenericDocumentExtractionAndReview(unittest.IsolatedAsyncioTestCase):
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

        self.inv_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg").read_bytes()
        self.checklist_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg").read_bytes()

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

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        bq_mod._BATCHES.clear()
        bq_mod._TASKS.clear()
        self._tmp.cleanup()

    def test_unified_routes_and_security(self):
        client = TestClient(app_mod.app)
        p1 = client.get("/")
        self.assertEqual(p1.status_code, 200)
        self.assertIn("Voucher OCR &amp; Tally Import", p1.text)
        self.assertIn("Extraction &amp; Review", p1.text)
        self.assertNotIn("ANNAI", p1.text)

        p2 = client.get("/review")
        self.assertEqual(p2.status_code, 200)
        self.assertIn("AI Document &amp; Voucher OCR", p2.text)
        self.assertIn("Review Extracted Data", p2.text)
        self.assertIn("Export Excel", p2.text)
        self.assertNotIn("Tally", p2.text)

        app_js = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn('placeholder="-"', app_js)
        self.assertIn('<textarea rows="1"', app_js)

        # Invalid batch/file IDs rejected across review and export endpoints
        for bad in ("b_bad.id", "..evil", "bad$id"):
            self.assertEqual(
                client.post(f"/api/batches/{bad}/result/f_12345678/correct", json={"corrected_extracted": {}}).status_code,
                400,
            )
            self.assertEqual(
                client.post(f"/api/batches/{bad}/result/f_12345678/mark-reviewed", json={}).status_code,
                400,
            )
            self.assertEqual(
                client.get(f"/api/batches/{bad}/result/f_12345678/audit").status_code,
                400,
            )
            self.assertEqual(
                client.get(f"/api/batches/{bad}/result/f_12345678/export/xlsx").status_code,
                400,
            )
            self.assertEqual(
                client.get(f"/api/batches/{bad}/export/csv").status_code,
                400,
            )
        self.assertIn(
            client.post("/api/batches/../evil/result/f_12345678/correct", json={"corrected_extracted": {}}).status_code,
            (400, 404),
        )

    async def test_multipage_dynamic_fields_tables_corrections_review_and_exports(self):
        client = TestClient(app_mod.app)

        # Upload two different formats (JPG + PNG) and merge into one 2-page document
        png_bytes = _make_png_bytes((235, 245, 250))
        up = client.post(
            "/api/files/upload-batch",
            files=[
                ("files", ("checklist_p1.jpg", self.checklist_bytes, "image/jpeg")),
                ("files", ("attachment_p2.png", png_bytes, "image/png")),
            ],
            data={"split_pdf": "true"},
        )
        self.assertEqual(up.status_code, 200)
        uploaded = up.json()["uploaded"]
        self.assertEqual(len(uploaded), 2)

        merged_resp = client.post(
            "/api/vouchers/merge",
            json={"voucher_ids": [uploaded[0]["voucher_id"], uploaded[1]["voucher_id"]], "label": "inspection_packet"},
        )
        self.assertEqual(merged_resp.status_code, 200)
        merged_group = merged_resp.json()["voucher"]
        self.assertEqual(merged_group["page_count"], 2)

        # Mock OCR returning completely dynamic non-hardcoded fields per page (printed, handwritten/unclear, blank, repeated, signature, checkbox, table)
        page1_parsed = {
            "document_title": "Gate Entry & Receiving Log",
            "sections": [
                {
                    "section_name": "Inspection Header",
                    "fields": [
                        {"label": "Facility Location", "raw_value": "Plant B", "field_type": "printed", "uncertain": False},
                        {"label": "Material Received & Checked By", "raw_value": "unclear", "field_type": "handwritten", "uncertain": True},
                        {"label": "Original Commercial Invoice Received", "raw_value": "[x] Received", "field_type": "checkbox", "uncertain": False},
                        {"label": "Deviations", "raw_value": "", "field_type": "handwritten", "uncertain": False},
                        {"label": "Date", "raw_value": "22/08/2025", "field_type": "handwritten", "uncertain": False},
                    ],
                },
                {
                    "section_name": "Sign-Off",
                    "fields": [
                        {"label": "Date", "raw_value": "23/08/2025", "field_type": "handwritten", "uncertain": False},
                        {"label": "Supervisor Initials", "raw_value": "RK (signed)", "field_type": "signature", "uncertain": False},
                    ],
                },
            ],
            "tables": [
                {
                    "title": "Inspection Checklist Items",
                    "columns": ["Sl No", "Check Item", "Status", "Remarks"],
                    "rows": [
                        ["1", "Seal intact", "Yes", "OK"],
                        ["2", "Quantity matches slip", "Yes", ""],
                    ],
                }
            ],
            "raw_text": "Gate Entry & Receiving Log Page 1",
        }
        page2_parsed = {
            "document_title": "Gate Entry & Receiving Log (Page 2)",
            "sections": [
                {
                    "section_name": "Custom Dispatch Attributes",
                    "fields": [
                        {"label": "Vehicle Seal Code", "raw_value": "SEAL-7741", "field_type": "handwritten", "uncertain": False},
                        {"label": "Stamp Text", "raw_value": "RECEIVED STORES DEPT", "field_type": "stamp", "uncertain": False},
                    ],
                }
            ],
            "tables": [],
            "raw_text": "Vehicle Seal Code: SEAL-7741",
        }

        call_count = {"n": 0}

        async def fake_ocr(**kwargs):
            call_count["n"] += 1
            parsed = page1_parsed if call_count["n"] == 1 else page2_parsed
            return {
                "provider": "gemini",
                "model_id": "gemini-3.5-flash-lite",
                "has_spatial_boxes": False,
                "blocks": [],
                "ocr_ms": 12.0,
                "input_tokens": 120,
                "output_tokens": 60,
                "from_cache": False,
                "parsed": parsed,
                "raw_response": json.dumps(parsed),
            }

        cfg = {
            "provider": "gemini",
            "model_id": "gemini-3.5-flash-lite",
            "ollama_base_url": "http://localhost:11434",
            "api_key": "k",
            "custom_base_url": "",
            "batch_concurrency": 1,
            "fallback_provider": "",
            "fallback_model_id": "",
            "fallback_api_key": "",
            "fallback_custom_base_url": "",
        }
        with patch("engine.general_extractor.extract_layout_ocr", side_effect=fake_ocr), patch(
            "engine.general_extractor.get_env_model_config", return_value=cfg
        ), patch("engine.batch_queue.get_env_model_config", return_value=cfg):
            batch = bq_mod.start_batch(
                [merged_group],
                upload_dir=self.uploads_dir,
                groups_dir=self.groups_dir,
                audit_path=self.grouping_audit_path,
            )
            await bq_mod._TASKS[batch["batch_id"]]

        bid = batch["batch_id"]
        doc_id = merged_group["voucher_id"]

        # Extraction completion must NOT auto-mark reviewed! Uncertain field -> review_required
        b_state = client.get(f"/api/batches/{bid}").json()
        self.assertEqual(b_state["items"][0]["status"], "review_required")
        self.assertEqual(b_state["items"][0]["page_count"], 2)

        res = client.get(f"/api/batches/{bid}/result/{doc_id}").json()
        self.assertNotIn("proposed_accounting", res)
        raw_snapshot = copy.deepcopy(res["extracted"])

        # Multi-page extraction returns `pages` list with per-page `fields` and `tables`
        self.assertEqual(raw_snapshot["page_count"], 2)
        self.assertEqual(len(raw_snapshot["pages"]), 2)
        all_fields = [f for pg in raw_snapshot["pages"] for f in pg["fields"]]

        date_fields = [f for f in all_fields if f["original_label"] == "Date"]
        self.assertEqual(len(date_fields), 2)
        self.assertEqual(date_fields[0]["normalized_value"], "2025-08-22")
        self.assertEqual(date_fields[1]["normalized_value"], "2025-08-23")

        unclear_f = next(f for f in all_fields if f["original_label"] == "Material Received & Checked By")
        self.assertEqual(unclear_f["mapping_status"], "uncertain")
        self.assertEqual(unclear_f["raw_value"], "unclear")

        blank_f = next(f for f in all_fields if f["original_label"] == "Deviations")
        self.assertEqual(blank_f["mapping_status"], "blank")
        self.assertEqual(blank_f["raw_value"], "")

        page2_f = next(f for f in all_fields if f["original_label"] == "Vehicle Seal Code")
        self.assertEqual(page2_f["source_page"], 2)

        p1_tables = raw_snapshot["pages"][0]["tables"]
        self.assertEqual(len(p1_tables), 1)
        self.assertEqual(p1_tables[0]["source_page"], 1)
        self.assertEqual(p1_tables[0]["columns"], ["Sl No", "Check Item", "Status", "Remarks"])

        # Simulate reviewer editing an unclear value and a table cell WITHOUT marking reviewed yet
        edited = copy.deepcopy(raw_snapshot)
        for f in edited["pages"][0]["fields"]:
            if f["original_label"] == "Material Received & Checked By":
                f["raw_value"] = "S. Nair"
                f["mapping_status"] = "mapped"
                f["uncertain"] = False
        edited["pages"][0]["tables"][0]["rows"][1][3] = "Verified"

        c_resp = client.post(
            f"/api/batches/{bid}/result/{doc_id}/correct",
            json={"corrected_extracted": edited, "actor": "rev_alice", "reason": "Verified handwritten name"},
        )
        self.assertEqual(c_resp.status_code, 200)
        # No unclear fields remain -> status becomes "extracted" (NOT "reviewed"!)
        self.assertEqual(c_resp.json()["status"], "extracted")
        # Raw extracted remains strictly immutable
        self.assertEqual(c_resp.json()["result"]["extracted"], raw_snapshot)
        corr_field = next(
            f for f in c_resp.json()["result"]["corrected_extracted"]["fields"]
            if f["original_label"] == "Material Received & Checked By"
        )
        self.assertEqual(corr_field["raw_value"], "S. Nair")
        self.assertEqual(corr_field["mapping_status"], "mapped")

        # Audit trail captures exact diff
        audit_events = client.get(f"/api/batches/{bid}/result/{doc_id}/audit").json()["events"]
        correct_ev = next(e for e in audit_events if e["action"] == "correct")
        self.assertEqual(correct_ev["actor"], "rev_alice")
        diff_map = {d["field"]: d for d in correct_ev["field_changes"]}
        self.assertEqual(diff_map["p1::Inspection Header::Material Received & Checked By"]["previous_value"], "unclear")
        self.assertEqual(diff_map["p1::Inspection Header::Material Received & Checked By"]["new_value"], "S. Nair")

        # Explicit reviewer action marks document as reviewed
        mr = client.post(
            f"/api/batches/{bid}/result/{doc_id}/mark-reviewed",
            json={"actor": "rev_alice", "reason": "Sign-off complete"},
        )
        self.assertEqual(mr.status_code, 200)
        self.assertEqual(mr.json()["status"], "reviewed")
        self.assertEqual(mr.json()["result"]["extracted"], raw_snapshot)

        # Simulate browser / server memory refresh: clear in-memory cache and re-read from disk
        bq_mod._BATCHES.clear()
        refreshed_batch = client.get(f"/api/batches/{bid}").json()
        self.assertEqual(refreshed_batch["items"][0]["status"], "reviewed")
        review_page = client.get(f"/review?batch_id={bid}&document_id={doc_id}")
        self.assertEqual(review_page.status_code, 200)

        # Verify Excel (.xlsx), CSV (.csv), and JSON (.json) exports reflect corrected values & tables
        xlsx_resp = client.get(f"/api/batches/{bid}/result/{doc_id}/export/xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        self.assertEqual(
            xlsx_resp.headers["content-type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.content), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/worksheets/sheet1.xml", names)
            self.assertIn("xl/worksheets/sheet2.xml", names)
            self.assertIn("xl/worksheets/sheet3.xml", names)
            sheet1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            sheet2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
            ET.fromstring(sheet1_xml)
            ET.fromstring(sheet2_xml)
            self.assertIn("S. Nair", sheet1_xml)
            self.assertIn("SEAL-7741", sheet1_xml)
            self.assertIn("Inspection Checklist Items", sheet2_xml)
            self.assertIn("Verified", sheet2_xml)

        csv_resp = client.get(f"/api/batches/{bid}/export/csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("Material Received & Checked By", csv_resp.text)
        self.assertIn("S. Nair", csv_resp.text)
        self.assertIn("Inspection Checklist Items", csv_resp.text)

        json_resp = client.get(f"/api/batches/{bid}/export/json")
        self.assertEqual(json_resp.status_code, 200)
        jdata = json_resp.json()
        self.assertEqual(jdata["reviewed_count"], 1)
        doc_export = jdata["files"]["inspection_packet"]
        self.assertEqual(doc_export["extracted"], raw_snapshot)
        self.assertIsNotNone(doc_export["corrected_extracted"])

    async def test_all_extracted_fields_without_uncertain_stays_extracted_until_explicit_review(self):
        client = TestClient(app_mod.app)
        up = client.post(
            "/api/files/upload-batch",
            files=[("files", ("clean_doc.jpg", self.inv_bytes, "image/jpeg"))],
            data={"split_pdf": "true"},
        )
        self.assertEqual(up.status_code, 200)
        item = up.json()["uploaded"][0]

        parsed_clean = {
            "document_title": "Delivery Note",
            "sections": [
                {
                    "section_name": "Details",
                    "fields": [
                        {"label": "Delivery No", "raw_value": "DN-99", "uncertain": False},
                        {"label": "Received Date", "raw_value": "2025-09-10", "uncertain": False},
                    ],
                }
            ],
            "tables": [],
            "raw_text": "Delivery No DN-99",
        }

        async def fake_ocr(**kwargs):
            return {
                "provider": "gemini",
                "model_id": "gemini-3.5-flash-lite",
                "has_spatial_boxes": False,
                "blocks": [],
                "ocr_ms": 5.0,
                "input_tokens": 40,
                "output_tokens": 20,
                "from_cache": False,
                "parsed": parsed_clean,
                "raw_response": json.dumps(parsed_clean),
            }

        cfg = {
            "provider": "gemini",
            "model_id": "gemini-3.5-flash-lite",
            "ollama_base_url": "http://localhost:11434",
            "api_key": "k",
            "custom_base_url": "",
            "batch_concurrency": 1,
            "fallback_provider": "",
            "fallback_model_id": "",
            "fallback_api_key": "",
            "fallback_custom_base_url": "",
        }
        with patch("engine.general_extractor.extract_layout_ocr", side_effect=fake_ocr), patch(
            "engine.general_extractor.get_env_model_config", return_value=cfg
        ), patch("engine.batch_queue.get_env_model_config", return_value=cfg):
            batch = bq_mod.start_batch(
                [item],
                upload_dir=self.uploads_dir,
                groups_dir=self.groups_dir,
                audit_path=self.grouping_audit_path,
            )
            await bq_mod._TASKS[batch["batch_id"]]

        b_state = client.get(f"/api/batches/{batch['batch_id']}").json()
        # Clean extraction stops at "extracted", NEVER auto-marked "reviewed"
        self.assertEqual(b_state["items"][0]["status"], "extracted")


if __name__ == "__main__":
    unittest.main()
