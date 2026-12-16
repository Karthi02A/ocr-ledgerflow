from __future__ import annotations

import csv
import io
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape


def _active_doc(res: dict[str, Any]) -> dict[str, Any]:
    """Return reviewer-corrected extraction if present, else original immutable extraction."""
    return res.get("corrected_extracted") or res.get("extracted") or {}


def _doc_pages(doc: dict[str, Any]) -> list[dict[str, Any]]:
    if not doc or not isinstance(doc, dict):
        return []
    pages = doc.get("pages")
    if isinstance(pages, list) and pages:
        return pages
    return [doc]


def _iter_page_fields(page: dict[str, Any]):
    """Yield (section_name, field_dict) from either `sections[]` or flat `fields[]`."""
    sections = page.get("sections") or []
    if sections:
        for sec in sections:
            sname = str(sec.get("section_name") or "General")
            for fld in sec.get("fields") or []:
                yield sname, fld
    else:
        for fld in page.get("fields") or []:
            yield str(fld.get("section") or "General"), fld


def _raw_field_lookup(raw_doc: dict[str, Any]) -> dict[tuple[int, str, str, int], str]:
    """Map (page, section, label, occurrence_idx) -> raw_value from immutable extracted OCR."""
    lookup: dict[tuple[int, str, str, int], str] = {}
    for p_idx, page in enumerate(_doc_pages(raw_doc), start=1):
        default_pno = int(page.get("source_page") or p_idx)
        occ: dict[tuple[int, str, str], int] = {}
        for sname, fld in _iter_page_fields(page):
            pno = int(fld.get("source_page") or default_pno)
            lbl = str(fld.get("original_label") or fld.get("label") or "")
            idx = occ.get((pno, sname, lbl), 0)
            occ[(pno, sname, lbl)] = idx + 1
            lookup[(pno, sname, lbl, idx)] = str(fld.get("raw_value") or "")
    return lookup


