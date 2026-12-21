from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.accounting import interpret_and_validate_accounting
from engine.batch_queue import _reannotate_extracted_document


def _f(label: str, key: str, raw: str, norm=None, section: str = "Header") -> dict:
    return {
        "section": section,
        "original_label": label,
        "generated_key": key,
        "raw_value": raw,
        "normalized_value": raw if norm is None else norm,
        "mapping_status": "mapped",
        "validation_errors": [],
        "review_required": False,
    }


class TestDuplicateTablesAndVtypePersistence(unittest.TestCase):
    def test_reannotate_is_idempotent_and_excludes_supporting_tables(self):
        raw_doc = {
            "document_id": "doc_1",
            "document_type": "Invoice",
            "primary_role": "PRIMARY_INVOICE",
            "supporting_documents": [{"role": "INWARD_CHECKLIST", "document_type": "Material Inward Check List"}],
            "fields": [
                _f("Invoice No", "invoice_no", "197"),
                _f("Dated", "dated", "20-Aug-2025", "2025-08-20"),
                _f("Total Amount", "total_amount", "2006.00", 2006.0),
            ],
            "tables": [
                {"table_name": "Line Items", "source_page": 1, "headers": None, "rows": [["1", "Item A", "8443", "1", "1200.00", "1200.00"], ["2", "Service Charge", "", "1", "500.00", "500.00"]]},
                {"table_name": "Tax Summary", "source_page": 1, "headers": None, "rows": [["8443", "1,700.00", "9%", "153.00", "9%", "153.00"], ["Total", "1,700.00", "", "153.00", "", "153.00"]]},
            ],
        }
        edited_with_dup_and_supporting = {
            **raw_doc,
            "tables": [
                raw_doc["tables"][0],
                raw_doc["tables"][1],
                dict(raw_doc["tables"][1]),  # same-page duplicate
                {"title": "Checklist Table", "source_page": 2, "source_role": "INWARD_CHECKLIST", "headers": None, "rows": [["8443", "1,700.00", "9%", "153.00", "9%", "153.00"]]},
            ],
        }
        first_save = _reannotate_extracted_document(edited_with_dup_and_supporting, raw_doc)
        second_save = _reannotate_extracted_document(first_save, raw_doc)

        self.assertEqual(len(first_save["tables"]), 2)
        self.assertEqual(len(second_save["tables"]), 2)
        self.assertEqual(first_save["tables"], second_save["tables"])

        acc = interpret_and_validate_accounting(second_save)
        self.assertEqual(acc["subtotal_taxable"], "1700.00")
        self.assertEqual(acc["total_tax"], "306.00")
        self.assertEqual(acc["total_amount"], "2006.00")
        self.assertEqual(acc["validation_errors"], [])

    def test_identical_item_tables_on_separate_pages_are_preserved(self):
        doc = {
            "document_id": "doc_multi_page_items",
            "document_type": "Tax Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "INV-202"),
                _f("Dated", "dated", "2025-09-05"),
                _f("Total Amount", "total_amount", "200.00"),
            ],
            "tables": [
                {"title": "Page 1 Items", "source_page": 1, "headers": ["Description", "Amount"], "rows": [["Service Visit", "100.00"]]},
                {"title": "Page 2 Items", "source_page": 2, "headers": ["Description", "Amount"], "rows": [["Service Visit", "100.00"]]},
            ],
        }
        saved = _reannotate_extracted_document(doc, doc)
        self.assertEqual(len(saved["tables"]), 2)
        acc = interpret_and_validate_accounting(saved)
        self.assertEqual(acc["subtotal_taxable"], "200.00")
        self.assertEqual(acc["reconciliation"]["status"], "matched")

    def test_duplicate_tax_summary_tables_across_pages_not_double_counted(self):
        doc = {
            "document_id": "doc_dup_tax",
            "document_type": "Invoice",
            "fields": [
                _f("Invoice No", "invoice_no", "197"),
                _f("Dated", "dated", "2025-08-20"),
                _f("OUTPUT CGST @ 9%", "output_cgst_9", "153.00"),
                _f("OUTPUT SGST @ 9%", "output_sgst_9", "153.00"),
                _f("Total Amount", "total_amount", "2006.00"),
            ],
            "tables": [
                {"source_page": 1, "headers": None, "rows": [["1", "Refill", "8443", "1", "1200.00", "1200.00"], ["2", "Service Charge", "", "1", "500.00", "500.00"]]},
                {"source_page": 1, "headers": None, "rows": [["8443", "1,700.00", "9%", "153.00", "9%", "153.00"], ["Total", "1,700.00", "", "153.00", "", "153.00"]]},
                {"source_page": 2, "headers": None, "rows": [["8443", "1,700.00", "9%", "153.00", "9%", "153.00"], ["Total", "1,700.00", "", "153.00", "", "153.00"]]},
            ],
        }
        acc = interpret_and_validate_accounting(doc)
        self.assertEqual(acc["subtotal_taxable"], "1700.00")
        self.assertEqual(acc["total_tax"], "306.00")
        self.assertEqual(acc["total_amount"], "2006.00")
        self.assertEqual(acc["reconciliation"]["status"], "matched")

    def test_purchase_voucher_type_override_persists_across_reloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batches_dir = tmp_path / "batches"
            drafts_dir = tmp_path / "accounting_drafts"
            prep_dir = tmp_path / "accounting_prep"
            batch_dir = batches_dir / "b_test"
            res_dir = batch_dir / "results"
            res_dir.mkdir(parents=True, exist_ok=True)
            drafts_dir.mkdir(parents=True, exist_ok=True)
            prep_dir.mkdir(parents=True, exist_ok=True)

            manifest = {
                "batch_id": "b_test",
                "status": "completed",
                "items": [{"file_id": "v_test", "voucher_id": "v_test", "filename": "inv.jpg", "status": "reviewed"}],
            }
            (batch_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            doc_payload = {
                "file_id": "v_test",
                "extracted": {
                    "document_id": "v_test",
                    "document_type": "Invoice",
                    "fields": [
                        _f("Invoice No", "invoice_no", "197"),
                        _f("Dated", "dated", "2025-08-20"),
                        _f("Seller Name", "seller_name", "Supplier X"),
                        _f("OUTPUT CGST @ 9%", "output_cgst_9", "153.00"),
                        _f("OUTPUT SGST @ 9%", "output_sgst_9", "153.00"),
                        _f("Total Amount", "total_amount", "2006.00"),
                    ],
                    "tables": [
                        {"headers": None, "rows": [["1", "Refill", "8443", "1", "1200.00", "1200.00"], ["2", "Service Charge", "", "1", "500.00", "500.00"]]},
                        {"headers": None, "rows": [["8443", "1,700.00", "9%", "153.00", "9%", "153.00"], ["Total", "1,700.00", "", "153.00", "", "153.00"]]},
                    ],
                },
            }
            (res_dir / "v_test.json").write_text(json.dumps(doc_payload), encoding="utf-8")

            with (
                patch.object(bq_mod, "BATCHES_DIR", batches_dir),
                patch.object(app_mod, "ACCOUNTING_DRAFTS_DIR", drafts_dir),
                patch.object(app_mod, "ACCOUNTING_PREP_DIR", prep_dir),
                patch.object(app_mod, "_get_app_settings", return_value={"require_review_before_accounting": False}),
            ):
                bq_mod._BATCHES.clear()
                client = TestClient(app_mod.app)

                # Initial prepare: provisional OCR says Unknown
                r1 = client.post("/api/accounting/prepare", json={"batch_id": "b_test", "file_id": "v_test"})
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.json()["proposed_voucher_type"], "Unknown")

                # User selects Purchase
                r2 = client.post("/api/accounting/prepare", json={
                    "batch_id": "b_test",
                    "file_id": "v_test",
                    "voucher_type_override": "Purchase",
                })
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.json()["proposed_voucher_type"], "Purchase")
                self.assertEqual(r2.json()["saved_overrides"]["voucher_type"], "Purchase")

                # Simulating tab switch or browser reload (voucher_type_override omitted)
                r3 = client.post("/api/accounting/prepare", json={"batch_id": "b_test", "file_id": "v_test"})
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(r3.json()["proposed_voucher_type"], "Purchase")
                self.assertEqual(r3.json()["saved_overrides"]["voucher_type"], "Purchase")
