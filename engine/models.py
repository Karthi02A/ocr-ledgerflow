from __future__ import annotations

import json
import re
from pathlib import Path
from engine.schemas import ModelPreset

CUSTOM_MODELS_FILE = Path("data") / "custom_models.json"

BUILTIN_PRESETS: list[ModelPreset] = [
    ModelPreset(
        id="demo-mock",
        name="Demo / Mock Extractor (No API Key Needed)",
        provider="demo",
        model_id="demo/mock-v1",
        supports_vision=True,
        input_cost_per_1m=0.0,
        output_cost_per_1m=0.0,
        notes="Simulates extraction so you can test the UI and scoring without an API key.",
    ),
    ModelPreset(
        id="openrouter-qwen3-vl-235b",
        name="Qwen3 VL 235B A22B Instruct (OpenRouter)",
        provider="openrouter",
        model_id="qwen/qwen3-vl-235b-a22b-instruct",
        supports_vision=True,
        input_cost_per_1m=0.20,
        output_cost_per_1m=0.80,
        notes="Flagship open-weight MoE vision model; top accuracy on messy handwriting, tables & dense scans.",
    ),
    ModelPreset(
        id="openrouter-qwen25-vl-72b",
        name="Qwen 2.5 VL 72B Instruct (OpenRouter)",
        provider="openrouter",
        model_id="qwen/qwen2.5-vl-72b-instruct",
        supports_vision=True,
        input_cost_per_1m=0.15,
        output_cost_per_1m=0.60,
        notes="Proven open-weight OCR/document model for handwriting, receipts & invoices.",
    ),
    ModelPreset(
        id="openrouter-qwen25-vl-7b",
        name="Qwen 2.5 VL 7B Instruct (OpenRouter)",
        provider="openrouter",
        model_id="qwen/qwen2.5-vl-7b-instruct",
        supports_vision=True,
        input_cost_per_1m=0.05,
        output_cost_per_1m=0.10,
        notes="Ultra-cheap open-weight vision model; great baseline to test cost vs accuracy.",
    ),
    ModelPreset(
        id="openrouter-llama32-90b-vision",
        name="Llama 3.2 90B Vision Instruct (OpenRouter)",
        provider="openrouter",
        model_id="meta-llama/llama-3.2-90b-vision-instruct",
        supports_vision=True,
        input_cost_per_1m=0.35,
        output_cost_per_1m=0.40,
        notes="Meta's large open-weight vision model; strong on printed + handwritten mixed forms.",
    ),
    ModelPreset(
        id="openrouter-gemma3-27b",
        name="Gemma 3 27B IT (OpenRouter)",
        provider="openrouter",
        model_id="google/gemma-3-27b-it",
        supports_vision=True,
        input_cost_per_1m=0.10,
        output_cost_per_1m=0.20,
        notes="Google open-weight multimodal model; fast and cost-efficient.",
    ),
    ModelPreset(
        id="openrouter-gemini-25-flash",
        name="Gemini 2.5 Flash (OpenRouter)",
        provider="openrouter",
        model_id="google/gemini-2.5-flash",
        supports_vision=True,
        input_cost_per_1m=0.15,
        output_cost_per_1m=0.60,
        notes="Commercial speed/accuracy benchmark to compare open-weight models against.",
    ),
    ModelPreset(
        id="openrouter-gemini-25-flash-lite",
        name="Gemini 2.5 Flash-Lite (OpenRouter)",
        provider="openrouter",
        model_id="google/gemini-2.5-flash-lite",
        supports_vision=True,
        input_cost_per_1m=0.10,
        output_cost_per_1m=0.40,
        notes="Cost-efficient Gemini Flash-Lite via OpenRouter.",
    ),
    ModelPreset(
        id="gemini-25-flash-lite",
        name="Gemini 2.5 Flash-Lite (Direct Google AI)",
        provider="gemini",
        model_id="gemini-2.5-flash-lite",
        supports_vision=True,
        input_cost_per_1m=0.10,
        output_cost_per_1m=0.40,
        notes="Primary low-cost Google Gemini API candidate (use Paid Tier for client data).",
    ),
    ModelPreset(
        id="gemini-38-flash",
        name="Gemini 3.8 Flash (Direct Google AI)",
        provider="gemini",
        model_id="gemini-3.8-flash",
        supports_vision=True,
        input_cost_per_1m=0.75,
        output_cost_per_1m=3.75,
        notes="High-accuracy Gemini Flash model (intro pricing through Dec 31, 2026; use Paid Tier).",
    ),
    ModelPreset(
        id="gemini-35-flash-lite",
        name="Gemini 3.5 Flash-Lite (Direct Google AI)",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        supports_vision=True,
        input_cost_per_1m=0.30,
        output_cost_per_1m=2.50,
        notes="Lightweight Gemini 3.x Flash-Lite option (use Paid Tier for client data).",
    ),
    ModelPreset(
        id="openrouter-gpt-41-mini",
        name="GPT-4.1 Mini (OpenRouter)",
        provider="openrouter",
        model_id="openai/gpt-4.1-mini",
        supports_vision=True,
        input_cost_per_1m=0.40,
        output_cost_per_1m=1.60,
        notes="Strong structured JSON and multi-table fallback model.",
    ),
    ModelPreset(
        id="openrouter-deepseek-v3-2stage",
        name="DeepSeek V3 (2-Stage: Vision OCR -> DeepSeek Structuring)",
        provider="openrouter",
        model_id="deepseek/deepseek-chat-v3-0324",
        supports_vision=False,
        input_cost_per_1m=0.27,
        output_cost_per_1m=1.10,
        notes="Stage 1 reads raw text with a vision model; Stage 2 uses DeepSeek V3 to structure & validate.",
    ),
    ModelPreset(
        id="ollama-qwen25vl",
        name="Ollama Local: qwen2.5vl:7b ($0 API Cost)",
        provider="ollama",
        model_id="qwen2.5vl:7b",
        supports_vision=True,
        input_cost_per_1m=0.0,
        output_cost_per_1m=0.0,
        notes="100% local via Ollama (`ollama pull qwen2.5vl:7b`). Zero API cost & full privacy.",
    ),
    ModelPreset(
        id="ollama-llama32-vision",
        name="Ollama Local: llama3.2-vision ($0 API Cost)",
        provider="ollama",
        model_id="llama3.2-vision",
        supports_vision=True,
        input_cost_per_1m=0.0,
        output_cost_per_1m=0.0,
        notes="100% local via Ollama (`ollama pull llama3.2-vision`).",
    ),
]


