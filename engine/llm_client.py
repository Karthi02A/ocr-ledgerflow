from __future__ import annotations

import asyncio
import base64
import os
import random
import re
from typing import Any, Optional

import httpx

_RETRYABLE_STATUS_CODES = {429, 502, 503, 504}


async def _post_json_with_retry(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    payload: dict[str, Any],
    timeout: float,
    error_prefix: str = "API error",
    max_retries: int = 2,
    base_delay: float = 1.5,
) -> dict[str, Any]:
    """POST JSON with bounded exponential backoff on transient 429/5xx or transport errors."""
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                retry_after = resp.headers.get("Retry-After")
                try:
                    delay = min(10.0, max(0.5, float(retry_after))) if retry_after else base_delay * (2**attempt)
                except ValueError:
                    delay = base_delay * (2**attempt)
                await asyncio.sleep(delay + random.uniform(0.0, 0.4))
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"{error_prefix} {resp.status_code}: {resp.text[:500]}")
            return resp.json()
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt < max_retries:
                await asyncio.sleep(base_delay * (2**attempt) + random.uniform(0.0, 0.4))
                continue
            raise RuntimeError(f"{error_prefix} transport error: {exc}") from exc
    raise RuntimeError(f"{error_prefix} failed after retries: {last_exc}")


def clean_api_key(raw_key: Optional[str]) -> str:
    """Strip whitespace and optional 'Bearer ' prefix from an API key."""
    key = (raw_key or "").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return key


async def call_openai_compat_images(
    base_url: str,
    api_key: str,
    model_id: str,
    page_jpegs: list[bytes],
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 2048,
    timeout: float = 120.0,
    extra_headers: Optional[dict[str, str]] = None,
) -> tuple[str, int, int]:
    """Call an OpenAI-compatible /chat/completions endpoint with one or more JPEG images."""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {clean_api_key(api_key) or 'EMPTY'}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
    for jpg in page_jpegs:
        b64 = base64.b64encode(jpg).decode("utf-8")
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    payload = {
        "model": model_id,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content_parts},
        ],
    }

    body = await _post_json_with_retry(
        url,
        headers=headers,
        payload=payload,
        timeout=timeout,
        error_prefix="API error",
    )

    text = body["choices"][0]["message"]["content"]
    usage = body.get("usage", {})
    return text, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


async def call_openai_compat_text(
    base_url: str,
    api_key: str,
    model_id: str,
    prompt_text: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 2048,
    timeout: float = 120.0,
    extra_headers: Optional[dict[str, str]] = None,
) -> tuple[str, int, int]:
    """Call an OpenAI-compatible /chat/completions endpoint with text only."""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {clean_api_key(api_key) or 'EMPTY'}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    payload = {
        "model": model_id,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt_text}],
    }

    body = await _post_json_with_retry(
        url,
        headers=headers,
        payload=payload,
        timeout=timeout,
        error_prefix="API error",
    )

    text = body["choices"][0]["message"]["content"]
    usage = body.get("usage", {})
    return text, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


async def call_ollama_images(
    base_url: str,
    model_id: str,
    page_jpegs: list[bytes],
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.0,
    num_ctx: Optional[int] = None,
    timeout: float = 600.0,
) -> tuple[str, int, int]:
    """Call Ollama /api/chat with one or more JPEG images."""
    url = base_url.rstrip("/") + "/api/chat"
    images_b64 = [base64.b64encode(j).decode("utf-8") for j in page_jpegs]
    ctx = num_ctx if num_ctx is not None else int(os.getenv("OLLAMA_NUM_CTX", "16384"))
    payload = {
        "model": model_id,
        "stream": False,
        "options": {"temperature": temperature, "num_ctx": ctx},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt, "images": images_b64},
        ],
    }

    body = await _post_json_with_retry(
        url,
        headers=None,
        payload=payload,
        timeout=timeout,
        error_prefix="Ollama error",
        max_retries=1,
    )

    return (
        body.get("message", {}).get("content", ""),
        int(body.get("prompt_eval_count", 0)),
        int(body.get("eval_count", 0)),
    )


async def call_gemini_images(
    api_key: str,
    model_id: str,
    page_jpegs: list[bytes],
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 8192,
    timeout: float = 120.0,
    response_mime_type: str = "application/json",
    thinking_level: Optional[str] = "low",
    base_url: str = "https://generativelanguage.googleapis.com/v1beta",
) -> tuple[str, int, int]:
    """Call Google Gemini REST API generateContent with inline JPEG images."""
    key = clean_api_key(api_key)
    if not key:
        raise ValueError("Missing API key for gemini provider.")

    clean_model = model_id.removeprefix("models/").strip()
    url = f"{base_url.rstrip('/')}/models/{clean_model}:generateContent"
    headers = {
        "x-goog-api-key": key,
        "Content-Type": "application/json",
    }

    parts: list[dict[str, Any]] = [{"text": user_prompt}]
    for jpg in page_jpegs:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(jpg).decode("utf-8"),
                }
            }
        )

    gen_cfg: dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
        "responseMimeType": response_mime_type,
    }
    if thinking_level:
        if re.search(r"gemini-(?:3|4)", clean_model):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
        elif "gemini-2.5" in clean_model:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

    payload: dict[str, Any] = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"parts": parts}],
        "generationConfig": gen_cfg,
    }

    body = await _post_json_with_retry(
        url,
        headers=headers,
        payload=payload,
        timeout=timeout,
        error_prefix="Gemini API error",
    )

    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini API returned no candidates: {str(body)[:300]}")
    res_parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in res_parts if isinstance(p, dict))
    usage = body.get("usageMetadata", {})
    return (
        text,
        int(usage.get("promptTokenCount", 0)),
        int(usage.get("candidatesTokenCount", 0)),
    )


async def generate_vision_completion(
    *,
    provider: str,
    model_id: str,
    page_jpegs: list[bytes],
    system_prompt: str,
    user_prompt: str,
    ollama_base_url: str = "http://localhost:11434",
    api_key: str = "",
    custom_base_url: str = "",
    temperature: float = 0.0,
    max_tokens: int = 3000,
    timeout: float = 180.0,
    openrouter_title: str = "Voucher OCR Lab",
) -> tuple[str, int, int]:
    """Provider-agnostic vision completion router."""
    prov = (provider or "").strip().lower()

    if prov == "ollama":
        return await call_ollama_images(
            ollama_base_url or "http://localhost:11434",
            model_id,
            page_jpegs,
            system_prompt,
            user_prompt,
            temperature=temperature,
            timeout=max(timeout, 600.0),
        )

    if prov == "openrouter":
        key = clean_api_key(api_key)
        if not key:
            raise ValueError("Missing API_KEY for openrouter.")
        or_headers = {"HTTP-Referer": "http://localhost:8000", "X-Title": openrouter_title}
        return await call_openai_compat_images(
            "https://openrouter.ai/api/v1",
            key,
            model_id,
            page_jpegs,
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            extra_headers=or_headers,
        )

    if prov == "custom":
        base = (custom_base_url or "").strip()
        if not base or not model_id:
            raise ValueError("Custom Base URL and Model ID are required for custom provider.")
        return await call_openai_compat_images(
            base,
            api_key,
            model_id,
            page_jpegs,
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        )

    if prov == "gemini":
        return await call_gemini_images(
            api_key,
            model_id,
            page_jpegs,
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max(max_tokens, 8192),
            timeout=timeout,
        )

    raise ValueError(f"Unsupported provider: {provider}")
