from __future__ import annotations

import re
from typing import Any


def _center(bbox: list[int]) -> tuple[float, float]:
    return (bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0


def _point_in_box(cx: float, cy: float, box: list[int]) -> bool:
    return box[0] <= cx <= box[2] and box[1] <= cy <= box[3]


def _looks_like_value_only(text: str) -> bool:
    s = text.strip()
    if not s:
        return False
    # Pure numbers, amounts, dates, GSTINs, IFSCs
    if re.fullmatch(r"[\d,./\-:%]+", s):
        return True
    if re.fullmatch(r"(?i)(rs\.?|inr|₹)?\s*[\d,]+(\.\d+)?/?-?", s):
        return True
    return False


_SUSPECT_HEADER_VALUES = {
    "dated",
    "date",
    "mode/terms of payment",
    "other reference(s)",
    "other refrence(s)",
    "delivery note",
    "buyer's order no",
    "suplier's ref",
    "supplier's ref",
    "despatch through",
    "destination",
}


def _check_semantic_anomaly(label: str, raw_value: str) -> tuple[str, list[str], bool]:
    """Flag obvious label-value mismatches (e.g. Date field containing '600' or neighbour header)."""
    lbl = label.lower()
    val = raw_value.strip()
    if not val:
        return "blank", [], False

    if val.lower() in _SUSPECT_HEADER_VALUES:
        return "uncertain", [f"Value '{val}' under '{label}' looks like a neighbouring form header, not a value"], True

    # Date-only label receiving a bare number without date separators (likely column bleed)
    if ("date" in lbl or "dated" in lbl) and "no" not in lbl and "number" not in lbl and "days" not in lbl:
        if re.fullmatch(r"\d+(?:\.\d+)?/?-?", val) and len(val) <= 6:
            return "uncertain", [f"Value '{val}' under '{label}' looks like an amount/number, not a date"], True

    return "mapped", [], False


def map_spatial_blocks(
    blocks: list[dict[str, Any]],
    layout: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Template-independent spatial mapper using bounding boxes and detected table rows/cells.
    Prevents neighbouring-column bleed and preserves repeated labels and blank cells.
    """
    rows = layout.get("rows") or []
    sections: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    used_block_indices: set[int] = set()

    # 1. Map bordered table/form rows first using cell geometry
    if rows:
        table_fields: list[dict[str, Any]] = []
        for r_idx, row_cells in enumerate(rows):
            row_texts: list[tuple[list[int], str]] = []
            for cell in row_cells:
                in_cell = []
                for b_idx, blk in enumerate(blocks):
                    cx, cy = _center(blk["bbox"])
                    if _point_in_box(cx, cy, cell):
                        in_cell.append((b_idx, blk))
                in_cell.sort(key=lambda x: (x[1]["bbox"][1] // 10, x[1]["bbox"][0]))
                for b_idx, _ in in_cell:
                    used_block_indices.add(b_idx)
                joined = " ".join(b["text"].strip() for _, b in in_cell if b.get("text"))
                row_texts.append((cell, joined))

            # Pair cells within the same row or handle stacked label+value inside one cell
            c_idx = 0
            while c_idx < len(row_texts):
                cell_box, txt = row_texts[c_idx]
                if not txt:
                    c_idx += 1
                    continue

                # Case A: Single cell contains "Label: Value" or "Label\nValue"
                if ":" in txt and not txt.endswith(":"):
                    lbl, val = txt.split(":", 1)
                    lbl, val = lbl.strip(), val.strip()
                    if lbl and not _looks_like_value_only(lbl):
                        status, errs, rev = _check_semantic_anomaly(lbl, val)
                        table_fields.append({
                            "original_label": lbl,
                            "raw_value": val,
                            "bbox": cell_box,
                            "mapping_status": status,
                            "validation_errors": errs,
                            "review_required": rev,
                        })
                        c_idx += 1
                        continue

                # Case B: Label cell followed by adjacent value cell in same row
                if c_idx + 1 < len(row_texts) and not _looks_like_value_only(txt):
                    next_box, next_txt = row_texts[c_idx + 1]
                    # Only pair horizontally if next cell is empty or looks like a value (not another label)
                    lbl = txt.rstrip(":").strip()
                    if next_txt == "" or _looks_like_value_only(next_txt) or ":" not in next_txt:
                        status, errs, rev = _check_semantic_anomaly(lbl, next_txt)
                        table_fields.append({
                            "original_label": lbl,
                            "raw_value": next_txt,
                            "bbox": next_box if next_txt else cell_box,
                            "mapping_status": status,
                            "validation_errors": errs,
                            "review_required": rev,
                        })
                        c_idx += 2
                        continue

                c_idx += 1

        if table_fields:
            sections.append({"section_name": "Detected Grid / Form", "fields": table_fields})

    # 2. Map remaining unboxed blocks by reading order (inline ':' or right-neighbour on same line)
    free_blocks = [
        (idx, blk) for idx, blk in enumerate(blocks) if idx not in used_block_indices and blk.get("text", "").strip()
    ]
    free_blocks.sort(key=lambda x: (x[1]["bbox"][1] // 14, x[1]["bbox"][0]))

    free_fields: list[dict[str, Any]] = []
    skip_free: set[int] = set()
    for pos, (idx, blk) in enumerate(free_blocks):
        if idx in skip_free:
            continue
        txt = blk["text"].strip()
        if ":" in txt and not txt.endswith(":"):
            lbl, val = txt.split(":", 1)
            lbl, val = lbl.strip(), val.strip()
            if lbl and not _looks_like_value_only(lbl):
                status, errs, rev = _check_semantic_anomaly(lbl, val)
                free_fields.append({
                    "original_label": lbl,
                    "raw_value": val,
                    "bbox": blk["bbox"],
                    "mapping_status": status,
                    "validation_errors": errs,
                    "review_required": rev,
                })
                continue

        # Check right-neighbour on same horizontal line
        if pos + 1 < len(free_blocks) and not _looks_like_value_only(txt):
            n_idx, n_blk = free_blocks[pos + 1]
            _, cy1 = _center(blk["bbox"])
            _, cy2 = _center(n_blk["bbox"])
            h1 = max(10, blk["bbox"][3] - blk["bbox"][1])
            dx = n_blk["bbox"][0] - blk["bbox"][2]
            if abs(cy1 - cy2) <= h1 * 0.8 and 0 <= dx <= 220:
                lbl = txt.rstrip(":").strip()
                val = n_blk["text"].strip()
                status, errs, rev = _check_semantic_anomaly(lbl, val)
                free_fields.append({
                    "original_label": lbl,
                    "raw_value": val,
                    "bbox": n_blk["bbox"],
                    "mapping_status": status,
                    "validation_errors": errs,
                    "review_required": rev,
                })
                skip_free.add(n_idx)

    if free_fields:
        sections.append({"section_name": "Free-Text / Header & Footer", "fields": free_fields})

    return sections, tables


def map_structured_ocr(parsed_ocr: dict[str, Any]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Map sectioned/tabular OCR output into standardized sections & tables,
    preserving repeated labels, blank fields, dict-style items, and flagging anomalies.
    """
    doc_type = (parsed_ocr.get("document_type") or "Unknown").strip()
    raw_sections = parsed_ocr.get("sections") or []
    tables = list(parsed_ocr.get("tables") or [])
    mapped_sections: list[dict[str, Any]] = []

    for sec in raw_sections:
        # Rescue tables that the model placed inside `sections`
        if "table_name" in sec or ("headers" in sec and "rows" in sec):
            tables.append({
                "table_name": sec.get("table_name") or sec.get("section_name") or "Table",
                "headers": sec.get("headers") or [],
                "rows": sec.get("rows") or [],
            })
            continue

        sec_name = (sec.get("section_name") or "General").strip()
        mapped_fields: list[dict[str, Any]] = []
        for fld in sec.get("fields") or []:
            if not isinstance(fld, dict):
                continue

            # Case 1: Standard {"label": ..., "raw_value": ...}
            if "label" in fld or "original_label" in fld:
                lbl = (fld.get("label") or fld.get("original_label") or "").strip()
                if not lbl:
                    continue
                val = "" if fld.get("raw_value") is None else str(fld.get("raw_value")).strip()
                model_uncertain = bool(fld.get("uncertain", False))
                status, errs, rev = _check_semantic_anomaly(lbl, val)
                if model_uncertain:
                    if not val:
                        val = "unclear"
                    status = "uncertain"
                    rev = True
                elif val.lower() in ("unclear", "[unclear]", "illegible", "[illegible]"):
                    status = "uncertain"
                    rev = True
                mapped_fields.append({
                    "original_label": lbl,
                    "raw_value": val,
                    "bbox": fld.get("bbox"),
                    "mapping_status": status,
                    "validation_errors": errs,
                    "review_required": rev,
                })
            else:
                # Case 2: Model emitted flat key-value dict like {"bank_name": "Union Bank", "a/c_no": "..."}
                model_uncertain = bool(fld.get("uncertain", False))
                for k, v in fld.items():
                    if k in ("uncertain", "bbox"):
                        continue
                    lbl = str(k).replace("_", " ").strip()
                    val = "" if v is None else str(v).strip()
                    status, errs, rev = _check_semantic_anomaly(lbl, val)
                    if model_uncertain:
                        status = "uncertain"
                        rev = True
                    mapped_fields.append({
                        "original_label": lbl,
                        "raw_value": val,
                        "bbox": fld.get("bbox"),
                        "mapping_status": status,
                        "validation_errors": errs,
                        "review_required": rev,
                    })

        if mapped_fields:
            mapped_sections.append({"section_name": sec_name, "fields": mapped_fields})

    return doc_type, mapped_sections, tables
