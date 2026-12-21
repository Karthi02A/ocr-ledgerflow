from __future__ import annotations

import copy
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import engine.batch_queue as bq_mod
from engine.accounting import (
    check_accounting_duplicate,
    interpret_and_validate_accounting,
    parse_indian_amount_in_words,
    to_decimal,
    validate_gstin_structure,
)
from engine.general_extractor import file_to_page_jpegs, run_env_extraction


def _field(label: str, key: str, raw: str, norm=None, section: str = "Header") -> dict:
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


class TestAccountingPrimitives(unittest.TestCase):
    def test_decimal_parsing_no_float_drift(self):
        self.assertEqual(to_decimal("Rs. 1,25,000.50/-"), Decimal("125000.50"))
        self.assertEqual(to_decimal("708."), Decimal("708."))
        self.assertEqual(to_decimal("(12.35)"), Decimal("-12.35"))
        self.assertIsNone(to_decimal("not-a-number"))

    def test_indian_amount_in_words_lakhs_crores_and_paise(self):
        self.assertEqual(parse_indian_amount_in_words("Seven Hundred and Eight Only"), Decimal("708.00"))
        self.assertEqual(
            parse_indian_amount_in_words("Rupees Twelve Lakh Thirty Four Thousand Five Hundred Sixty Seven and Fifty Paise Only"),
            Decimal("1234567.50"),
        )
        self.assertEqual(
            parse_indian_amount_in_words("INR Two Crore Five Lakh Three Hundred and Twenty Five Paise Only"),
            Decimal("20500300.25"),
        )
        self.assertIsNone(parse_indian_amount_in_words("invalid words"))

    def test_gstin_structural_validation_and_separate_eligibility(self):
        # Compute valid checksum dynamically via known GSTIN prefix: 33CVQPS5316G2Z + check
        valid = validate_gstin_structure("33CVQPS5316G2Z9")
        # Regardless of whether '9' matches mod36, verify eligibility_status stays separate & unconfirmed
        self.assertEqual(valid.eligibility_status, "unconfirmed_pending_client_rules")
        self.assertEqual(valid.state_code, "33")

        # Synthesize guaranteed-valid checksum for 29ABCDE1234F1Z?
        chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        prefix = "29ABCDE1234F1Z"
        total = 0
        for idx, ch in enumerate(prefix):
            val = chars.index(ch)
            prod = val * (1 if idx % 2 == 0 else 2)
            total += (prod // 36) + (prod % 36)
        chk = chars[(36 - (total % 36)) % 36]
        ok = validate_gstin_structure(prefix + chk)
        self.assertTrue(ok.is_structurally_valid)
        self.assertTrue(ok.checksum_valid)
        self.assertEqual(ok.eligibility_status, "unconfirmed_pending_client_rules")

        bad_state = validate_gstin_structure("99ABCDE1234F1Z5")
        self.assertFalse(bad_state.is_structurally_valid)
        bad_len = validate_gstin_structure("33ABC")
        self.assertFalse(bad_len.is_structurally_valid)


class TestAccountingInterpretationAndValidation(unittest.TestCase):
    def test_multi_rate_gst_cess_charges_discounts_and_positive_round_off(self):
        raw_doc = {
            "document_id": "doc_multi",
            "document_type": "Tax Invoice",
            "fields": [
                _field("Invoice No", "invoice_no", "INV-101"),
                _field("Dated", "dated", "22-Aug-2025", "2025-08-22"),
                _field("Seller Name", "seller_name", "Alpha Supplies", section="Seller"),
                _field("Buyer Name", "buyer_name", "Beta Mfg Pvt Ltd", section="Buyer"),
                _field("Freight Charges", "freight_charges", "150.00"),
                _field("Cash Discount", "cash_discount", "50.00"),
                _field("Round Off", "round_off", "0.40"),
                _field("Total Amount", "total_amount", "1475.40", "1475.40"),
                _field("Amount in Words", "amount_in_words", "Rupees One Thousand Four Hundred Seventy Five and Forty Paise Only"),
            ],
            "tables": [
                {
                    "table_name": "Line Items",
                    "headers": ["Description", "HSN", "Qty", "Rate", "Discount", "Amount"],
                    "rows": [
                        ["Item A (5%)", "1001", "2", "200.00", "20.00", "380.00"],
                        ["Item B (18% + Cess)", "2202", "1", "620.00", "0.00", "620.00"],
                    ],
                },
                {
                    "table_name": "Tax Summary",
                    "headers": ["HSN", "Taxable Value", "CGST Amount", "SGST Amount", "Cess Amount"],
                    "rows": [
                        ["1001", "380.00", "9.50", "9.50", "0.00"],
                        ["2202", "620.00", "55.80", "55.80", "244.40"],
                    ],
                },
            ],
            "raw_ocr": {"raw_text": "Tax Invoice INV-101"},
        }
        snapshot_before = copy.deepcopy(raw_doc)

        proposed = interpret_and_validate_accounting(
            raw_doc,
            client_company_name="Beta Mfg Pvt Ltd",
            tolerance=Decimal("0.50"),
        )

        # Raw extraction immutability
        self.assertEqual(raw_doc, snapshot_before)

        # Never generates unconfirmed final Dr/Cr ledger entries
        self.assertEqual(proposed["dr_cr_status"], "unconfirmed_pending_client_rules")
        self.assertEqual(proposed["ledger_entries"], [])

        # Client matches buyer -> Purchase candidate
        self.assertEqual(proposed["voucher_type_candidate"], "Purchase")
        self.assertEqual(proposed["party_role_provisional"], "client_is_buyer")

        # Multiple GST rates + Cess + Freight + Discount + Round-off
        # 1000.00 + (9.50+9.50+55.80+55.80+244.40=375.00) + 150.00 - 50.00 + 0.40 = 1475.40
        self.assertEqual(len(proposed["line_items"]), 2)
        self.assertEqual(len(proposed["tax_lines"]), 5)
        self.assertTrue(any(t["tax_type"] == "CESS" and t["amount"] == "244.40" for t in proposed["tax_lines"]))
        self.assertEqual(proposed["subtotal_taxable"], "1000.00")
        self.assertEqual(proposed["total_tax"], "375.00")
        self.assertEqual(proposed["total_charges"], "150.00")
        self.assertEqual(proposed["total_discount"], "50.00")
        self.assertEqual(proposed["round_off"], "0.40")
        self.assertEqual(proposed["total_amount"], "1475.40")
        self.assertEqual(proposed["amount_in_words_parsed"], "1475.40")
        self.assertEqual(proposed["reconciliation"]["status"], "matched")
        self.assertEqual(proposed["validation_errors"], [])

    def test_negative_round_off_and_amount_words_mismatch_and_ambiguous_role(self):
        raw_doc = {
            "document_type": "Tax Invoice",
            "fields": [
                _field("Invoice No", "invoice_no", "55"),
                _field("Dated", "dated", "01-09-2025", "2025-09-01"),
                _field("Taxable Value", "taxable_value", "500.00"),
                _field("IGST @ 18%", "igst_18", "90.00"),
                _field("Round Off", "round_off", "-0.45"),
                _field("Total", "total", "589.55"),
                _field("Amount in Words", "amount_in_words", "Rupees Six Hundred Only"),
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Tax Invoice 55"},
        }
        proposed = interpret_and_validate_accounting(raw_doc, client_company_name="", client_company_gstin="")
        self.assertEqual(proposed["round_off"], "-0.45")
        self.assertEqual(proposed["reconciliation"]["status"], "matched")
        # Ambiguous buyer/seller when client profile is absent
        self.assertEqual(proposed["voucher_type_candidate"], "Unknown")
        self.assertEqual(proposed["party_role_provisional"], "unconfirmed_without_client_profile")
        # Amount in words mismatch detected & triggers escalation + review
        self.assertTrue(proposed["needs_escalation"])
        self.assertIn("amount_in_words_mismatch", proposed["escalation_reasons"])
        self.assertTrue(proposed["review_required"])

    def test_configurable_tolerance_flags_arithmetic_mismatch(self):
        raw_doc = {
            "document_type": "Tax Invoice",
            "fields": [
                _field("Dated", "dated", "2025-09-01"),
                _field("Taxable Value", "taxable_value", "100.00"),
                _field("CGST", "cgst", "9.00"),
                _field("SGST", "sgst", "9.00"),
                _field("Total", "total", "120.00"),
            ],
            "tables": [],
            "raw_ocr": {"raw_text": ""},
        }
        strict = interpret_and_validate_accounting(raw_doc, tolerance=Decimal("0.10"))
        self.assertEqual(strict["reconciliation"]["status"], "mismatch")
        self.assertIn("arithmetic_reconciliation_mismatch", strict["escalation_reasons"])

        loose = interpret_and_validate_accounting(raw_doc, tolerance=Decimal("2.50"))
        self.assertEqual(loose["reconciliation"]["status"], "matched")

    def test_accounting_duplicate_detection_is_warning_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            idx_path = Path(tmp) / "accounting_index.json"
            proposed = {
                "voucher_date": "2025-08-22",
                "voucher_number": "203",
                "total_amount": "708.00",
                "counterparty_name": "Unique Copiers",
                "counterparty_gstin": "33CVQPS5316G2Z9",
            }
            first = check_accounting_duplicate(proposed, voucher_id="v_1", file_id="f_1", index_path=idx_path)
            self.assertFalse(first["is_duplicate_accounting"])

            second = check_accounting_duplicate(proposed, voucher_id="v_2", file_id="f_2", index_path=idx_path)
            self.assertTrue(second["is_duplicate_accounting"])
            self.assertEqual(second["warnings"][0]["matched_voucher_id"], "v_1")
            # Both records remain in index (warning only, never deleted/rejected)
            saved = json.loads(idx_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 2)


class TestFallbackEscalationAndBatchCompatibility(unittest.IsolatedAsyncioTestCase):
    async def test_primary_to_fallback_escalation_on_empty_extraction_preserves_both(self):
        sample = Path("tests/fixtures/synthetic_invoice.jpg")
        pages = file_to_page_jpegs(sample.read_bytes(), sample.name, max_dim=800)

        primary_empty_parsed = {
            "document_title": "",
            "sections": [],
            "tables": [],
            "raw_text": "",
        }
        fallback_good_parsed = {
            "document_title": "Checklist Form",
            "sections": [
                {
                    "section_name": "Verification",
                    "fields": [
                        {"label": "Material Received & Checked By", "raw_value": "R. Kumar", "uncertain": False},
                        {"label": "Approved By", "raw_value": "unclear", "uncertain": True},
                    ],
                }
            ],
            "tables": [],
            "raw_text": "Material Received & Checked By: R. Kumar",
        }

        async def fake_ocr(*, model_id: str, **kwargs):
            parsed = primary_empty_parsed if model_id == "gemini-3.5-flash-lite" else fallback_good_parsed
            return {
                "provider": "gemini",
                "model_id": model_id,
                "has_spatial_boxes": False,
                "blocks": [],
                "ocr_ms": 10.0,
                "input_tokens": 100,
                "output_tokens": 50,
                "from_cache": False,
                "parsed": parsed,
                "raw_response": json.dumps(parsed),
            }

        with patch("engine.general_extractor.extract_layout_ocr", side_effect=fake_ocr):
            res = await run_env_extraction(
                page_jpegs=pages,
                file_id="f_esc001",
                keys=[],
                use_cache=False,
                model_override={"provider": "gemini", "model_id": "gemini-3.5-flash-lite", "api_key": "k"},
                fallback_override={"provider": "gemini", "model_id": "gemini-3.8-flash", "api_key": "k"},
            )

        self.assertNotIn("proposed_accounting", res)
        esc = res["escalation_info"]
        self.assertTrue(esc["triggered"])
        self.assertEqual(esc["selected_source"], "fallback")
        self.assertIn("empty_extraction", esc["reasons"])
        self.assertEqual(esc["primary_attempt"]["model_id"], "gemini-3.5-flash-lite")
        self.assertEqual(esc["fallback_attempt"]["model_id"], "gemini-3.8-flash")
        self.assertTrue(res["extracted"]["review_required"])
        self.assertGreaterEqual(len(res["extracted"]["fields"]), 2)

    async def test_demo_pipeline_and_batch_integration_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uploads_dir = root / "uploads"
            batches_dir = root / "batches"
            groups_dir = root / "voucher_groups"
            audit_path = root / "grouping_audit.jsonl"
            for d in (uploads_dir / "f_demo0001", batches_dir, groups_dir):
                d.mkdir(parents=True, exist_ok=True)
            inv_bytes = Path("tests/fixtures/synthetic_invoice.jpg").read_bytes()
            (uploads_dir / "f_demo0001" / "page_0.jpg").write_bytes(inv_bytes)

            demo_cfg = {
                "provider": "demo",
                "model_id": "demo/mock-v1",
                "ollama_base_url": "http://localhost:11434",
                "api_key": "",
                "custom_base_url": "",
                "batch_concurrency": 1,
                "fallback_provider": "",
                "fallback_model_id": "",
                "fallback_api_key": "",
                "fallback_custom_base_url": "",
            }
            with patch.object(bq_mod, "UPLOAD_DIR", uploads_dir), patch.object(
                bq_mod, "BATCHES_DIR", batches_dir
            ), patch.object(bq_mod, "VOUCHER_GROUPS_DIR", groups_dir), patch.object(
                bq_mod, "GROUPING_AUDIT_FILE", audit_path
            ), patch(
                "engine.general_extractor.get_env_model_config", return_value=demo_cfg
            ), patch(
                "engine.batch_queue.get_env_model_config", return_value=demo_cfg
            ):
                bq_mod._BATCHES.clear()
                bq_mod._TASKS.clear()
                batch = bq_mod.start_batch(
                    [{"file_id": "f_demo0001", "filename": "invoice.jpg", "page_count": 1}],
                    upload_dir=uploads_dir,
                    groups_dir=groups_dir,
                    audit_path=audit_path,
                )
                await bq_mod._TASKS[batch["batch_id"]]
                res = bq_mod.get_voucher_result(batch["batch_id"], "f_demo0001")
                self.assertIsNotNone(res)
                self.assertIn("extracted", res)
                self.assertNotIn("proposed_accounting", res)
                self.assertEqual(res["status"] if "status" in res else bq_mod.get_batch(batch["batch_id"])["items"][0]["status"], "review_required")
                bq_mod._BATCHES.clear()
                bq_mod._TASKS.clear()

    def test_packed_multiline_item_gst_and_round_off_and_delivery_note(self):
        from engine.accounting import interpret_and_validate_accounting
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alpha Textiles"},
                {"original_label": "Invoice No", "generated_key": "invoice_no", "raw_value": "142"},
                {"original_label": "Delivery Note", "generated_key": "delivery_note", "raw_value": "503"},
            ],
            "tables": [
                {
                    "headers": ["Sl No", "Description of Goods", "HSN/SAC", "Pcs", "Mtrs", "Rate (Incl.)", "Rate", "Per", "Amount"],
                    "rows": [
                        [
                            "1",
                            "COTTON FABRIC\nOutput CGST @ 2.5%\nOutput SGST @ 2.5%\nRound Off Adj",
                            "540710",
                            "11",
                            "1,040.60 MTR",
                            "91.35",
                            "87.00\n2.50 %\n2.50 %",
                            "MTR",
                            "90,532.20\n2,263.31\n2,263.31\n0.18",
                        ],
                        ["", "Total", "", "11", "1,040.60 MTR", "", "", "", "95,059.00"],
                    ],
                }
            ],
        }
        res = interpret_and_validate_accounting(doc)
        self.assertEqual(res["subtotal_taxable"], "90532.20")
        self.assertEqual(res["total_tax"], "4526.62")
        self.assertEqual(res["round_off"], "0.18")
        self.assertEqual(res["total_amount"], "95059.00")
        self.assertEqual(res["additional_charges"], [])
        self.assertEqual(res["reconciliation"]["status"], "matched")

    def test_negative_round_off_less_label(self):
        from engine.accounting import interpret_and_validate_accounting
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Beta Electricals"},
                {"original_label": "Sub-Total", "generated_key": "sub_total", "raw_value": "10,945.00"},
                {"original_label": "Add : CGST @ 9.00 %", "generated_key": "add_cgst_9_00", "raw_value": "985.05"},
                {"original_label": "Add : SGST @ 9.00 %", "generated_key": "add_sgst_9_00", "raw_value": "985.05"},
                {"original_label": "Less: Rounded Off (-)", "generated_key": "less_rounded_off", "raw_value": "0.10"},
                {"original_label": "GRAND TOTAL", "generated_key": "grand_total", "raw_value": "12,915.00"},
            ],
            "tables": [],
        }
        res = interpret_and_validate_accounting(doc)
        self.assertEqual(res["round_off"], "-0.10")
        self.assertEqual(res["reconciliation"]["status"], "matched")

    def test_headerless_tax_table_summary_row_not_double_counted(self):
        from engine.accounting import interpret_and_validate_accounting
        doc = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Gamma Pneumatics"},
                {"original_label": "Sub-Total", "generated_key": "sub_total", "raw_value": "13,872.00"},
                {"original_label": "Grand Total", "generated_key": "grand_total", "raw_value": "16,369.00"},
                {"original_label": "Round Off", "generated_key": "round_off", "raw_value": "0.04"},
            ],
            "tables": [
                {"headers": None, "rows": [["1", "Part A", "8414", "", "1", "nos", "13,872.00", "13,872.00"]]},
                {
                    "headers": None,
                    "rows": [
                        ["13,872.00", "9%", "1,248.48", "9%", "1,248.48", "2,496.96"],
                        ["13,872.00", "", "1,248.48", "", "1,248.48", "2,496.96"],
                    ],
                },
            ],
        }
        res = interpret_and_validate_accounting(doc)
        self.assertEqual(res["subtotal_taxable"], "13872.00")
        self.assertEqual(res["total_tax"], "2496.96")
        self.assertEqual(res["reconciliation"]["status"], "matched")

    def test_rupees_prefix_invoice_amount_and_words_total_fallback(self):
        from engine.accounting import interpret_and_validate_accounting
        # 1) "Rupees 4,720.00" in table Total row
        doc_rupees = {
            "document_type": "Tax Invoice",
            "fields": [{"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Unicom"}],
            "tables": [{
                "headers": ["Sl No", "Description", "Amount"],
                "rows": [["1", "AMC", "4,000.00"], ["", "CGST @ 9%", "360.00"], ["", "SGST @ 9%", "360.00"], ["", "Total", "Rupees 4,720.00"]],
            }],
        }
        r1 = interpret_and_validate_accounting(doc_rupees)
        self.assertEqual(r1["total_amount"], "4720.00")
        self.assertEqual(r1["reconciliation"]["status"], "matched")

        # 2) "Invoice Amount" field key
        doc_inv_amt = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Murugan"},
                {"original_label": "Sub Total", "generated_key": "sub_total", "raw_value": "4300.00"},
                {"original_label": "CGST @ 9 %", "generated_key": "cgst_9", "raw_value": "387.00"},
                {"original_label": "SGST @ 9 %", "generated_key": "sgst_9", "raw_value": "387.00"},
                {"original_label": "Invoice Amount", "generated_key": "invoice_amount", "raw_value": "5074.00"},
            ],
            "tables": [],
        }
        r2 = interpret_and_validate_accounting(doc_inv_amt)
        self.assertEqual(r2["total_amount"], "5074.00")
        self.assertEqual(r2["reconciliation"]["status"], "matched")

        # 3) Amount Chargeable (in words) fallback when numeric total is missing from OCR
        doc_words = {
            "document_type": "Tax Invoice",
            "fields": [
                {"original_label": "Supplier Name", "generated_key": "supplier_name", "raw_value": "Alcheme"},
                {"original_label": "CGST 9 %", "generated_key": "cgst_9", "raw_value": "1,170.00"},
                {"original_label": "SGST 9 %", "generated_key": "sgst_9", "raw_value": "1,170.00"},
                {"original_label": "Amount Chargeable (in words)", "generated_key": "amount_chargeable_in_words", "raw_value": "Indian Rupees Fifteen Thousand Three Hundred Forty Only"},
            ],
            "tables": [{"headers": ["Sl", "Description", "Amount"], "rows": [["1", "Glue", "13,000.00"]]}],
        }
        r3 = interpret_and_validate_accounting(doc_words)
        self.assertEqual(r3["total_amount"], "15340.00")
        self.assertEqual(r3["reconciliation"]["status"], "matched")


if __name__ == "__main__":
    unittest.main()