def _collect_field_rows(results: list[dict[str, Any]]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for res in results:
        doc_name = res.get("filename") or res.get("file_id") or ""
        doc_id = res.get("file_id") or ""
        status = res.get("status") or ""
        raw_lookup = _raw_field_lookup(res.get("extracted") or {})
        active = _active_doc(res)

        for p_idx, page in enumerate(_doc_pages(active), start=1):
            default_pno = int(page.get("source_page") or p_idx)
            doc_type = str(page.get("document_type") or active.get("document_type") or active.get("document_title") or "")
            occ: dict[tuple[int, str, str], int] = {}
            for sname, fld in _iter_page_fields(page):
                pno = int(fld.get("source_page") or default_pno)
                lbl = str(fld.get("original_label") or fld.get("label") or "")
                idx = occ.get((pno, sname, lbl), 0)
                occ[(pno, sname, lbl)] = idx + 1
                raw_val = raw_lookup.get((pno, sname, lbl, idx), str(fld.get("original_raw_value") or fld.get("raw_value") or ""))
                cur_val = fld.get("corrected_value")
                if cur_val is None:
                    cur_val = fld.get("raw_value") if fld.get("raw_value") is not None else ""
                norm_val = fld.get("normalized_value")
                mstatus = str(fld.get("mapping_status") or "")
                rows.append([
                    doc_id,
                    doc_name,
                    status,
                    pno,
                    doc_type,
                    sname,
                    lbl,
                    str(cur_val),
                    "" if norm_val is None else str(norm_val),
                    raw_val,
                    mstatus,
                ])
    return rows


def _collect_table_blocks(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for res in results:
        doc_name = res.get("filename") or res.get("file_id") or ""
        doc_id = res.get("file_id") or ""
        active = _active_doc(res)
        for p_idx, page in enumerate(_doc_pages(active), start=1):
            pno = int(page.get("source_page") or p_idx)
            for t_idx, tbl in enumerate(page.get("tables") or [], start=1):
                raw_hdrs = tbl.get("headers") if tbl.get("headers") is not None else tbl.get("columns")
                headers = [str(h or "") for h in (raw_hdrs or [])]
                trows = []
                for r in tbl.get("rows") or []:
                    if isinstance(r, dict):
                        if not headers:
                            headers = [str(k) for k in r.keys()]
                        trows.append([str(r.get(h, "") or "") for h in headers])
                    elif isinstance(r, list):
                        trows.append([str(c if c is not None else "") for c in r])
                blocks.append(
                    {
                        "doc_id": doc_id,
                        "doc_name": doc_name,
                        "page": int(tbl.get("source_page") or pno),
                        "table_name": str(tbl.get("table_name") or tbl.get("title") or f"Table {t_idx}"),
                        "headers": headers,
                        "rows": trows,
                    }
                )
    return blocks


def export_results_csv(results: list[dict[str, Any]]) -> str:
    """Export extracted/corrected fields and preserved tables into a readable CSV."""
    buf = io.StringIO()
    w = csv.writer(buf)

    w.writerow([
        "Document ID", "Document Name", "Status", "Page", "Document Type",
        "Section", "Field Label", "Value", "Normalized Annotation", "Original Raw OCR", "Field Status",
    ])
    for r in _collect_field_rows(results):
        w.writerow(r)

    table_blocks = _collect_table_blocks(results)
    if table_blocks:
        w.writerow([])
        w.writerow(["=== EXTRACTED TABLES ==="])
        for blk in table_blocks:
            w.writerow([])
            w.writerow([f"Document: {blk['doc_name']}", f"Page: {blk['page']}", f"Table: {blk['table_name']}"])
            if blk["headers"]:
                w.writerow(blk["headers"])
            for trow in blk["rows"]:
                w.writerow(trow)

    return buf.getvalue()


def _col_letter(idx_1based: int) -> str:
    out = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sanitize_xml_text(val: Any) -> str:
    s = str(val if val is not None else "")
    # Strip invalid XML 1.0 control chars
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return escape(s)


def _build_worksheet_xml(rows: list[list[Any]]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        "<sheetData>",
    ]
    for r_idx, row in enumerate(rows, start=1):
        lines.append(f'<row r="{r_idx}">')
        for c_idx, val in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                lines.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                lines.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_sanitize_xml_text(val)}</t></is></c>')
        lines.append("</row>")
    lines.append("</sheetData></worksheet>")
    return "".join(lines)


def _safe_sheet_name(name: str, existing: set[str]) -> str:
    cleaned = re.sub(r"[\\/*?:\[\]]", "_", name).strip() or "Sheet"
    base = cleaned[:28]
    candidate = base
    n = 2
    while candidate in existing:
        suffix = f"_{n}"
        candidate = f"{base[: 31 - len(suffix)]}{suffix}"
        n += 1
    existing.add(candidate)
    return candidate


def export_results_xlsx(results: list[dict[str, Any]]) -> bytes:
    """Build a valid multi-sheet .xlsx OOXML workbook using Python stdlib only."""
    used_names: set[str] = set()
    sheets: list[tuple[str, list[list[Any]]]] = []

    field_headers = [
        "Document ID", "Document Name", "Status", "Page", "Document Type",
        "Section", "Field Label", "Value", "Normalized Annotation", "Original Raw OCR", "Field Status",
    ]
    field_rows = [field_headers] + _collect_field_rows(results)
    sheets.append((_safe_sheet_name("Extracted Fields", used_names), field_rows))

    # Preserve extracted tables in dedicated structured rows on a Tables sheet (and per-table headers)
    table_blocks = _collect_table_blocks(results)
    if table_blocks:
        tables_sheet_rows: list[list[Any]] = []
        for blk in table_blocks:
            if tables_sheet_rows:
                tables_sheet_rows.append([])
            tables_sheet_rows.append([
                f"Document: {blk['doc_name']} ({blk['doc_id']})",
                f"Page {blk['page']}",
                blk["table_name"],
            ])
            if blk["headers"]:
                tables_sheet_rows.append(blk["headers"])
            for trow in blk["rows"]:
                tables_sheet_rows.append(trow)
        sheets.append((_safe_sheet_name("Extracted Tables", used_names), tables_sheet_rows))

    # Raw OCR text summary sheet
    raw_rows: list[list[Any]] = [["Document ID", "Document Name", "Page", "Verbatim Raw OCR Text"]]
    for res in results:
        raw_doc = res.get("extracted") or {}
        doc_name = res.get("filename") or res.get("file_id") or ""
        doc_id = res.get("file_id") or ""
        for p_idx, page in enumerate(_doc_pages(raw_doc), start=1):
            pno = int(page.get("source_page") or p_idx)
            raw_txt = str((page.get("raw_ocr") or {}).get("raw_text") or page.get("raw_ocr_text") or "")
            raw_rows.append([doc_id, doc_name, pno, raw_txt])
    sheets.append((_safe_sheet_name("Raw OCR Text", used_names), raw_rows))

    content_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(sheets) + 1)
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{content_overrides}</Types>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    sheet_elems = "".join(
        f'<sheet name="{escape(sname)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (sname, _) in enumerate(sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheet_elems}</sheets></workbook>"
    )
    wb_rels = "".join(
        f'<Relationship Id="rId{i}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets) + 1)
    )
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels}</Relationships>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        for i, (_, srows) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", _build_worksheet_xml(srows))
    return out.getvalue()
