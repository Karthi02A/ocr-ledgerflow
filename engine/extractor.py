from __future__ import annotations

import base64
import io
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps

from engine.llm_client import (
    call_gemini_images,
    call_ollama_images,
    call_openai_compat_images,
    call_openai_compat_text,
    clean_api_key,
)
from engine.models import get_preset
from engine.prompts import SYSTEM_PROMPT, TEXT_TO_JSON_PROMPT, USER_PROMPT
from engine.schemas import ExtractionRequestConfig, ExtractionResult, VoucherData


def preprocess_image_to_base64(image_bytes: bytes, max_dim: int = 2000) -> tuple[str, str]:
    """Auto-orient, resize if huge, and return (base64_str, mime_type)."""
    jpeg_bytes = _preprocess_image_to_jpeg(image_bytes, max_dim=max_dim)
    return base64.b64encode(jpeg_bytes).decode("utf-8"), "image/jpeg"


def _preprocess_image_to_jpeg(image_bytes: bytes, max_dim: int = 2000) -> bytes:
    """Auto-orient, resize if huge, and return JPEG bytes."""
    img = Image.open(io.BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def parse_json_response(raw_text: str) -> VoucherData:
    """Extract JSON object from model output, tolerating markdown fences."""
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]

    data = json.loads(cleaned)
    return VoucherData.model_validate(data)


def _compute_cost(input_tokens: int, output_tokens: int, in_rate: float, out_rate: float) -> float:
    return round((input_tokens / 1_000_000) * in_rate + (output_tokens / 1_000_000) * out_rate, 6)


def _run_demo_extraction(voucher_id: str) -> tuple[str, int, int]:
    """Return a realistic mock response for testing without an API key."""
    sample_gt_path = Path("sample_vouchers") / "sample_voucher_gt.json"
    if sample_gt_path.exists() and voucher_id.startswith("sample"):
        data = json.loads(sample_gt_path.read_text(encoding="utf-8"))
    else:
        data = {
            "voucher_type": "Payment",
            "voucher_number": "PV-2026-0412",
            "date": "2026-12-08",
            "party_ledger": "Shree Ganesh Stationery & Traders",
            "account_ledger": "Petty Cash",
            "payment_mode": "Cash",
            "reference_number": "BILL-889",
            "line_items": [
                {
                    "particulars": "Printing & Stationery",
                    "quantity": 10,
                    "rate": 250.0,
                    "amount": 2500.0,
                    "dr_cr": "Dr",
                },
                {
                    "particulars": "Office Courier Charges",
                    "quantity": None,
                    "rate": None,
                    "amount": 450.0,
                    "dr_cr": "Dr",
                },
            ],
            "subtotal": 2950.0,
            "tax_amount": 0.0,
            "total_amount": 2950.0,
            "amount_in_words": "Rupees Two Thousand Nine Hundred Fifty Only",
            "narration": "Cash paid for office stationery and courier",
            "approved_by": "R. Sharma",
            "uncertain_fields": [],
        }
    raw = json.dumps(data, indent=2)
    return raw, 850, 240


