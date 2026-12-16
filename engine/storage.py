from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from engine.schemas import EvaluationResult, ExtractionResult, VoucherData

DATA_DIR = Path("data")
VOUCHERS_DIR = DATA_DIR / "vouchers"
GROUND_TRUTH_FILE = DATA_DIR / "ground_truths.json"
RUNS_FILE = DATA_DIR / "benchmark_runs.jsonl"
EVALS_FILE = DATA_DIR / "evaluations.jsonl"


def ensure_dirs() -> None:
    VOUCHERS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def save_voucher_image(voucher_id: str, image_bytes: bytes, ext: str = ".jpg") -> Path:
    ensure_dirs()
    path = VOUCHERS_DIR / f"{voucher_id}{ext}"
    path.write_bytes(image_bytes)
    return path


def get_voucher_image_bytes(voucher_id: str) -> Optional[bytes]:
    ensure_dirs()
    for p in VOUCHERS_DIR.glob(f"{voucher_id}.*"):
        return p.read_bytes()
    sample_path = Path("sample_vouchers") / f"{voucher_id}.png"
    if sample_path.exists():
        return sample_path.read_bytes()
    return None


def save_ground_truth(voucher_id: str, gt: VoucherData) -> None:
    ensure_dirs()
    all_gt = load_all_ground_truths()
    all_gt[voucher_id] = gt.model_dump()
    GROUND_TRUTH_FILE.write_text(json.dumps(all_gt, indent=2), encoding="utf-8")


def load_all_ground_truths() -> dict[str, dict]:
    ensure_dirs()
    if not GROUND_TRUTH_FILE.exists():
        return {}
    return json.loads(GROUND_TRUTH_FILE.read_text(encoding="utf-8"))


def get_ground_truth(voucher_id: str) -> Optional[VoucherData]:
    all_gt = load_all_ground_truths()
    if voucher_id in all_gt:
        return VoucherData.model_validate(all_gt[voucher_id])
    if voucher_id == "sample_voucher":
        sample_gt = Path("sample_vouchers") / "sample_voucher_gt.json"
        if sample_gt.exists():
            return VoucherData.model_validate(json.loads(sample_gt.read_text(encoding="utf-8")))
    return None


def append_run(result: ExtractionResult) -> None:
    ensure_dirs()
    with RUNS_FILE.open("a", encoding="utf-8") as f:
        f.write(result.model_dump_json() + "\n")


def load_runs(limit: int = 100) -> list[dict]:
    ensure_dirs()
    if not RUNS_FILE.exists():
        return []
    lines = RUNS_FILE.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in reversed(lines[-limit:]) if line.strip()]


def append_eval(ev: EvaluationResult) -> None:
    ensure_dirs()
    with EVALS_FILE.open("a", encoding="utf-8") as f:
        f.write(ev.model_dump_json() + "\n")


def load_evals(limit: int = 200) -> list[dict]:
    ensure_dirs()
    if not EVALS_FILE.exists():
        return []
    lines = EVALS_FILE.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in reversed(lines[-limit:]) if line.strip()]
