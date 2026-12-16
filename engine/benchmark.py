from __future__ import annotations

import argparse
import asyncio
import csv
import difflib
import io
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

from engine.general_extractor import file_to_page_jpegs, run_env_extraction
from engine.llm_client import clean_api_key
from engine.models import list_all_presets
from engine.normalizer import normalize_amount_str, normalize_date_str, to_snake_case

BENCHMARKS_DIR = Path("data") / "benchmarks"


def _flatten_extracted_pages(extracted: Optional[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Collect fields, tables, and merged key_value_summary across 1 or N pages."""
    if not extracted or not isinstance(extracted, dict):
        return [], [], {}

    pages = extracted.get("pages")
    if isinstance(pages, list) and pages:
        all_fields: list[dict[str, Any]] = []
        all_tables: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        for p in pages:
            all_fields.extend(p.get("fields") or [])
            all_tables.extend(p.get("tables") or [])
            for k, v in (p.get("key_value_summary") or {}).items():
                if k not in summary or summary[k] in ("", None):
                    summary[k] = v
        return all_fields, all_tables, summary

    return (
        list(extracted.get("fields") or []),
        list(extracted.get("tables") or []),
        dict(extracted.get("key_value_summary") or {}),
    )


def _lookup_field_values(
    key_spec: str,
    fields: list[dict[str, Any]],
    summary: dict[str, Any],
    tables: Optional[list[dict[str, Any]]] = None,
) -> list[Any]:
    """Find matching extracted values across summary, fields, and table header columns."""
    candidates = [to_snake_case(k.strip()) for k in key_spec.split("|") if k.strip()]
    found: list[Any] = []

    for cand in candidates:
        if cand in summary:
            found.append(summary[cand])

    for fld in fields:
        gkey = to_snake_case(str(fld.get("generated_key") or fld.get("original_label") or ""))
        if gkey in candidates:
            val = fld.get("normalized_value")
            if val in ("", None):
                val = fld.get("raw_value", "")
            found.append(val)

    for tbl in tables or []:
        headers = [to_snake_case(str(h or "")) for h in (tbl.get("headers") or [])]
        matched_cols = [idx for idx, hkey in enumerate(headers) if hkey in candidates]
        for row in tbl.get("rows") or []:
            if isinstance(row, dict):
                for rk, rv in row.items():
                    if to_snake_case(str(rk)) in candidates and rv not in ("", None):
                        found.append(rv)
            elif isinstance(row, list):
                for idx in matched_cols:
                    if idx < len(row) and row[idx] not in ("", None):
                        found.append(row[idx])

    # Deduplicate preserving order
    unique: list[Any] = []
    for item in found:
        if item not in unique:
            unique.append(item)
    return unique


def _compare_value(expected: Any, actual_values: list[Any]) -> tuple[float, Any, str]:
    """Compare expected value against candidate extracted values; return (score 0..1, best_actual, match_type)."""
    if not actual_values:
        return 0.0, None, "missing"

    # Numeric comparison
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        exp_num = float(expected)
        best_val = actual_values[0]
        for act in actual_values:
            if isinstance(act, (int, float)) and not isinstance(act, bool):
                act_num, ok = float(act), True
            else:
                act_num, ok = normalize_amount_str(str(act))
            if ok and act_num is not None:
                best_val = act_num
                if abs(act_num - exp_num) <= 0.01:
                    return 1.0, act_num, "numeric_exact"
        return 0.0, best_val, "numeric_mismatch"

    exp_str = str(expected or "").strip()

    # ISO Date comparison
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp_str):
        best_val = actual_values[0]
        for act in actual_values:
            act_s = str(act or "").strip()
            if act_s == exp_str:
                return 1.0, act_s, "date_exact"
            iso, ok = normalize_date_str(act_s)
            if ok and iso:
                best_val = iso
                if iso == exp_str:
                    return 1.0, iso, "date_exact"
        return 0.0, best_val, "date_mismatch"

    # Fuzzy / exact normalized string comparison
    exp_norm = re.sub(r"\s+", " ", exp_str.lower())
    best_sim = 0.0
    best_val = actual_values[0]
    for act in actual_values:
        act_norm = re.sub(r"\s+", " ", str(act or "").strip().lower())
        if exp_norm == act_norm:
            return 1.0, act, "exact"
        sim = round(difflib.SequenceMatcher(None, exp_norm, act_norm).ratio(), 4)
        if sim > best_sim:
            best_sim = sim
            best_val = act
    return best_sim, best_val, "fuzzy"


def _score_table_checks(
    expected_tables: list[dict[str, Any]],
    tables: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Score expected table row counts and cell tokens against extracted tables."""
    results: list[dict[str, Any]] = []
    all_rows_text: list[str] = []
    total_rows = 0
    for tbl in tables:
        for row in tbl.get("rows") or []:
            total_rows += 1
            cells = row if isinstance(row, list) else list((row or {}).values())
            all_rows_text.append(" | ".join(str(c or "") for c in cells).lower())

    joined_tables = "\n".join(all_rows_text)

    for idx, spec in enumerate(expected_tables):
        min_rows = int(spec.get("min_rows", 0))
        if min_rows > 0:
            ok = total_rows >= min_rows
            results.append(
                {
                    "check": f"table[{idx}].min_rows>={min_rows}",
                    "expected": min_rows,
                    "actual": total_rows,
                    "score": 1.0 if ok else 0.0,
                    "passed": ok,
                }
            )
        for token in spec.get("expected_cells") or []:
            tok_l = str(token).strip().lower()
            ok = tok_l in joined_tables
            results.append(
                {
                    "check": f"table[{idx}].cell[{token}]",
                    "expected": token,
                    "actual": "found" if ok else "missing",
                    "score": 1.0 if ok else 0.0,
                    "passed": ok,
                }
            )
    return results


def score_structured_extraction(
    extracted: Optional[dict[str, Any]],
    expected_spec: dict[str, Any],
) -> dict[str, Any]:
    """Score template-independent structured OCR output against expected assertions."""
    fields, tables, summary = _flatten_extracted_pages(extracted)

    critical_checks: list[dict[str, Any]] = []
    for key_spec, exp_val in (expected_spec.get("critical_fields") or {}).items():
        actuals = _lookup_field_values(key_spec, fields, summary, tables)
        score, best_act, mtype = _compare_value(exp_val, actuals)
        passed = score == 1.0 if mtype != "fuzzy" else score >= 0.85
        critical_checks.append(
            {
                "field": key_spec,
                "expected": exp_val,
                "actual": best_act,
                "score": score,
                "match_type": mtype,
                "passed": passed,
            }
        )

    other_checks: list[dict[str, Any]] = []
    for key_spec, exp_val in (expected_spec.get("expected_fields") or {}).items():
        actuals = _lookup_field_values(key_spec, fields, summary, tables)
        score, best_act, mtype = _compare_value(exp_val, actuals)
        passed = score == 1.0 if mtype != "fuzzy" else score >= 0.85
        other_checks.append(
            {
                "field": key_spec,
                "expected": exp_val,
                "actual": best_act,
                "score": score,
                "match_type": mtype,
                "passed": passed,
            }
        )

    blank_checks: list[dict[str, Any]] = []
    for key_spec in expected_spec.get("must_be_blank") or []:
        actuals = _lookup_field_values(key_spec, fields, summary)
        non_empty = [a for a in actuals if str(a or "").strip() != ""]
        ok = len(non_empty) == 0
        blank_checks.append(
            {
                "field": key_spec,
                "expected": "",
                "actual": non_empty[0] if non_empty else "",
                "score": 1.0 if ok else 0.0,
                "passed": ok,
            }
        )

    table_checks = _score_table_checks(expected_spec.get("expected_tables") or [], tables)

    def _pct(items: list[dict[str, Any]]) -> Optional[float]:
        if not items:
            return None
        return round((sum(float(i["score"]) for i in items) / len(items)) * 100.0, 2)

    all_checks = critical_checks + other_checks + blank_checks + table_checks
    return {
        "critical_financial_accuracy_pct": _pct(critical_checks),
        "blank_preservation_pct": _pct(blank_checks),
        "table_accuracy_pct": _pct(table_checks),
        "overall_accuracy_pct": _pct(all_checks) or 0.0,
        "critical_checks": critical_checks,
        "field_checks": other_checks,
        "blank_checks": blank_checks,
        "table_checks": table_checks,
    }


def _resolve_model_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Resolve model preset metadata + API keys from entry or environment."""
    load_dotenv(override=True)
    presets = {p.id: p for p in list_all_presets()}
    preset = presets.get(entry.get("preset_id", ""))

    provider = str(entry.get("provider") or (preset.provider if preset else "ollama")).strip().lower()
    model_id = str(entry.get("model_id") or (preset.model_id if preset else "")).strip()
    name = str(entry.get("name") or (preset.name if preset else f"{provider}:{model_id}")).strip()
    custom_base_url = str(entry.get("base_url") or os.getenv("CUSTOM_BASE_URL", "")).strip()
    ollama_base_url = str(entry.get("ollama_base_url") or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")).strip()

    raw_key = entry.get("api_key") or ""
    if not raw_key:
        if provider == "gemini":
            raw_key = os.getenv("GEMINI_API_KEY") or os.getenv("API_KEY") or ""
        elif provider == "openrouter":
            raw_key = os.getenv("OPENROUTER_API_KEY") or os.getenv("API_KEY") or ""
        elif provider == "custom":
            raw_key = os.getenv("CUSTOM_API_KEY") or os.getenv("API_KEY") or ""

    in_rate = float(entry.get("input_cost_per_1m", preset.input_cost_per_1m if preset else 0.0))
    out_rate = float(entry.get("output_cost_per_1m", preset.output_cost_per_1m if preset else 0.0))

    return {
        "name": name,
        "provider": provider,
        "model_id": model_id,
        "api_key": clean_api_key(raw_key),
        "custom_base_url": custom_base_url,
        "ollama_base_url": ollama_base_url,
        "input_cost_per_1m": in_rate,
        "output_cost_per_1m": out_rate,
    }


async def run_benchmark(
    manifest_path: str | Path,
    model_names: Optional[list[str]] = None,
    *,
    use_cache: bool = False,
    concurrency: int = 1,
    output_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Run a controlled side-by-side benchmark across models on the manifest vouchers."""
    mpath = Path(manifest_path)
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    vouchers = manifest.get("vouchers") or []
    raw_models = manifest.get("models") or []
    if not vouchers:
        raise ValueError("Benchmark manifest contains no vouchers.")
    if not raw_models:
        raise ValueError("Benchmark manifest contains no models.")

    models = [_resolve_model_entry(m) for m in raw_models]
    if model_names:
        wanted = {m.strip().lower() for m in model_names if m.strip()}
        models = [m for m in models if m["model_id"].lower() in wanted or m["name"].lower() in wanted]
        if not models:
            raise ValueError(f"No models matched filter: {model_names}")

    run_id = f"bench_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    base_dir = output_dir or (BENCHMARKS_DIR / run_id)
    base_dir.mkdir(parents=True, exist_ok=True)

    # Pre-render pages once so every model receives identical JPEG inputs
    rendered_vouchers: list[tuple[dict[str, Any], list[bytes]]] = []
    for v in vouchers:
        vpath = Path(v["path"])
        if not vpath.is_absolute() and not vpath.exists():
            vpath = mpath.parent / v["path"]
        if not vpath.exists():
            raise FileNotFoundError(f"Voucher file not found: {v['path']}")
        pages = file_to_page_jpegs(vpath.read_bytes(), vpath.name)
        rendered_vouchers.append((v, pages))

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    model_summaries: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []

    for m in models:
        async def _eval_one(v_item: dict[str, Any], pages: list[bytes]) -> dict[str, Any]:
            async with sem:
                res = await run_env_extraction(
                    page_jpegs=pages,
                    file_id=f"bench_{v_item['id']}",
                    keys=[],
                    use_cache=use_cache,
                    enable_fallback=False,
                    model_override={
                        "provider": m["provider"],
                        "model_id": m["model_id"],
                        "api_key": m["api_key"],
                        "custom_base_url": m["custom_base_url"],
                        "ollama_base_url": m["ollama_base_url"],
                    },
                )
            in_tok = int(res.get("input_tokens") or 0)
            out_tok = int(res.get("output_tokens") or 0)
            cost = round(
                (in_tok / 1_000_000) * m["input_cost_per_1m"]
                + (out_tok / 1_000_000) * m["output_cost_per_1m"],
                6,
            )
            if res.get("error") or not res.get("extracted"):
                scores = {
                    "critical_financial_accuracy_pct": 0.0,
                    "blank_preservation_pct": 0.0,
                    "table_accuracy_pct": 0.0,
                    "overall_accuracy_pct": 0.0,
                    "critical_checks": [],
                    "field_checks": [],
                    "blank_checks": [],
                    "table_checks": [],
                }
            else:
                scores = score_structured_extraction(res["extracted"], v_item)

            return {
                "model_name": m["name"],
                "provider": m["provider"],
                "model_id": m["model_id"],
                "voucher_id": v_item["id"],
                "pages": len(pages),
                "error": res.get("error"),
                "latency_ms": float(res.get("latency_ms") or 0.0),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "estimated_cost_usd": cost,
                "scores": scores,
            }

        voucher_runs = await asyncio.gather(*[_eval_one(v, p) for v, p in rendered_vouchers])
        all_rows.extend(voucher_runs)

        ok_runs = [r for r in voucher_runs if not r["error"]]
        crit_vals = [
            r["scores"]["critical_financial_accuracy_pct"]
            for r in voucher_runs
            if r["scores"]["critical_financial_accuracy_pct"] is not None
        ]
        blank_vals = [
            r["scores"]["blank_preservation_pct"]
            for r in voucher_runs
            if r["scores"]["blank_preservation_pct"] is not None
        ]
        table_vals = [
            r["scores"]["table_accuracy_pct"]
            for r in voucher_runs
            if r["scores"]["table_accuracy_pct"] is not None
        ]
        overall_vals = [r["scores"]["overall_accuracy_pct"] for r in voucher_runs]
        avg_cost = sum(r["estimated_cost_usd"] for r in voucher_runs) / len(voucher_runs)

        model_summaries.append(
            {
                "model_name": m["name"],
                "provider": m["provider"],
                "model_id": m["model_id"],
                "vouchers_tested": len(voucher_runs),
                "success_count": len(ok_runs),
                "error_count": len(voucher_runs) - len(ok_runs),
                "avg_overall_accuracy_pct": round(sum(overall_vals) / len(overall_vals), 2),
                "avg_critical_financial_pct": round(sum(crit_vals) / len(crit_vals), 2) if crit_vals else None,
                "avg_blank_preservation_pct": round(sum(blank_vals) / len(blank_vals), 2) if blank_vals else None,
                "avg_table_accuracy_pct": round(sum(table_vals) / len(table_vals), 2) if table_vals else None,
                "avg_latency_ms": round(sum(r["latency_ms"] for r in voucher_runs) / len(voucher_runs), 1),
                "total_input_tokens": sum(r["input_tokens"] for r in voucher_runs),
                "total_output_tokens": sum(r["output_tokens"] for r in voucher_runs),
                "avg_cost_per_voucher_usd": round(avg_cost, 6),
                "projected_monthly_usd_300": round(avg_cost * 300, 2),
                "projected_monthly_usd_400": round(avg_cost * 400, 2),
                "projected_monthly_usd_500": round(avg_cost * 500, 2),
            }
        )

    report = {
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "manifest": str(mpath),
        "use_cache": use_cache,
        "summary": model_summaries,
        "details": all_rows,
    }

    (base_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (base_dir / "report.csv").write_text(_render_csv(model_summaries, all_rows), encoding="utf-8")
    report["report_dir"] = str(base_dir)
    return report


def _render_csv(summaries: list[dict[str, Any]], rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "model_name", "provider", "model_id", "vouchers_tested", "success_count", "error_count",
        "avg_overall_accuracy_pct", "avg_critical_financial_pct", "avg_blank_preservation_pct",
        "avg_table_accuracy_pct", "avg_latency_ms", "avg_cost_per_voucher_usd",
        "projected_300_usd", "projected_400_usd", "projected_500_usd",
    ])
    for s in summaries:
        w.writerow([
            s["model_name"], s["provider"], s["model_id"], s["vouchers_tested"],
            s["success_count"], s["error_count"], s["avg_overall_accuracy_pct"],
            s["avg_critical_financial_pct"], s["avg_blank_preservation_pct"],
            s["avg_table_accuracy_pct"], s["avg_latency_ms"], s["avg_cost_per_voucher_usd"],
            s["projected_monthly_usd_300"], s["projected_monthly_usd_400"], s["projected_monthly_usd_500"],
        ])
    w.writerow([])
    w.writerow([
        "model_id", "voucher_id", "pages", "overall_pct", "critical_pct",
        "blank_pct", "table_pct", "latency_ms", "input_tokens", "output_tokens", "cost_usd", "error",
    ])
    for r in rows:
        sc = r["scores"]
        w.writerow([
            r["model_id"], r["voucher_id"], r["pages"], sc["overall_accuracy_pct"],
            sc["critical_financial_accuracy_pct"], sc["blank_preservation_pct"],
            sc["table_accuracy_pct"], r["latency_ms"], r["input_tokens"],
            r["output_tokens"], r["estimated_cost_usd"], r["error"] or "",
        ])
    return buf.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description="Controlled OCR Model Benchmark Runner")
    parser.add_argument("--manifest", required=True, help="Path to benchmark manifest JSON")
    parser.add_argument("--models", nargs="*", help="Optional filter of model IDs or names")
    parser.add_argument("--no-cache", action="store_true", help="Bypass OCR cache for true latency/output")
    parser.add_argument("--concurrency", type=int, default=1, help="Concurrent vouchers per model")
    args = parser.parse_args()

    report = asyncio.run(
        run_benchmark(
            manifest_path=args.manifest,
            model_names=args.models,
            use_cache=not args.no_cache,
            concurrency=args.concurrency,
        )
    )
    print(f"\nBenchmark Complete: {report['run_id']}")
    print(f"Reports saved to: {report['report_dir']}\n")
    for s in report["summary"]:
        print(
            f"- {s['model_id']} ({s['provider']}): "
            f"overall={s['avg_overall_accuracy_pct']}% | "
            f"critical={s['avg_critical_financial_pct']}% | "
            f"blanks={s['avg_blank_preservation_pct']}% | "
            f"tables={s['avg_table_accuracy_pct']}% | "
            f"avg_lat={s['avg_latency_ms']}ms | "
            f"est_400=${s['projected_monthly_usd_400']} | "
            f"errors={s['error_count']}"
        )


if __name__ == "__main__":
    main()