def _load_custom_models() -> list[dict]:
    if not CUSTOM_MODELS_FILE.exists():
        return []
    return json.loads(CUSTOM_MODELS_FILE.read_text(encoding="utf-8"))


def _save_custom_models(items: list[dict]) -> None:
    CUSTOM_MODELS_FILE.parent.mkdir(parents=True, exist_ok=True)
    CUSTOM_MODELS_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")


def list_all_presets() -> list[ModelPreset]:
    custom = [ModelPreset.model_validate(item) for item in _load_custom_models()]
    return BUILTIN_PRESETS + custom


def get_preset_with_config(preset_id: str) -> tuple[ModelPreset, str | None, str | None]:
    for item in _load_custom_models():
        if item["id"] == preset_id:
            return ModelPreset.model_validate(item), item.get("base_url"), item.get("api_key")
    for preset in BUILTIN_PRESETS:
        if preset.id == preset_id:
            return preset, None, None
    raise ValueError(f"Unknown model preset: {preset_id}")


def get_preset_with_base_url(preset_id: str) -> tuple[ModelPreset, str | None]:
    preset, base_url, _ = get_preset_with_config(preset_id)
    return preset, base_url


def get_preset(preset_id: str) -> ModelPreset:
    preset, _ = get_preset_with_base_url(preset_id)
    return preset


def add_custom_model(
    name: str,
    provider: str,
    model_id: str,
    base_url: str | None = None,
    api_key: str | None = None,
    supports_vision: bool = True,
    input_cost_per_1m: float = 0.0,
    output_cost_per_1m: float = 0.0,
    notes: str = "",
) -> dict:
    slug = re.sub(r"[^a-z0-9]+", "-", model_id.lower()).strip("-")[:32]
    pid = f"custom-{provider}-{slug}"
    items = [m for m in _load_custom_models() if m["id"] != pid]
    entry = {
        "id": pid,
        "name": name.strip() or model_id.strip(),
        "provider": provider,
        "model_id": model_id.strip(),
        "base_url": (base_url or "").strip() or None,
        "api_key": (api_key or "").strip() or None,
        "supports_vision": supports_vision,
        "input_cost_per_1m": float(input_cost_per_1m),
        "output_cost_per_1m": float(output_cost_per_1m),
        "notes": notes.strip() or f"User-added {provider} model ({model_id.strip()})",
        "is_custom": True,
    }
    items.append(entry)
    _save_custom_models(items)
    return entry


def delete_custom_model(preset_id: str) -> bool:
    items = _load_custom_models()
    filtered = [m for m in items if m["id"] != preset_id]
    if len(filtered) == len(items):
        return False
    _save_custom_models(filtered)
    return True
