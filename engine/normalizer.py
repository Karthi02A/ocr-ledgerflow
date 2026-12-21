from __future__ import annotations

import re
from datetime import datetime
from typing import Any


def to_snake_case(label: str) -> str:
    """Dynamically convert any document label into a clean snake_case key."""
    s = (label or "").strip()
    if not s:
        return "unknown_field"
    s = s.replace("&", " and ")
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s.lower())
    s = re.sub(r"_+", "_", s).strip("_")
    return s or "unknown_field"


_MONTH_FORMATS = ("%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%d-%B-%y", "%d %b %Y", "%d %b %y", "%d %B %Y", "%d %B %y")
_NUM_DATE_FORMATS = ("%d.%m.%Y", "%d.%m.%y", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%Y-%m-%d")


def normalize_date_str(raw: str) -> tuple[str | None, bool]:
    """Return (YYYY-MM-DD, is_valid_date). Never silently invents a date."""
    s = raw.strip()
    if not s:
        return None, False
    for fmt in _MONTH_FORMATS + _NUM_DATE_FORMATS:
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y-%m-%d"), True
        except ValueError:
            continue
    return None, False


def normalize_amount_str(raw: str) -> tuple[float | None, bool]:
    """Parse Indian/accounting amount strings like '708/-', '2,950.00', 'Rs. 600'."""
    s = raw.strip()
    if not s:
        return None, False
    cleaned = re.sub(r"(?i)^(rs\.?|inr|₹)\s*", "", s)
    cleaned = re.sub(r"/-$", "", cleaned).strip()
    cleaned = cleaned.replace(",", "")
    if re.fullmatch(r"-?\d+(?:\.\d*)?", cleaned):
        try:
            return float(cleaned), True
        except ValueError:
            return None, False
    return None, False


def normalize_field_value(original_label: str, raw_value: str) -> tuple[Any, list[str]]:
    """Normalize value based on content & label hint while preserving raw_value."""
    raw = (raw_value or "").strip()
    if not raw:
        return "", []

    label_l = original_label.lower()
    errors: list[str] = []

    is_date_label = any(w in label_l for w in ("date", "dated", "dob")) and "no" not in label_l and "number" not in label_l
    if is_date_label:
        iso, ok = normalize_date_str(raw)
        if ok and iso:
            return iso, []
        # Could be combined like '203 / 10.09.25' or partial handwriting
        if re.search(r"\d", raw):
            errors.append(f"Unparsed date format: '{raw}'")
        return raw, errors

    is_amt_label = any(w in label_l for w in ("amount", "total", "taxable", "cgst", "sgst", "igst", "rate", "subtotal", "value", "fee", "income"))
    if is_amt_label and "%" not in raw:
        num, ok = normalize_amount_str(raw)
        if ok and num is not None:
            return num, []

    return raw, errors


def build_structured_document(
    document_id: str,
    source_page: int,
    document_type: str,
    sections: list[dict[str, Any]],
    tables: list[dict[str, Any]],
    raw_ocr: dict[str, Any],
) -> dict[str, Any]:
    """Assemble Stage F structured JSON keeping raw_ocr separate from normalized fields."""
    flat_fields: list[dict[str, Any]] = []
    doc_validation_errors: list[str] = []
    any_review_required = False
    key_counts: dict[str, int] = {}
    key_value_summary: dict[str, Any] = {}

    for sec in sections:
        sec_name = sec.get("section_name") or "General"
        normalized_sec_fields: list[dict[str, Any]] = []

        for fld in sec.get("fields", []):
            orig_label = (fld.get("original_label") or "").strip()
            raw_val = "" if fld.get("raw_value") is None else str(fld.get("raw_value")).strip()
            gen_key = to_snake_case(orig_label)
            norm_val, val_errors = normalize_field_value(orig_label, raw_val)

            mapping_status = fld.get("mapping_status") or ("blank" if raw_val == "" else "mapped")
            fld_errors = list(fld.get("validation_errors") or []) + val_errors
            review_req = bool(fld.get("review_required")) or mapping_status == "uncertain" or bool(fld_errors)

            if review_req:
                any_review_required = True
            doc_validation_errors.extend(fld_errors)

            item = {
                "section": sec_name,
                "original_label": orig_label,
                "generated_key": gen_key,
                "raw_value": raw_val,
                "normalized_value": norm_val,
                "bbox": fld.get("bbox"),
                "source_page": source_page,
                "mapping_status": mapping_status,
                "validation_errors": fld_errors,
                "review_required": review_req,
            }
            normalized_sec_fields.append(item)
            flat_fields.append(item)

            # Disambiguate repeated keys in summary (e.g. amount, amount_2, amount_3)
            count = key_counts.get(gen_key, 0) + 1
            key_counts[gen_key] = count
            summary_key = gen_key if count == 1 else f"{gen_key}_{count}"
            key_value_summary[summary_key] = norm_val

        sec["fields"] = normalized_sec_fields

    norm_tables: list[dict[str, Any]] = []
    for tbl in tables or []:
        tcopy = dict(tbl)
        tcopy.setdefault("source_page", source_page)
        norm_tables.append(tcopy)

    return {
        "document_id": document_id,
        "document_type": document_type or "Unknown",
        "source_page": source_page,
        "sections": sections,
        "fields": flat_fields,
        "tables": norm_tables,
        "key_value_summary": key_value_summary,
        "validation_errors": doc_validation_errors,
        "review_required": any_review_required,
        "raw_ocr": raw_ocr,
    }
