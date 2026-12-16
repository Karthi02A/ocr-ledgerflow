from __future__ import annotations

from pathlib import Path

from engine.layout_ocr import detect_layout_regions
from engine.mapper import map_spatial_blocks, map_structured_ocr
from engine.normalizer import build_structured_document, to_snake_case
from engine.preprocess import preprocess_page


def test_dynamic_snake_case():
    assert to_snake_case("Purchase Entry Date") == "purchase_entry_date"
    assert to_snake_case("Material Received & Checked By") == "material_received_and_checked_by"
    assert to_snake_case("HSN / SAC") == "hsn_sac"
    assert to_snake_case("Custom Unknown Label 123") == "custom_unknown_label_123"


def test_spatial_mapping_blank_cells_and_repeated_amounts():
    # Simulated 2-row form grid:
    # Row 0: [Order No. & Date] [ ] | [Amount] [600]
    # Row 1: [Purchase Entry Date] [10.09.25] | [Amount] [708/-]
    layout = {
        "rows": [
            [[10, 10, 150, 50], [150, 10, 260, 50], [260, 10, 350, 50], [350, 10, 450, 50]],
            [[10, 60, 150, 100], [150, 60, 260, 100], [260, 60, 350, 100], [350, 60, 450, 100]],
        ]
    }
    blocks = [
        {"text": "Order No. & Date", "bbox": [15, 15, 140, 45]},
        # Cell [150, 10, 260, 50] is intentionally BLANK
        {"text": "Amount", "bbox": [265, 15, 340, 45]},
        {"text": "600", "bbox": [355, 15, 420, 45]},
        {"text": "Purchase Entry Date", "bbox": [15, 65, 140, 95]},
        {"text": "10.09.25", "bbox": [155, 65, 250, 95]},
        {"text": "Amount", "bbox": [265, 65, 340, 95]},
        {"text": "708/-", "bbox": [355, 65, 420, 95]},
    ]

    sections, tables = map_spatial_blocks(blocks, layout)
    doc = build_structured_document("doc_1", 1, "Material Inward Check List", sections, tables, {"raw_text": ""})

    fields = doc["fields"]
    assert len(fields) == 4
    # Blank cell must stay blank, NOT pull 600
    assert fields[0]["generated_key"] == "order_no_and_date"
    assert fields[0]["raw_value"] == ""
    assert fields[0]["mapping_status"] == "blank"

    # Both Amount fields preserved separately
    assert fields[1]["generated_key"] == "amount"
    assert fields[1]["normalized_value"] == 600.0
    assert fields[2]["generated_key"] == "purchase_entry_date"
    assert fields[2]["normalized_value"] == "2025-09-10"
    assert fields[3]["generated_key"] == "amount"
    assert fields[3]["normalized_value"] == 708.0
    assert doc["key_value_summary"]["amount"] == 600.0
    assert doc["key_value_summary"]["amount_2"] == 708.0


def test_semantic_anomaly_flags_bleed_for_review():
    parsed = {
        "document_type": "Material Inward Check List",
        "sections": [
            {
                "section_name": "Material Inward Check List",
                "fields": [
                    {"label": "Purchase Entry Date", "raw_value": "600", "uncertain": False},
                ],
            }
        ],
        "tables": [],
        "raw_text": "Purchase Entry Date 600",
    }
    dtype, sections, tables = map_structured_ocr(parsed)
    doc = build_structured_document("doc_2", 1, dtype, sections, tables, {"raw_text": parsed["raw_text"]})
    assert doc["review_required"] is True
    assert doc["fields"][0]["mapping_status"] == "uncertain"
    assert len(doc["validation_errors"]) >= 1


def test_preprocess_and_layout_on_sample_invoice():
    sample_files = [
        Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg"),
        Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg"),
    ]
    for img_path in sample_files:
        assert img_path.exists(), f"Missing sample voucher image: {img_path}"
        prep = preprocess_page(img_path.read_bytes())
        assert prep["width"] <= 1500 and prep["height"] <= 1500
        layout = detect_layout_regions(prep["bgr"])
        assert layout["cells_count"] > 0
        print(
            f"{img_path.name} -> size={prep['width']}x{prep['height']}, "
            f"skew={prep['skew_angle']}deg, prep={prep['preprocess_ms']}ms, "
            f"layout={layout['layout_ms']}ms, cells={layout['cells_count']}, rows={len(layout['rows'])}"
        )


if __name__ == "__main__":
    test_dynamic_snake_case()
    test_spatial_mapping_blank_cells_and_repeated_amounts()
    test_semantic_anomaly_flags_bleed_for_review()
    test_preprocess_and_layout_on_sample_invoice()
    print("ALL MAPPER & LAYOUT UNIT TESTS PASSED")