async def extract_voucher(
    image_bytes: bytes,
    voucher_id: str,
    config: ExtractionRequestConfig,
) -> ExtractionResult:
    preset = get_preset(config.model_preset_id)
    model_id = config.custom_model_id.strip() if config.custom_model_id else preset.model_id
    run_id = str(uuid.uuid4())[:8]
    now_iso = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()

    raw_response = ""
    in_tokens = 0
    out_tokens = 0

    try:
        jpeg_bytes = _preprocess_image_to_jpeg(image_bytes)

        if preset.provider == "demo":
            raw_response, in_tokens, out_tokens = _run_demo_extraction(voucher_id)

        elif preset.provider == "openrouter":
            api_key = clean_api_key(config.api_key or os.getenv("OPENROUTER_API_KEY", ""))
            if not api_key:
                raise ValueError(
                    "Missing OPENROUTER_API_KEY. Add it in .env or enter it in the UI API Settings."
                )
            or_headers = {
                "HTTP-Referer": "http://localhost:8000",
                "X-Title": "Voucher OCR Benchmark",
            }
            base_url = "https://openrouter.ai/api/v1"

            if preset.supports_vision:
                raw_response, in_tokens, out_tokens = await call_openai_compat_images(
                    base_url=base_url,
                    api_key=api_key,
                    model_id=model_id,
                    page_jpegs=[jpeg_bytes],
                    system_prompt=SYSTEM_PROMPT,
                    user_prompt=USER_PROMPT,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                    extra_headers=or_headers,
                )
            else:
                # Two-stage pipeline: Vision OCR -> DeepSeek / Text LLM structuring
                ocr_model = (config.two_stage_ocr_model or "qwen/qwen2.5-vl-7b-instruct").strip()
                ocr_text, ocr_in, ocr_out = await call_openai_compat_images(
                    base_url=base_url,
                    api_key=api_key,
                    model_id=ocr_model,
                    page_jpegs=[jpeg_bytes],
                    system_prompt="Transcribe all handwritten and printed text on this voucher verbatim, preserving layout and numbers.",
                    user_prompt="Read every word and number on this voucher image accurately.",
                    temperature=0.0,
                    max_tokens=1500,
                    extra_headers=or_headers,
                )
                raw_response, llm_in, llm_out = await call_openai_compat_text(
                    base_url=base_url,
                    api_key=api_key,
                    model_id=model_id,
                    prompt_text=TEXT_TO_JSON_PROMPT + ocr_text,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                    extra_headers=or_headers,
                )
                in_tokens = ocr_in + llm_in
                out_tokens = ocr_out + llm_out

        elif preset.provider == "ollama":
            base_url = (config.custom_base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")).strip()
            raw_response, in_tokens, out_tokens = await call_ollama_images(
                base_url=base_url,
                model_id=model_id,
                page_jpegs=[jpeg_bytes],
                system_prompt=SYSTEM_PROMPT,
                user_prompt=USER_PROMPT,
                temperature=config.temperature,
                timeout=180.0,
            )

        elif preset.provider == "gemini":
            api_key = clean_api_key(config.api_key or os.getenv("GEMINI_API_KEY", "") or os.getenv("API_KEY", ""))
            raw_response, in_tokens, out_tokens = await call_gemini_images(
                api_key=api_key,
                model_id=model_id,
                page_jpegs=[jpeg_bytes],
                system_prompt=SYSTEM_PROMPT,
                user_prompt=USER_PROMPT,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
            )

        elif preset.provider == "custom":
            base_url = (config.custom_base_url or os.getenv("CUSTOM_BASE_URL", "")).strip()
            api_key = clean_api_key(config.api_key or os.getenv("CUSTOM_API_KEY", ""))
            if not base_url:
                raise ValueError("Missing Custom Base URL (e.g. https://api.together.xyz/v1).")
            if not model_id:
                raise ValueError("Missing Custom Model ID.")
            raw_response, in_tokens, out_tokens = await call_openai_compat_images(
                base_url=base_url,
                api_key=api_key or "EMPTY",
                model_id=model_id,
                page_jpegs=[jpeg_bytes],
                system_prompt=SYSTEM_PROMPT,
                user_prompt=USER_PROMPT,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
            )
        else:
            raise ValueError(f"Unsupported provider: {preset.provider}")

        extracted = parse_json_response(raw_response)
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        cost = _compute_cost(
            in_tokens,
            out_tokens,
            preset.input_cost_per_1m,
            preset.output_cost_per_1m,
        )

        return ExtractionResult(
            run_id=run_id,
            voucher_id=voucher_id,
            model_id=model_id,
            model_name=preset.name,
            provider=preset.provider,
            extracted=extracted,
            raw_response=raw_response,
            error=None,
            latency_ms=latency_ms,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            estimated_cost_usd=cost,
            created_at=now_iso,
        )

    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return ExtractionResult(
            run_id=run_id,
            voucher_id=voucher_id,
            model_id=model_id,
            model_name=preset.name,
            provider=preset.provider,
            extracted=None,
            raw_response=raw_response,
            error=str(exc),
            latency_ms=latency_ms,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            estimated_cost_usd=0.0,
            created_at=now_iso,
        )
