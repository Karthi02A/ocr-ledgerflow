from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from engine.llm_client import generate_vision_completion

CACHE_DIR = Path("data") / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def detect_layout_regions(bgr: np.ndarray) -> dict[str, Any]:
    """Detect table grids, cells, and major horizontal document regions using OpenCV."""
    t0 = time.perf_counter()
    h, w = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    inv = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 15, 10
    )

    # Detect horizontal & vertical lines
    h_len = max(25, w // 28)
    v_len = max(25, h // 28)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len))

    h_lines = cv2.dilate(cv2.erode(inv, h_kernel, iterations=1), h_kernel, iterations=1)
    v_lines = cv2.dilate(cv2.erode(inv, v_kernel, iterations=1), v_kernel, iterations=1)
    grid = cv2.add(h_lines, v_lines)

    contours, hierarchy = cv2.findContours(grid, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    cells: list[list[int]] = []
    tables: list[list[int]] = []

    if hierarchy is not None and len(contours) > 0:
        for cnt in contours:
            x, y, cw, ch = cv2.boundingRect(cnt)
            area = cw * ch
            if area < 400:
                continue
            # Large bounding box covering substantial width -> candidate table/section box
            if cw > w * 0.45 and ch > 60 and area < (w * h * 0.92):
                tables.append([int(x), int(y), int(x + cw), int(y + ch)])
            elif 25 <= cw <= w * 0.85 and 16 <= ch <= h * 0.35:
                cells.append([int(x), int(y), int(x + cw), int(y + ch)])

    # Deduplicate & sort cells in reading order (top-to-bottom, left-to-right)
    cells = _dedupe_boxes(cells)
    cells.sort(key=lambda b: (b[1] // 15, b[0]))
    tables = _dedupe_boxes(tables)
    tables.sort(key=lambda b: b[1])

    # Group cells into rows
    rows: list[list[list[int]]] = []
    for cell in cells:
        cy = (cell[1] + cell[3]) / 2.0
        placed = False
        for row in rows:
            ry = (row[0][1] + row[0][3]) / 2.0
            if abs(cy - ry) <= max(14, (row[0][3] - row[0][1]) * 0.6):
                row.append(cell)
                placed = True
                break
        if not placed:
            rows.append([cell])
    for row in rows:
        row.sort(key=lambda b: b[0])

    return {
        "page_width": w,
        "page_height": h,
        "tables": tables,
        "cells_count": len(cells),
        "rows": rows,
        "layout_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def _dedupe_boxes(boxes: list[list[int]], tol: int = 8) -> list[list[int]]:
    kept: list[list[int]] = []
    for b in boxes:
        if not any(
            abs(b[0] - k[0]) <= tol
            and abs(b[1] - k[1]) <= tol
            and abs(b[2] - k[2]) <= tol
            and abs(b[3] - k[3]) <= tol
            for k in kept
        ):
            kept.append(b)
    return kept


def _cache_key(image_bytes: bytes, provider: str, model_id: str) -> str:
    h = hashlib.sha256(image_bytes).hexdigest()[:16]
    slug = re.sub(r"[^a-z0-9]+", "_", f"{provider}_{model_id}".lower()).strip("_")
    return f"v2_generic_{h}_{slug}"


LAYOUT_OCR_SYSTEM = (
    "You are a precision generic document OCR and layout parser. "
    "You are processing ONLY this single document page in complete isolation — do NOT assume or carry over anything from any other page or file.\n"
    "Do NOT assume this document is an invoice or voucher — discover its structure and fields dynamically.\n"
    "CRITICAL RULES (no hardcoded schema):\n"
    "1. Extract EVERY SINGLE visible printed and handwritten field, label-value pair, date, amount, name, signature, initial, rubber stamp, checkbox, note, and table on this page. Do NOT stop early or omit fields.\n"
    "   - For checkboxes/ticks, record '[checked]' or '[unchecked]' (plus any option text).\n"
    "   - For signatures or initials, transcribe initials/names if legible or record '[signature present]' if handwritten signature is present.\n"
    "   - For stamps/seals, transcribe all legible stamp text.\n"
    "2. Identify distinct document sections on the page dynamically (e.g. header, metadata, checklist grid, line items, summary, declaration, signatures, handwritten notes).\n"
    "3. STRICT VALUE MATCHING, BLANK & UNCLEAR HANDLING:\n"
    "   - Match each label ONLY to its own value in the same cell or directly adjacent value position.\n"
    "   - If a field is visibly blank/empty, preserve raw_value: \"\" and uncertain: false. NEVER pair two adjacent empty-box labels together and NEVER pull a value from a neighbouring column.\n"
    "   - If a field has handwriting/text that is unreadable or ambiguous, NEVER silently omit it: retain its label, put your best reading or 'unclear' in raw_value, and set uncertain: true.\n"
    "   - If a label repeats (such as 'Amount' or 'Approved By' in multiple rows), keep every occurrence as a separate field entry in its section/row.\n"
    "4. Extract all multi-row tables with exact column headers and every row and cell in their original order.\n"
    "5. Include the complete verbatim text of the page in `raw_text`.\n"
    "Return ONLY valid JSON."
)

LAYOUT_OCR_USER = """Transcribe and structure the layout of this document page into JSON with this exact format:
{
  "document_type": "",
  "sections": [
    {
      "section_name": "",
      "fields": [
        {
          "label": "",
          "raw_value": "",
          "uncertain": false
        }
      ]
    }
  ],
  "tables": [
    {
      "table_name": "",
      "headers": [],
      "rows": []
    }
  ],
  "raw_text": ""
}"""


def _parse_json_lenient(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            pass
    return {"document_type": "Unknown", "sections": [], "tables": [], "raw_text": raw_text.strip()}


_RAPIDOCR_ENGINE = None


def _get_rapidocr():
    global _RAPIDOCR_ENGINE
    if _RAPIDOCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as exc:
            raise RuntimeError(
                "rapidocr-onnxruntime is not installed (onnxruntime does not yet provide Python 3.15 wheels). "
                "Use Python 3.11/3.12 for rapidocr, or set MODEL_PROVIDER=ollama / openrouter in .env."
            ) from exc
        _RAPIDOCR_ENGINE = RapidOCR()
    return _RAPIDOCR_ENGINE


def _run_rapidocr_blocks(jpeg_bytes: bytes) -> tuple[list[dict[str, Any]], str]:
    """Run RapidOCR locally on CPU and return bounding-box blocks + raw_text."""
    arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    ocr = _get_rapidocr()
    res, _ = ocr(img)
    blocks: list[dict[str, Any]] = []
    lines: list[str] = []
    if res:
        for item in res:
            poly, text, conf = item[0], str(item[1]).strip(), float(item[2])
            if not text:
                continue
            xs = [int(p[0]) for p in poly]
            ys = [int(p[1]) for p in poly]
            bbox = [min(xs), min(ys), max(xs), max(ys)]
            blocks.append({"text": text, "bbox": bbox, "confidence": round(conf, 4)})
            lines.append(text)
    return blocks, "\n".join(lines)


async def extract_layout_ocr(
    jpeg_bytes: bytes,
    layout_info: dict[str, Any],
    provider: str,
    model_id: str,
    ollama_base_url: str = "http://localhost:11434",
    api_key: str = "",
    custom_base_url: str = "",
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run provider-independent OCR/layout extraction with disk caching."""
    ckey = _cache_key(jpeg_bytes, provider, model_id)
    cpath = CACHE_DIR / f"{ckey}.json"
    if use_cache and cpath.exists():
        cached = json.loads(cpath.read_text(encoding="utf-8"))
        cached["from_cache"] = True
        return cached

    t0 = time.perf_counter()
    layout_hint = (
        f"\nDetected layout hints: {layout_info.get('cells_count', 0)} bordered cells across "
        f"{len(layout_info.get('rows', []))} rows. Respect cell boundaries and leave empty cells as \"\"."
    )
    user_prompt = LAYOUT_OCR_USER + layout_hint

    raw_response = ""
    in_tok = 0
    out_tok = 0
    has_spatial = False
    blocks: list[dict[str, Any]] = []

    if provider == "rapidocr":
        blocks, raw_txt = _run_rapidocr_blocks(jpeg_bytes)
        has_spatial = True
        parsed = {"document_type": "Auto-Detected (Spatial OCR)", "sections": [], "tables": [], "raw_text": raw_txt}
        raw_response = json.dumps({"blocks_count": len(blocks), "raw_text": raw_txt})

    elif provider == "demo":
        parsed = {
            "document_type": "Generic Sample Document",
            "sections": [
                {
                    "section_name": "Document Fields",
                    "fields": [
                        {"label": "Order No. & Date", "raw_value": "", "uncertain": False},
                        {"label": "Amount", "raw_value": "600", "uncertain": False},
                        {"label": "Entry Date", "raw_value": "10.09.25", "uncertain": False},
                        {"label": "Amount", "raw_value": "708/-", "uncertain": False},
                        {"label": "Verified Checkbox", "raw_value": "[checked]", "uncertain": False},
                        {"label": "Approver Initials", "raw_value": "unclear", "uncertain": True},
                    ],
                }
            ],
            "tables": [
                {
                    "table_name": "Extracted Table",
                    "headers": ["Sl", "Description", "Quantity", "Amount"],
                    "rows": [["1", "Sample Line Item", "1", "600.00"]],
                }
            ],
            "raw_text": "Demo generic OCR output.",
        }
        raw_response = json.dumps(parsed)
        in_tok, out_tok = 400, 120
    elif provider in ("ollama", "openrouter", "custom", "gemini"):
        raw_response, in_tok, out_tok = await generate_vision_completion(
            provider=provider,
            model_id=model_id,
            page_jpegs=[jpeg_bytes],
            system_prompt=LAYOUT_OCR_SYSTEM,
            user_prompt=user_prompt,
            ollama_base_url=ollama_base_url,
            api_key=api_key,
            custom_base_url=custom_base_url,
            temperature=0.0,
            max_tokens=8192,
            timeout=180.0,
            openrouter_title="Voucher OCR Lab",
        )
        parsed = _parse_json_lenient(raw_response)
    else:
        raise ValueError(f"Unsupported provider: {provider}")

    result = {
        "provider": provider,
        "model_id": model_id if provider != "rapidocr" else "rapidocr-onnxruntime",
        "has_spatial_boxes": has_spatial,
        "blocks": blocks,
        "ocr_ms": round((time.perf_counter() - t0) * 1000, 1),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "from_cache": False,
        "parsed": parsed,
        "raw_response": raw_response,
    }
    if use_cache:
        cpath.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
