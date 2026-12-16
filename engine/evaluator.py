from __future__ import annotations

import difflib
import re
from typing import Optional

from engine.schemas import EvaluationResult, ExtractionResult, FieldScore, VoucherData


def _norm_str(val: Optional[str]) -> str:
    if not val:
        return ""
    return re.sub(r"\s+", " ", str(val).strip().lower())


def _str_similarity(a: str, b: str) -> float:
    na, nb = _norm_str(a), _norm_str(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    return round(difflib.SequenceMatcher(None, na, nb).ratio(), 4)


def _num_match(a: Optional[float], b: Optional[float], tol: float = 0.01) -> float:
    if a is None and b is None:
        return 1.0
    if a is None or b is None:
        return 0.0
    return 1.0 if abs(float(a) - float(b)) <= tol else 0.0


def evaluate_extraction(
    result: ExtractionResult,
    ground_truth: VoucherData,
) -> EvaluationResult:
    if result.extracted is None:
        return EvaluationResult(
            run_id=result.run_id,
            voucher_id=result.voucher_id,
            model_name=result.model_name,
            model_id=result.model_id,
            overall_accuracy=0.0,
            critical_amount_accuracy=0.0,
            field_scores=[
                FieldScore(
                    field="extraction",
                    expected="Valid JSON",
                    actual=result.error or "Failed",
                    score=0.0,
                    match_type="error",
                    passed=False,
                )
            ],
            latency_ms=result.latency_ms,
            estimated_cost_usd=result.estimated_cost_usd,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
        )

    ext = result.extracted
    scores: list[FieldScore] = []

    def add_exact_str(field: str, exp: str, act: str):
        s = 1.0 if _norm_str(exp) == _norm_str(act) else 0.0
        scores.append(
            FieldScore(
                field=field,
                expected=exp,
                actual=act,
                score=s,
                match_type="exact",
                passed=s == 1.0,
            )
        )

    def add_fuzzy_str(field: str, exp: str, act: str, threshold: float = 0.85):
        s = _str_similarity(exp, act)
        scores.append(
            FieldScore(
                field=field,
                expected=exp,
                actual=act,
                score=s,
                match_type="fuzzy",
                passed=s >= threshold,
            )
        )

    def add_num(field: str, exp: Optional[float], act: Optional[float]):
        s = _num_match(exp, act)
        scores.append(
            FieldScore(
                field=field,
                expected=exp,
                actual=act,
                score=s,
                match_type="numeric",
                passed=s == 1.0,
            )
        )

    add_exact_str("voucher_type", ground_truth.voucher_type, ext.voucher_type)
    add_exact_str("date", ground_truth.date, ext.date)
    add_exact_str("voucher_number", ground_truth.voucher_number, ext.voucher_number)
    add_fuzzy_str("party_ledger", ground_truth.party_ledger, ext.party_ledger)
    add_fuzzy_str("account_ledger", ground_truth.account_ledger, ext.account_ledger)
    add_fuzzy_str("payment_mode", ground_truth.payment_mode, ext.payment_mode)
    add_num("total_amount", ground_truth.total_amount, ext.total_amount)
    add_num("tax_amount", ground_truth.tax_amount, ext.tax_amount)
    add_fuzzy_str("narration", ground_truth.narration, ext.narration, threshold=0.75)

    # Line items total check
    gt_items_sum = round(sum(i.amount for i in ground_truth.line_items), 2)
    ext_items_sum = round(sum(i.amount for i in ext.line_items), 2)
    add_num("line_items_sum", gt_items_sum, ext_items_sum)

    overall = round((sum(f.score for f in scores) / len(scores)) * 100, 2) if scores else 0.0

    critical_fields = {"voucher_type", "date", "party_ledger", "total_amount"}
    crit_scores = [f.score for f in scores if f.field in critical_fields]
    critical = round((sum(crit_scores) / len(crit_scores)) * 100, 2) if crit_scores else 0.0

    return EvaluationResult(
        run_id=result.run_id,
        voucher_id=result.voucher_id,
        model_name=result.model_name,
        model_id=result.model_id,
        overall_accuracy=overall,
        critical_amount_accuracy=critical,
        field_scores=scores,
        latency_ms=result.latency_ms,
        estimated_cost_usd=result.estimated_cost_usd,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
