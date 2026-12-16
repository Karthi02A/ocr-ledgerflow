from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine.benchmark import run_benchmark, score_structured_extraction
from engine.models import list_all_presets


class TestBenchmarkScoring(unittest.TestCase):
    def test_gemini_35_flash_lite_preset_registered(self):
        ids = {p.id for p in list_all_presets()}
        self.assertIn("gemini-35-flash-lite", ids)
        self.assertIn("gemini-38-flash", ids)

    def test_sample_manifest_is_valid_and_files_exist(self):
        manifest_path = Path("sample_vouchers/benchmark_manifest.example.json")
        self.assertTrue(manifest_path.exists())
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["models"]), 3)
        self.assertGreaterEqual(len(data["vouchers"]), 2)
        for v in data["vouchers"]:
            self.assertTrue(Path(v["path"]).exists(), f"Missing manifest voucher: {v['path']}")

    def test_score_structured_extraction_perfect_and_anti_bleed(self):
        extracted = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "203", "normalized_value": "203"},
                {"original_label": "Dated", "generated_key": "dated", "raw_value": "22-Aug-2025", "normalized_value": "2025-08-22"},
                {"original_label": "Delivery Note", "generated_key": "delivery_note", "raw_value": "", "normalized_value": ""},
                {"original_label": "Amount", "generated_key": "amount", "raw_value": "600", "normalized_value": 600.0},
                {"original_label": "Amount", "generated_key": "amount", "raw_value": "708/-", "normalized_value": 708.0},
            ],
            "key_value_summary": {
                "invoice_no": "203",
                "dated": "2025-08-22",
                "delivery_note": "",
                "amount": 600.0,
                "amount_2": 708.0,
                "total_amount": 708.0,
            },
            "tables": [
                {
                    "table_name": "Line Items",
                    "headers": ["Description", "HSN", "Amount"],
                    "rows": [["HP 88A Toner Refilling", "8443", "600.00"], ["TOTAL", "", "708.00"]],
                }
            ],
        }
        expected = {
            "critical_fields": {
                "invoice_no|invoice_number": "203",
                "dated|date": "2025-08-22",
                "total_amount": 708.0,
                "amount_2": 708.0,
            },
            "must_be_blank": ["delivery_note"],
            "expected_tables": [{"min_rows": 2, "expected_cells": ["8443", "600.00", "708.00"]}],
        }
        res = score_structured_extraction(extracted, expected)
        self.assertEqual(res["critical_financial_accuracy_pct"], 100.0)
        self.assertEqual(res["blank_preservation_pct"], 100.0)
        self.assertEqual(res["table_accuracy_pct"], 100.0)
        self.assertEqual(res["overall_accuracy_pct"], 100.0)

    def test_score_flags_neighbour_bleed_into_blank_field(self):
        extracted = {
            "fields": [
                {"original_label": "Order No. & Date", "generated_key": "order_no_and_date", "raw_value": "600", "normalized_value": 600.0},
            ],
            "key_value_summary": {"order_no_and_date": 600.0},
            "tables": [],
        }
        res = score_structured_extraction(extracted, {"must_be_blank": ["order_no_and_date"]})
        self.assertEqual(res["blank_preservation_pct"], 0.0)
        self.assertFalse(res["blank_checks"][0]["passed"])

    def test_score_handles_multipage_document(self):
        extracted = {
            "page_count": 2,
            "pages": [
                {
                    "fields": [{"generated_key": "invoice_no", "raw_value": "203", "normalized_value": "203"}],
                    "key_value_summary": {"invoice_no": "203"},
                    "tables": [],
                },
                {
                    "fields": [{"generated_key": "total_amount", "raw_value": "708/-", "normalized_value": 708.0}],
                    "key_value_summary": {"total_amount": 708.0},
                    "tables": [{"headers": ["Total"], "rows": [["708.00"]]}],
                },
            ],
        }
        res = score_structured_extraction(
            extracted,
            {
                "critical_fields": {"invoice_no": "203", "total_amount": 708.0},
                "expected_tables": [{"min_rows": 1, "expected_cells": ["708.00"]}],
            },
        )
        self.assertEqual(res["critical_financial_accuracy_pct"], 100.0)
        self.assertEqual(res["table_accuracy_pct"], 100.0)

    def test_score_resolves_fields_from_table_columns(self):
        extracted = {
            "fields": [],
            "key_value_summary": {},
            "tables": [
                {
                    "table_name": "Tax Summary",
                    "headers": ["HSN / SAC", "Taxable Value", "Total"],
                    "rows": [["8443", "600.00", "708."]],
                }
            ],
        }
        res = score_structured_extraction(
            extracted,
            {"critical_fields": {"taxable_value": 600.0, "total": 708.0}},
        )
        self.assertEqual(res["critical_financial_accuracy_pct"], 100.0)


class TestBenchmarkRunnerOffline(unittest.IsolatedAsyncioTestCase):
    async def test_run_benchmark_offline_generates_json_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest_path = tmp_path / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "name": "Mock Gemini 3.8",
                                "provider": "demo",
                                "model_id": "demo/mock-v1",
                                "input_cost_per_1m": 0.75,
                                "output_cost_per_1m": 3.75,
                            }
                        ],
                        "vouchers": [
                            {
                                "id": "inv_1",
                                "path": str(Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg").resolve()),
                                "critical_fields": {"amount": 600.0, "purchase_entry_date": "2025-09-10"},
                                "must_be_blank": ["order_no_and_date"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            out_dir = tmp_path / "out"
            fake_extract = {
                "error": None,
                "latency_ms": 250.0,
                "input_tokens": 1500,
                "output_tokens": 600,
                "extracted": {
                    "fields": [
                        {"generated_key": "amount", "raw_value": "600", "normalized_value": 600.0},
                        {"generated_key": "purchase_entry_date", "raw_value": "10.09.25", "normalized_value": "2025-09-10"},
                        {"generated_key": "order_no_and_date", "raw_value": "", "normalized_value": ""},
                    ],
                    "key_value_summary": {
                        "amount": 600.0,
                        "purchase_entry_date": "2025-09-10",
                        "order_no_and_date": "",
                    },
                    "tables": [],
                },
            }

            with patch("engine.benchmark.run_env_extraction", return_value=fake_extract):
                report = await run_benchmark(manifest_path, use_cache=False, output_dir=out_dir)

            self.assertTrue((out_dir / "report.json").exists())
            self.assertTrue((out_dir / "report.csv").exists())
            summary = report["summary"][0]
            self.assertEqual(summary["avg_critical_financial_pct"], 100.0)
            self.assertEqual(summary["avg_blank_preservation_pct"], 100.0)
            # 1500 * 0.75/1M + 600 * 3.75/1M = 0.001125 + 0.00225 = 0.003375
            self.assertAlmostEqual(summary["avg_cost_per_voucher_usd"], 0.003375, places=6)
            self.assertEqual(summary["projected_monthly_usd_400"], round(0.003375 * 400, 2))


if __name__ == "__main__":
    unittest.main()
