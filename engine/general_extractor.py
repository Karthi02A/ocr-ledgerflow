from __future__ import annotations

import difflib
import io
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import fitz  # PyMuPDF
from PIL import Image, ImageOps

from dotenv import load_dotenv
from engine.layout_ocr import detect_layout_regions, extract_layout_ocr
from engine.llm_client import (
    call_openai_compat_images,
    call_openai_compat_text,
    clean_api_key,
    generate_vision_completion,
)
from engine.mapper import map_spatial_blocks, map_structured_ocr
from engine.models import get_preset_with_config
from engine.normalizer import build_structured_document
from engine.preprocess import preprocess_page


def file_to_page_jpegs(file_bytes: bytes, filename: str, max_dim: int = 2000, max_pages: int = 0) -> list[bytes]:
    """Convert an uploaded image or PDF into a list of normalized JPEG page bytes.
    max_pages=0 renders all pages.
    """
    ext = Path(filename or "").suffix.lower()
    pages: list[bytes] = []

    if ext == ".pdf":
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        for idx, page in enumerate(doc):
            if max_pages > 0 and idx >= max_pages:
                break
            pix = page.get_pixmap(dpi=180)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            pages.append(_resize_and_encode_jpeg(img, max_dim=max_dim))
        doc.close()
        if not pages:
            raise ValueError("PDF has no pages.")
        return pages

    img = Image.open(io.BytesIO(file_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    return [_resize_and_encode_jpeg(img, max_dim=max_dim)]


def _resize_and_encode_jpeg(img: Image.Image, max_dim: int = 2000) -> bytes:
    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def build_prompts(keys: list[str], extra_instructions: str = "", doc_type: str = "auto") -> tuple[str, str]:
    clean_keys = [k.strip() for k in keys if k.strip()]
    extra = f"\nAdditional instructions: {extra_instructions.strip()}" if extra_instructions.strip() else ""

    if clean_keys:
        schema_example = {k: "" for k in clean_keys}
        schema_example["raw_text"] = ""
        schema_example["uncertain_keys"] = []
        system = (
            "You are an expert OCR and document extraction engine. "
            "Read handwritten text, scans, PDFs, and screenshots with maximum accuracy. "
            "Do NOT hallucinate. If a field is missing or illegible, set it to \"\" and list the key in uncertain_keys. "
            "Return ONLY valid JSON."
        )
        user = (
            "Extract the following keys from the provided image(s), plus include the full verbatim transcription in `raw_text`.\n"
            f"Keys to extract: {', '.join(clean_keys)}{extra}\n\n"
            "Return ONLY a JSON object with this exact structure:\n"
            f"{json.dumps(schema_example, indent=2)}"
        )
        return system, user

    # Pure model-driven extraction: no hardcoded keys or fields
    system = (
        "You are an expert accounting OCR and document understanding engine. "
        "Examine the provided document image(s) (which may be a handwritten voucher, printed invoice, "
        "material inward checklist, receipt, or multi-page scan). "
        "Do NOT use any fixed template and do NOT invent fields that are not present on the document. "
        "Your job:\n"
        "1. Identify the document / voucher type (e.g. Payment Voucher, Receipt, Tax Invoice, Material Inward Checklist, Journal, etc.) "
        "and put it in `document_type`.\n"
        "2. Automatically discover EVERY visible label, key, handwritten entry, stamp, checkbox, and table/line-item on the document "
        "and map each one accurately to its extracted value using clear snake_case keys.\n"
        "3. Preserve exact numbers, dates, GSTINs, account numbers, and handwritten notes.\n"
        "Return ONLY valid JSON."
    )
    user = (
        "Identify the voucher/document type and automatically extract and map all keys, values, and tables/line items "
        "from this document into a clean JSON object."
        f"{extra}\n\nReturn ONLY valid JSON."
    )
    return system, user


def parse_json_output(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    # Fallback if model returned plain text instead of JSON
    return {"raw_text": raw_text.strip()}


def score_against_expected(
    extracted: dict[str, Any],
    expected: dict[str, str],
) -> tuple[float, list[dict[str, Any]]]:
    """Compare extracted key values against user-supplied expected values."""
    if not expected:
        return 0.0, []

    rows = []
    for key, exp_val in expected.items():
        act_val = extracted.get(key, "")
        exp_norm = re.sub(r"\s+", " ", str(exp_val or "").strip().lower())
        act_norm = re.sub(r"\s+", " ", str(act_val or "").strip().lower())
        if not exp_norm and not act_norm:
            sim = 1.0
        elif not exp_norm or not act_norm:
            sim = 0.0
        else:
            sim = round(difflib.SequenceMatcher(None, exp_norm, act_norm).ratio(), 4)
        rows.append(
            {
                "key": key,
                "expected": exp_val,
                "actual": act_val,
                "score_pct": round(sim * 100, 1),
                "passed": sim >= 0.85,
            }
        )
    avg = round(sum(r["score_pct"] for r in rows) / len(rows), 1) if rows else 0.0
    return avg, rows


def get_env_model_config() -> dict[str, Any]:
    """Reload .env and return the active model configuration."""
    load_dotenv(override=True)
    provider = os.getenv("MODEL_PROVIDER", "ollama").strip().lower()
    model_id = os.getenv("MODEL_ID", "glm-ocr:latest").strip()
    ollama_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip()
    api_key = clean_api_key(
        os.getenv("API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("CUSTOM_API_KEY")
        or os.getenv("GEMINI_API_KEY")
    )
    custom_base_url = os.getenv("CUSTOM_BASE_URL", "").strip()
    fb_provider = os.getenv("FALLBACK_MODEL_PROVIDER", "").strip().lower()
    fb_model_id = os.getenv("FALLBACK_MODEL_ID", "").strip()
    fb_api_key = clean_api_key(
        os.getenv("FALLBACK_API_KEY")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("CUSTOM_API_KEY")
    )
    fb_base_url = os.getenv("FALLBACK_CUSTOM_BASE_URL", "").strip() or custom_base_url
    return {
        "provider": provider,
        "model_id": model_id,
        "ollama_base_url": ollama_url,
        "api_key": api_key,
        "custom_base_url": custom_base_url,
        "batch_concurrency": max(1, int(os.getenv("BATCH_CONCURRENCY", "1"))),
        "enable_fallback": os.getenv("ENABLE_AI_FALLBACK", "true").strip().lower() not in ("0", "false", "no", "off"),
        "fallback_provider": fb_provider,
        "fallback_model_id": fb_model_id,
        "fallback_api_key": fb_api_key,
        "fallback_custom_base_url": fb_base_url,
    }


async def _run_staged_pages(
    *,
    page_jpegs: list[bytes],
    file_id: str,
    provider: str,
    model_id: str,
    ollama_base_url: str,
    api_key: str,
    custom_base_url: str,
    use_cache: bool,
) -> dict[str, Any]:
    """Run one bounded staged OCR -> Layout -> Mapping -> Normalization -> Accounting pass."""
    t0 = time.perf_counter()
    total_in_tok = 0
    total_out_tok = 0
    raw_responses: list[str] = []
    page_docs: list[dict[str, Any]] = []
    stage_timings = {"preprocess_ms": 0.0, "layout_ms": 0.0, "ocr_ms": 0.0, "map_ms": 0.0}
    any_from_cache = False

    try:
        for p_idx, raw_jpg in enumerate(page_jpegs):
            prep = preprocess_page(raw_jpg)
            stage_timings["preprocess_ms"] = round(stage_timings["preprocess_ms"] + prep["preprocess_ms"], 1)

            layout = detect_layout_regions(prep["bgr"])
            stage_timings["layout_ms"] = round(stage_timings["layout_ms"] + layout["layout_ms"], 1)

            ocr_res = await extract_layout_ocr(
                jpeg_bytes=prep["jpeg_bytes"],
                layout_info=layout,
                provider=provider,
                model_id=model_id,
                ollama_base_url=ollama_base_url,
                api_key=api_key,
                custom_base_url=custom_base_url,
                use_cache=use_cache,
            )
            stage_timings["ocr_ms"] = round(stage_timings["ocr_ms"] + ocr_res["ocr_ms"], 1)
            total_in_tok += ocr_res["input_tokens"]
            total_out_tok += ocr_res["output_tokens"]
            any_from_cache = any_from_cache or ocr_res["from_cache"]
            raw_responses.append(ocr_res["raw_response"])

            t_map = time.perf_counter()
            if ocr_res.get("has_spatial_boxes"):
                sections, tables = map_spatial_blocks(ocr_res.get("blocks", []), layout)
                doc_type_det = "Auto-Detected (Spatial OCR)"
            else:
                doc_type_det, sections, tables = map_structured_ocr(ocr_res["parsed"])

            structured = build_structured_document(
                document_id=file_id,
                source_page=p_idx + 1,
                document_type=doc_type_det,
                sections=sections,
                tables=tables,
                raw_ocr={
                    "raw_text": ocr_res["parsed"].get("raw_text", ""),
                    "skew_angle": prep["skew_angle"],
                    "layout_cells": layout["cells_count"],
                    "layout_rows": len(layout["rows"]),
                    "from_cache": ocr_res["from_cache"],
                },
            )
            stage_timings["map_ms"] = round(stage_timings["map_ms"] + (time.perf_counter() - t_map) * 1000, 1)
            page_docs.append(structured)

        final_doc = page_docs[0] if len(page_docs) == 1 else {
            "document_id": file_id,
            "document_type": page_docs[0].get("document_type", "Multi-Page Document"),
            "page_count": len(page_docs),
            "pages": page_docs,
            "review_required": any(p.get("review_required") for p in page_docs),
        }
        return {
            "provider": provider,
            "model_id": model_id,
            "extracted": final_doc,
            "stage_timings_ms": stage_timings,
            "from_cache": any_from_cache,
            "raw_response": "\n---\n".join(raw_responses),
            "error": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "input_tokens": total_in_tok,
            "output_tokens": total_out_tok,
        }
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else f"{type(exc).__name__} (request timed out or connection closed)"
        return {
            "provider": provider,
            "model_id": model_id,
            "extracted": None,
            "stage_timings_ms": stage_timings,
            "from_cache": any_from_cache,
            "raw_response": "\n---\n".join(raw_responses),
            "error": err_msg,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "input_tokens": total_in_tok,
            "output_tokens": total_out_tok,
        }


def _count_structured_items(doc: Optional[dict[str, Any]]) -> int:
    if not doc or not isinstance(doc, dict):
        return 0
    pages = doc.get("pages") if isinstance(doc.get("pages"), list) else [doc]
    total = 0
    for p in pages:
        total += len(p.get("fields") or [])
        for t in p.get("tables") or []:
            total += len(t.get("rows") or [])
    return total


def _has_any_raw_text(doc: Optional[dict[str, Any]]) -> bool:
    if not doc or not isinstance(doc, dict):
        return False
    pages = doc.get("pages") if isinstance(doc.get("pages"), list) else [doc]
    return any(bool(((p.get("raw_ocr") or {}).get("raw_text") or "").strip()) for p in pages)


async def run_env_extraction(
    page_jpegs: list[bytes],
    file_id: str,
    keys: list[str],
    extra_instructions: str = "",
    expected_values: Optional[dict[str, str]] = None,
    doc_type: str = "auto",
    use_cache: bool = True,
    model_override: Optional[dict[str, Any]] = None,
    fallback_override: Optional[dict[str, Any]] = None,
    enable_fallback: Optional[bool] = None,
) -> dict[str, Any]:
    """Run staged template-independent OCR -> Layout -> Mapping -> Normalization -> Accounting pipeline."""
    cfg = dict(get_env_model_config())
    if model_override:
        for k, v in model_override.items():
            if v is not None:
                cfg[k] = v
    provider = str(cfg["provider"]).strip().lower()
    model_id = str(cfg["model_id"]).strip()

    run_id = str(uuid.uuid4())[:8]
    t0 = time.perf_counter()

    try:
        # If user explicitly supplied custom keys, keep key-targeted extraction
        if keys and any(k.strip() for k in keys):
            system_prompt, user_prompt = build_prompts(keys, extra_instructions, doc_type="custom")
            if provider in ("ollama", "openrouter", "custom", "gemini"):
                raw_resp, in_tok, out_tok = await generate_vision_completion(
                    provider=provider,
                    model_id=model_id,
                    page_jpegs=page_jpegs,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    ollama_base_url=cfg["ollama_base_url"],
                    api_key=cfg["api_key"],
                    custom_base_url=cfg["custom_base_url"],
                    temperature=0.0,
                    max_tokens=2048,
                    timeout=120.0,
                    openrouter_title="OCR Lab",
                )
            else:
                raw_resp = json.dumps({k.strip(): f"[Sample {k.strip()}]" for k in keys if k.strip()})
                in_tok, out_tok = 400, 100

            extracted = parse_json_output(raw_resp)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            accuracy_pct, field_scores = score_against_expected(extracted, expected_values or {})
            return {
                "run_id": run_id,
                "file_id": file_id,
                "model_id": model_id,
                "provider": provider,
                "extracted": extracted,
                "raw_response": raw_resp,
                "error": None,
                "latency_ms": latency_ms,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "accuracy_pct": accuracy_pct if expected_values else None,
                "field_scores": field_scores,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }

        primary_res = await _run_staged_pages(
            page_jpegs=page_jpegs,
            file_id=file_id,
            provider=provider,
            model_id=model_id,
            ollama_base_url=cfg["ollama_base_url"],
            api_key=cfg["api_key"],
            custom_base_url=cfg["custom_base_url"],
            use_cache=use_cache,
        )

        # Resolve optional fallback config
        fb_provider = str((fallback_override or {}).get("provider") or cfg.get("fallback_provider") or "").strip().lower()
        fb_model_id = str((fallback_override or {}).get("model_id") or cfg.get("fallback_model_id") or "").strip()
        fb_api_key = clean_api_key((fallback_override or {}).get("api_key") or cfg.get("fallback_api_key") or "")
        fb_base_url = str((fallback_override or {}).get("custom_base_url") or cfg.get("fallback_custom_base_url") or "").strip()
        fb_ollama_url = str((fallback_override or {}).get("ollama_base_url") or cfg["ollama_base_url"]).strip()

        escalation_reasons: list[str] = []
        if primary_res["error"]:
            escalation_reasons.append(f"primary_error: {primary_res['error']}")
        elif _count_structured_items(primary_res["extracted"]) == 0:
            if _has_any_raw_text(primary_res["extracted"]):
                escalation_reasons.append("unstructured_fallback_only")
            else:
                escalation_reasons.append("empty_extraction")

        effective_enable_fallback = (
            bool(enable_fallback)
            if enable_fallback is not None
            else (True if fallback_override is not None else cfg.get("enable_fallback", True))
        )
        has_distinct_fallback = bool(
            effective_enable_fallback
            and fb_provider
            and fb_model_id
            and (fb_provider != provider or fb_model_id != model_id)
        )

        active = primary_res
        escalation_info: dict[str, Any] = {
            "triggered": False,
            "reasons": escalation_reasons,
            "selected_source": "primary",
            "primary_attempt": None,
            "fallback_attempt": None,
        }

        if escalation_reasons and has_distinct_fallback:
            fallback_res = await _run_staged_pages(
                page_jpegs=page_jpegs,
                file_id=file_id,
                provider=fb_provider,
                model_id=fb_model_id,
                ollama_base_url=fb_ollama_url,
                api_key=fb_api_key,
                custom_base_url=fb_base_url,
                use_cache=use_cache,
            )

            primary_items = _count_structured_items(primary_res.get("extracted"))
            fb_items = _count_structured_items(fallback_res.get("extracted"))
            use_fallback = (
                fallback_res["error"] is None
                and (primary_res["error"] is not None or fb_items > primary_items)
            )
            if use_fallback:
                active = fallback_res
                if isinstance(active.get("extracted"), dict):
                    active["extracted"]["review_required"] = True

            escalation_info = {
                "triggered": True,
                "reasons": escalation_reasons,
                "selected_source": "fallback" if use_fallback else "primary",
                "primary_attempt": primary_res,
                "fallback_attempt": fallback_res,
            }

        total_in = primary_res["input_tokens"] + (
            escalation_info["fallback_attempt"]["input_tokens"] if escalation_info["triggered"] else 0
        )
        total_out = primary_res["output_tokens"] + (
            escalation_info["fallback_attempt"]["output_tokens"] if escalation_info["triggered"] else 0
        )

        return {
            "run_id": run_id,
            "file_id": file_id,
            "model_id": active["model_id"],
            "provider": active["provider"],
            "extracted": active["extracted"],
            "escalation_info": escalation_info,
            "stage_timings_ms": active["stage_timings_ms"],
            "from_cache": active["from_cache"],
            "raw_response": active["raw_response"],
            "error": active["error"],
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "accuracy_pct": None,
            "field_scores": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else f"{type(exc).__name__} (request timed out or connection closed)"
        return {
            "run_id": run_id,
            "file_id": file_id,
            "model_id": model_id,
            "provider": provider,
            "extracted": None,
            "escalation_info": {"triggered": False, "reasons": [], "selected_source": "primary"},
            "stage_timings_ms": {"preprocess_ms": 0.0, "layout_ms": 0.0, "ocr_ms": 0.0, "map_ms": 0.0},
            "raw_response": "",
            "error": err_msg,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "input_tokens": 0,
            "output_tokens": 0,
            "accuracy_pct": 0.0 if expected_values else None,
            "field_scores": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }


async def run_general_extraction(
    page_jpegs: list[bytes],
    file_id: str,
    keys: list[str],
    model_preset_id: str,
    api_key: Optional[str] = None,
    custom_model_id: Optional[str] = None,
    custom_base_url: Optional[str] = None,
    two_stage_ocr_model: Optional[str] = None,
    extra_instructions: str = "",
    expected_values: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    preset, saved_base_url, saved_api_key = get_preset_with_config(model_preset_id)
    model_id = custom_model_id.strip() if custom_model_id else preset.model_id
    effective_base_url = (custom_base_url or saved_base_url or "").strip()
    effective_api_key = clean_api_key(api_key) or clean_api_key(saved_api_key)
    system_prompt, user_prompt = build_prompts(keys, extra_instructions)

    run_id = str(uuid.uuid4())[:8]
    t0 = time.perf_counter()
    raw_response = ""
    in_tok = 0
    out_tok = 0

    try:
        if preset.provider == "demo":
            demo_obj: dict[str, Any] = {k.strip(): f"[Sample {k.strip()}]" for k in keys if k.strip()}
            if expected_values:
                # Mirror expected values in demo mode so user can verify accuracy scoring works
                for k, v in expected_values.items():
                    if k in demo_obj:
                        demo_obj[k] = v
            demo_obj["raw_text"] = "Sample handwritten/scanned text output (Demo mode - add API key or Ollama for real OCR)."
            demo_obj["uncertain_keys"] = []
            raw_response = json.dumps(demo_obj, indent=2)
            in_tok, out_tok = 620, 140

        elif preset.provider == "openrouter":
            key = effective_api_key or clean_api_key(os.getenv("OPENROUTER_API_KEY", ""))
            if not key:
                raise ValueError("Missing OpenRouter API key. Enter it in API & Endpoint Settings or .env.")
            or_headers = {"HTTP-Referer": "http://localhost:8000", "X-Title": "OCR Model Tester"}
            base_url = "https://openrouter.ai/api/v1"

            if preset.supports_vision:
                raw_response, in_tok, out_tok = await call_openai_compat_images(
                    base_url,
                    key,
                    model_id,
                    page_jpegs,
                    system_prompt,
                    user_prompt,
                    extra_headers=or_headers,
                )
            else:
                ocr_model = (two_stage_ocr_model or "qwen/qwen2.5-vl-7b-instruct").strip()
                ocr_text, o_in, o_out = await call_openai_compat_images(
                    base_url,
                    key,
                    ocr_model,
                    page_jpegs,
                    "Transcribe all text, handwriting, numbers, and layout verbatim.",
                    "Read every word and number in these image(s) accurately.",
                    extra_headers=or_headers,
                )
                struct_prompt = f"{user_prompt}\n\nRAW OCR TEXT:\n{ocr_text}"
                raw_response, l_in, l_out = await call_openai_compat_text(
                    base_url, key, model_id, struct_prompt, extra_headers=or_headers
                )
                in_tok = o_in + l_in
                out_tok = o_out + l_out

        elif preset.provider == "ollama":
            base_url = (effective_base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")).strip()
            raw_response, in_tok, out_tok = await generate_vision_completion(
                provider="ollama",
                model_id=model_id,
                page_jpegs=page_jpegs,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                ollama_base_url=base_url,
            )

        elif preset.provider == "gemini":
            key = effective_api_key or clean_api_key(os.getenv("GEMINI_API_KEY", "") or os.getenv("API_KEY", ""))
            if not key:
                raise ValueError("Missing Gemini API key. Enter it in API & Endpoint Settings or .env.")
            raw_response, in_tok, out_tok = await generate_vision_completion(
                provider="gemini",
                model_id=model_id,
                page_jpegs=page_jpegs,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                api_key=key,
            )

        elif preset.provider == "custom":
            base_url = (effective_base_url or os.getenv("CUSTOM_BASE_URL", "")).strip()
            key = effective_api_key or clean_api_key(os.getenv("CUSTOM_API_KEY", ""))
            if not base_url or not model_id:
                raise ValueError("Custom Base URL and Custom Model ID are required.")
            if not key:
                raise ValueError("Missing API key for this custom model. Add it in + Add Any Model or API & Endpoint Settings.")
            raw_response, in_tok, out_tok = await call_openai_compat_images(
                base_url, key or "EMPTY", model_id, page_jpegs, system_prompt, user_prompt
            )

        extracted = parse_json_output(raw_response)
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        cost = round(
            (in_tok / 1_000_000) * preset.input_cost_per_1m + (out_tok / 1_000_000) * preset.output_cost_per_1m,
            6,
        )
        accuracy_pct, field_scores = score_against_expected(extracted, expected_values or {})

        return {
            "run_id": run_id,
            "file_id": file_id,
            "model_name": preset.name,
            "model_id": model_id,
            "provider": preset.provider,
            "extracted": extracted,
            "raw_response": raw_response,
            "error": None,
            "latency_ms": latency_ms,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "estimated_cost_usd": cost,
            "accuracy_pct": accuracy_pct if expected_values else None,
            "field_scores": field_scores,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else f"{type(exc).__name__} (request timed out or connection closed)"
        return {
            "run_id": run_id,
            "file_id": file_id,
            "model_name": preset.name,
            "model_id": model_id,
            "provider": preset.provider,
            "extracted": None,
            "raw_response": raw_response,
            "error": err_msg,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "estimated_cost_usd": 0.0,
            "accuracy_pct": 0.0 if expected_values else None,
            "field_scores": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
