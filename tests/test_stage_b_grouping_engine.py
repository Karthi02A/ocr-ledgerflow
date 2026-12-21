from __future__ import annotations

import json
import unittest
from pathlib import Path

from engine.transaction_grouping import (
    ROLE_DELIVERY_NOTE,
    ROLE_INWARD_CHECKLIST,
    ROLE_PRIMARY_INVOICE,
    analyze_and_group_vouchers,
    classify_page_role,
    evaluate_page_pair,
    extract_linking_signals,
)


def _doc(dt: str, fields: list[tuple[str, str, str]], tables: list | None = None, raw: str = "") -> dict:
    return {
        "document_type": dt,
        "fields": [
            {"section": sec, "original_label": lbl, "raw_value": val, "normalized_value": val}
            for sec, lbl, val in fields
        ],
        "tables": tables or [],
        "raw_ocr": {"raw_text": raw},
        "review_required": False,
    }


class TestStageBGroupingEngine(unittest.TestCase):
    def test_1_tax_invoice_with_challan_no_not_misclassified_and_multipage_invoice_grouped(self):
        p1 = _doc(
            "Tax Invoice",
            [
                ("Header", "Company Name", "Alpha Pneumatic Pvt Ltd"),
                ("Header", "GSTIN", "33AAYCA6090M1ZY"),
                ("Invoice Details", "Invoice No.", "INV/100/25-26"),
                ("Invoice Details", "Challan No", "DC/501"),
                ("Invoice Details", "Date of Invoice", "30-Jul-25"),
            ],
        )
        p2 = _doc(
            "Invoice",
            [
                ("Header", "Company Name", "Alpha Pneumatic Pvt Ltd"),
                ("Header", "GSTIN", "33AAYCA6090M1ZY"),
                ("Invoice Details", "Invoice No.", "INV/100/25-26"),
                ("Invoice Details", "Challan No", "DC/501"),
                ("Invoice Details", "Date of Invoice", "30-Jul-25"),
                ("Summary", "Sub-Total", "10,000.00"),
                ("Summary", "Grand Total", "11,800.00"),
            ],
        )
        self.assertEqual(classify_page_role(p1), ROLE_PRIMARY_INVOICE)
        self.assertEqual(classify_page_role(p2), ROLE_PRIMARY_INVOICE)

        recs = [
            {"voucher_id": "v1", "group": {"pages": [{"file_id": "f1", "page_idx": 0}]}, "extracted": p1},
            {"voucher_id": "v2", "group": {"pages": [{"file_id": "f2", "page_idx": 0}]}, "extracted": p2},
        ]
        res = analyze_and_group_vouchers(recs, auto_merge=False)
        self.assertEqual(len(res["auto_merged"]), 1)
        self.assertEqual(res["auto_merged"][0]["source_voucher_ids"], ["v1", "v2"])

    def test_2_grid_table_checklist_and_taxable_vs_gross_matching(self):
        chk = _doc(
            "Material Inward Check List",
            [("Header", "Company Name", "Buyer Corp Pvt Ltd")],
            tables=[
                {
                    "table_name": "MATERIAL INWARD CHECK LIST",
                    "headers": ["Material Received & Checked by", "Date", "Signature"],
                    "rows": [
                        ["Rajesh", "04/08/25", ""],
                        ["Order No. & Date", "Amount", "Verified by"],
                        ["053/30.06.25", "600/-", ""],
                        ["Purchase Entry Date", "Amount", "Entered By"],
                        ["04.08.25", "708/-", "Rajesh"],
                        ["Payment due date", "Original Commercial Inv rec/Not Rec", "Ori/Trans Excise"],
                        ["31-07-25", "FY2526/0616", "Original"],
                    ],
                }
            ],
        )
        inv = _doc(
            "Tax Invoice",
            [
                ("Header", "Company Name", "Vendor Industries"),
                ("Header", "GSTIN", "33AAUFV7073L1ZC"),
                ("Invoice Details", "#", "FY2526/0616"),
                ("Invoice Details", "Ack Date", "05-Aug-25"),
                ("Invoice Details", "Dated", "31-Jul-25"),
                ("Billing", "Billed To GSTIN", "33AACCR8740B1ZP"),
                ("Summary", "Sub Total", "600.00"),
                ("Summary", "Grand Total", "708.00"),
            ],
        )
        self.assertEqual(classify_page_role(chk), ROLE_INWARD_CHECKLIST)
        s_chk = extract_linking_signals(chk)
        s_inv = extract_linking_signals(inv)
        self.assertEqual(s_chk["invoice_number"], "FY2526/0616")
        self.assertEqual(s_inv["invoice_number"], "FY2526/0616")
        self.assertEqual(s_inv["date"], "2025-07-31")
        self.assertEqual(s_inv["buyer_gstin"], "33AACCR8740B1ZP")
        self.assertEqual(s_inv["party_gstin"], "33AAUFV7073L1ZC")

        ev = evaluate_page_pair(s_chk, s_inv, is_adjacent=True)
        self.assertEqual(ev["decision"], "auto_group")

    def test_3_supporting_doc_cannot_be_suggested_to_multiple_same_supplier_invoices(self):
        chk_missing_inv = _doc(
            "Material Inward Check List",
            [
                ("Header", "Company Name", "Buyer Corp"),
                ("Details", "Supplier Name", "Alpha Supplier"),
                ("Details", "Purchase Entry Date", "10-09-2025"),
                ("Details", "Amount", "2000.00"),
            ],
        )
        inv1 = _doc(
            "Tax Invoice",
            [
                ("Header", "Company Name", "Alpha Supplier"),
                ("Invoice", "Invoice No", "A-101"),
                ("Invoice", "Dated", "20-Aug-2025"),
                ("Totals", "Grand Total", "2000.00"),
            ],
        )
        inv2 = _doc(
            "Tax Invoice",
            [
                ("Header", "Company Name", "Alpha Supplier"),
                ("Invoice", "Invoice No", "A-102"),
                ("Invoice", "Dated", "20-Aug-2025"),
                ("Totals", "Grand Total", "2000.00"),
            ],
        )
        recs = [
            {"voucher_id": "v_chk", "group": {"pages": [{"file_id": "f1", "page_idx": 0}]}, "extracted": chk_missing_inv},
            {"voucher_id": "v_inv1", "group": {"pages": [{"file_id": "f2", "page_idx": 0}]}, "extracted": inv1},
            {"voucher_id": "v_inv2", "group": {"pages": [{"file_id": "f3", "page_idx": 0}]}, "extracted": inv2},
        ]
        res = analyze_and_group_vouchers(recs, auto_merge=False)
        self.assertEqual(len(res["auto_merged"]), 0)
        # Exactly 1 suggestion (closest adjacent inv1), never assigned to both inv1 and inv2
        self.assertEqual(len(res["suggested_groups"]), 1)
        self.assertEqual(res["suggested_groups"][0]["voucher_ids"], ["v_chk", "v_inv1"])

    def test_4_ocr_typo_with_po_and_amount_suggests_without_auto_merging_distinct_invoices(self):
        chk_typo = _doc(
            "Material Inward Check List",
            [
                ("Header", "Supplier Name", "Beta Electric Pvt Ltd"),
                ("Details", "Original Commercial Inv", "R-257038"),
                ("Details", "Order No", "PO/067"),
                ("Details", "Date", "31-07-2025"),
                ("Details", "Amount", "20386.00"),
            ],
        )
        inv = _doc(
            "Tax Invoice",
            [
                ("Header", "Company Name", "Beta Electric Pvt Ltd"),
                ("Details", "Invoice No", "R-251038"),
                ("Details", "PO No", "PO/067"),
                ("Details", "Date", "30-07-2025"),
                ("Summary", "Sub Total", "20386.08"),
            ],
        )
        ev = evaluate_page_pair(extract_linking_signals(chk_typo), extract_linking_signals(inv), is_adjacent=True)
        self.assertEqual(ev["decision"], "suggested_group")
        self.assertEqual(ev["confidence"], "medium")

    def test_5_vouchers_11_20_reference_dataset_evaluation(self):
        ref_dir = Path("data/reference_datasets/vouchers_11_20")
        man_path = ref_dir / "manifest.json"
        if not man_path.exists():
            self.skipTest("vouchers_11_20 reference dataset not present")

        expected = json.loads((ref_dir / "expected_transactions.json").read_text(encoding="utf-8"))
        records = []
        for p in sorted((ref_dir / "pages").glob("page_*.json")):
            d = json.loads(p.read_text(encoding="utf-8"))
            pno = d["page_number"]
            records.append(
                {
                    "voucher_id": f"p{pno:02d}",
                    "group": {"pages": [{"file_id": f"f_{pno:02d}", "page_idx": 0}]},
                    "extracted": d["extracted"],
                }
            )

        res = analyze_and_group_vouchers(records, auto_merge=False)
        expected_sets = {tuple(f"p{n:02d}" for n in tx["pages"]) for tx in expected}
        auto_sets = {tuple(m["source_voucher_ids"]) for m in res["auto_merged"]}
        sug_sets = {tuple(s["voucher_ids"]) for s in res["suggested_groups"]}
        combined_sets = auto_sets | sug_sets

        # Every expected group is recovered cleanly (auto-grouped or suggested), zero false merges
        self.assertEqual(combined_sets, expected_sets)
        self.assertGreaterEqual(len(auto_sets), 7)
        # Preserve original scan order in every group
        for grp_tuple in combined_sets:
            self.assertEqual(list(grp_tuple), sorted(grp_tuple))
        # No supporting page assigned to multiple suggestions
        sug_supps = [s["supporting_voucher_id"] for s in res["suggested_groups"]]
        self.assertEqual(len(sug_supps), len(set(sug_supps)))

    def test_6_ocr_confusable_inv_match_vs_numeric_core_conflict(self):
        inv = _doc(
            "Tax Invoice",
            [
                ("Header", "Company Name", "Generic Vendor Co"),
                ("Header", "Invoice No.", "AI/0188/25-26"),
                ("Header", "Invoice Date", "17/09/2025"),
                ("Summary", "Sub Total", "1200.00"),
                ("Summary", "Bill Total", "1416.00"),
                ("Summary", "A/C Number", "10126566322"),
            ],
        )
        chk_confusable = _doc(
            "Material Inward Check List",
            [
                ("Details", "Original Commercial Inv rec/Not Rec", "A1/0188/25-26"),
                ("Details", "Purchase Entry Date", "17.09.25"),
                ("Details", "Amount", "1416/-"),
                ("Details", "Bank Details", "IDFC A/C 10126566322"),
            ],
        )
        chk_diff_num = _doc(
            "Material Inward Check List",
            [
                ("Details", "Original Commercial Inv rec/Not Rec", "AI/0189/25-26"),
                ("Details", "Purchase Entry Date", "17.09.25"),
                ("Details", "Amount", "1416/-"),
            ],
        )
        sig_inv = extract_linking_signals(inv)
        self.assertEqual(sig_inv["gross_total"], 1416.0)
        ev_ok = evaluate_page_pair(sig_inv, extract_linking_signals(chk_confusable), is_adjacent=True)
        self.assertEqual(ev_ok["decision"], "suggested_group")
        self.assertEqual(ev_ok["confidence"], "medium")

        ev_diff = evaluate_page_pair(sig_inv, extract_linking_signals(chk_diff_num), is_adjacent=True)
        self.assertEqual(ev_diff["decision"], "keep_separate")
        self.assertEqual(ev_diff["score"], -100)

    def test_7_same_supplier_different_invoice_numbers_never_merged(self):
        inv1 = _doc(
            "Tax Invoice",
            [
                ("Header", "Supplier Name", "Repeat Vendor Pvt Ltd"),
                ("Header", "GSTIN", "33AAYCA6090M1ZY"),
                ("Header", "Invoice No", "INV/1001/25-26"),
                ("Header", "Date", "30-07-2025"),
                ("Summary", "Bill Total", "5900.00"),
            ],
        )
        inv2 = _doc(
            "Tax Invoice",
            [
                ("Header", "Supplier Name", "Repeat Vendor Pvt Ltd"),
                ("Header", "GSTIN", "33AAYCA6090M1ZY"),
                ("Header", "Invoice No", "INV/1002/25-26"),
                ("Header", "Date", "30-07-2025"),
                ("Summary", "Bill Total", "5900.00"),
            ],
        )
        ev = evaluate_page_pair(extract_linking_signals(inv1), extract_linking_signals(inv2), is_adjacent=True)
        self.assertEqual(ev["decision"], "keep_separate")

    def test_8_non_adjacent_supporting_and_missing_ref_multi_signal(self):
        records = []
        # Page 0: supporting doc with missing invoice no, has bank account + amount + date
        records.append({
            "voucher_id": "v_supp_far",
            "group": {"pages": [{"file_id": "f0", "page_idx": 0}]},
            "extracted": _doc(
                "Material Inward Check List",
                [
                    ("Details", "Purchase Entry Date", "12-08-2025"),
                    ("Details", "Amount", "8500.00"),
                    ("Details", "Bank Details", "A/C 998877665544"),
                ],
            ),
        })
        # Pages 1..10: unrelated invoices
        for k in range(1, 11):
            records.append({
                "voucher_id": f"v_mid_{k}",
                "group": {"pages": [{"file_id": f"f{k}", "page_idx": 0}]},
                "extracted": _doc(
                    "Tax Invoice",
                    [
                        ("Header", "Supplier Name", f"Other Vendor {k}"),
                        ("Header", "Invoice No", f"OTH/{2000 + k}"),
                        ("Header", "Date", "12-08-2025"),
                        ("Summary", "Bill Total", f"{1000 + k * 77}.00"),
                    ],
                ),
            })
        # Page 11: matching primary invoice (non-adjacent, 11 pages away)
        records.append({
            "voucher_id": "v_prim_far",
            "group": {"pages": [{"file_id": "f11", "page_idx": 0}]},
            "extracted": _doc(
                "Tax Invoice",
                [
                    ("Header", "Supplier Name", "Far Vendor Ltd"),
                    ("Header", "Invoice No", "FAR/777/25-26"),
                    ("Header", "Date", "12-08-2025"),
                    ("Summary", "Bill Total", "8500.00"),
                    ("Summary", "A/C Number", "998877665544"),
                ],
            ),
        })
        res = analyze_and_group_vouchers(records, auto_merge=False)
        self.assertEqual(len(res["auto_merged"]), 0)
        self.assertEqual(len(res["suggested_groups"]), 1)
        self.assertEqual(set(res["suggested_groups"][0]["voucher_ids"]), {"v_supp_far", "v_prim_far"})

    def test_9_conflicting_dates_downgrades_to_suggestion(self):
        inv = _doc(
            "Tax Invoice",
            [
                ("Header", "Supplier Name", "Date Check Co"),
                ("Header", "Invoice No", "DC/501"),
                ("Header", "Date", "20-08-2025"),
                ("Summary", "Bill Total", "3200.00"),
            ],
        )
        chk_early = _doc(
            "Material Inward Check List",
            [
                ("Details", "Commercial Inv No", "DC/501"),
                ("Details", "Date", "10-08-2025"),
                ("Details", "Amount", "3200.00"),
            ],
        )
        ev = evaluate_page_pair(extract_linking_signals(inv), extract_linking_signals(chk_early), is_adjacent=True)
        self.assertEqual(ev["decision"], "suggested_group")
        self.assertEqual(ev["confidence"], "medium")

    def test_10_large_1000_page_synthetic_batch_performance_and_accuracy(self):
        import time
        import tracemalloc

        records = []
        expected_pairs = set()
        # 500 transactions x 2 pages = 1,000 pages (some non-adjacent)
        for tx_idx in range(500):
            amt = f"{1000 + tx_idx * 13}.00"
            inv_no = f"SYN/{10000 + tx_idx}/25-26"
            records.append({
                "voucher_id": f"c_{tx_idx:04d}",
                "group": {"pages": [{"file_id": f"fc_{tx_idx}", "page_idx": 0}]},
                "extracted": _doc(
                    "Material Inward Check List",
                    [
                        ("Details", "Commercial Inv No", inv_no),
                        ("Details", "Date", "15-09-2025"),
                        ("Details", "Amount", amt),
                    ],
                ),
            })
            records.append({
                "voucher_id": f"i_{tx_idx:04d}",
                "group": {"pages": [{"file_id": f"fi_{tx_idx}", "page_idx": 0}]},
                "extracted": _doc(
                    "Tax Invoice",
                    [
                        ("Header", "Supplier Name", f"Vendor {tx_idx % 50}"),
                        ("Header", "Invoice No", inv_no),
                        ("Header", "Date", "15-09-2025"),
                        ("Summary", "Bill Total", amt),
                    ],
                ),
            })
            expected_pairs.add((f"c_{tx_idx:04d}", f"i_{tx_idx:04d}"))

        t0 = time.perf_counter()
        res = analyze_and_group_vouchers(records, auto_merge=False)
        elapsed = time.perf_counter() - t0

        tracemalloc.start()
        analyze_and_group_vouchers(records, auto_merge=False)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        actual_pairs = {tuple(m["source_voucher_ids"]) for m in res["auto_merged"]}
        self.assertEqual(actual_pairs, expected_pairs)
        self.assertEqual(len(res["suggested_groups"]), 0)
        self.assertEqual(res["counts"]["accounting_transaction_count"], 500)
        self.assertLess(elapsed, 2.0, f"1000-page grouping took too long: {elapsed:.2f}s")
        self.assertLess(peak_bytes, 100 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
