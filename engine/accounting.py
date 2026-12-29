from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

from engine.normalizer import normalize_date_str, to_snake_case

DATA_DIR = Path("data")
ACCOUNTING_INDEX_FILE = DATA_DIR / "accounting_index.json"
_ACC_LOCK = threading.RLock()

_GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_GSTIN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_VALID_STATE_CODES = {f"{i:02d}" for i in range(1, 39)} | {"97"}

_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES = {
    "hundred": 100,
    "thousand": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
}


class AccountingLineItem(BaseModel):
    description: str = ""
    hsn_sac: str = ""
    quantity: Optional[Decimal] = None
    unit: str = ""
    rate: Optional[Decimal] = None
    discount: Decimal = Decimal("0.00")
    taxable_amount: Optional[Decimal] = None
    tax_rate_pct: Optional[Decimal] = None
    amount: Decimal = Decimal("0.00")


class TaxLine(BaseModel):
    tax_type: str  # CGST, SGST, IGST, CESS, TCS, OTHER_TAX
    rate_pct: Optional[Decimal] = None
    taxable_base: Optional[Decimal] = None
    amount: Decimal = Decimal("0.00")


class ChargeOrDiscount(BaseModel):
    label: str
    amount: Decimal = Decimal("0.00")


class GSTINValidation(BaseModel):
    gstin: str
    is_structurally_valid: bool
    state_code: str = ""
    checksum_valid: Optional[bool] = None
    reason: str = ""
    eligibility_status: str = "unconfirmed_pending_client_rules"


class ProposedAccounting(BaseModel):
    schema_version: str = "1.0"
    voucher_type_candidate: str = "Unknown"
    classification_confidence: str = "low"
    classification_reason: str = ""
    party_role_provisional: str = "unconfirmed_without_client_profile"
    dr_cr_status: str = "unconfirmed_pending_client_rules"
    ledger_entries: list[dict[str, Any]] = Field(default_factory=list)
    voucher_date: Optional[str] = None
    alternate_dates: list[str] = Field(default_factory=list)
    date_candidates: list[dict[str, Any]] = Field(default_factory=list)
    date_conflict_requires_decision: bool = False
    voucher_number: str = ""
    reference_number: str = ""
    payment_mode: str = ""
    seller_name: str = ""
    seller_gstin: str = ""
    buyer_name: str = ""
    buyer_gstin: str = ""
    counterparty_name: str = ""
    counterparty_gstin: str = ""
    line_items: list[AccountingLineItem] = Field(default_factory=list)
    tax_lines: list[TaxLine] = Field(default_factory=list)
    additional_charges: list[ChargeOrDiscount] = Field(default_factory=list)
    discounts: list[ChargeOrDiscount] = Field(default_factory=list)
    round_off: Decimal = Decimal("0.00")
    subtotal_taxable: Optional[Decimal] = None
    total_tax: Decimal = Decimal("0.00")
    total_charges: Decimal = Decimal("0.00")
    total_discount: Decimal = Decimal("0.00")
    total_amount: Optional[Decimal] = None
    amount_in_words: str = ""
    amount_in_words_parsed: Optional[Decimal] = None
    notes: str = ""
    gstin_validations: list[GSTINValidation] = Field(default_factory=list)
    reconciliation: dict[str, Any] = Field(default_factory=dict)
    accounting_duplicate_warnings: list[dict[str, Any]] = Field(default_factory=list)
    validation_errors: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)
    needs_escalation: bool = False
    escalation_reasons: list[str] = Field(default_factory=list)
    review_required: bool = True


def q2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def to_decimal(raw: Any) -> Optional[Decimal]:
    """Parse numeric or Indian currency string cleanly into Decimal (no float math)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw))

    s = str(raw).strip()
    if not s:
        return None
    negative = False
    if s.startswith("(-)"):
        negative = True
        s = s[3:].strip()
    elif s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    s = re.sub(r"(?i)^(rupees|rs\.?|inr|₹)\s*", "", s)
    s = re.sub(r"/-$", "", s).strip()
    s = s.replace(",", "").replace(" ", "")
    if re.fullmatch(r"[+-]?\d+(?:\.\d*)?", s):
        try:
            d = Decimal(s)
            return -abs(d) if negative else d
        except InvalidOperation:
            return None
    return None


def _parse_word_chunk(tokens: list[str]) -> Optional[int]:
    if not tokens:
        return None
    total = 0
    current = 0
    matched_any = False
    for tok in tokens:
        if tok in _ONES:
            current += _ONES[tok]
            matched_any = True
        elif tok in _TENS:
            current += _TENS[tok]
            matched_any = True
        elif tok == "hundred":
            current = (current or 1) * 100
            matched_any = True
        elif tok in ("thousand", "lakh", "lakhs", "lac", "lacs", "crore", "crores"):
            scale = _SCALES[tok]
            total += (current or 1) * scale
            current = 0
            matched_any = True
        elif tok == "and":
            continue
        else:
            return None
    return (total + current) if matched_any else None


def parse_indian_amount_in_words(text: str) -> Optional[Decimal]:
    """Parse Indian English amount-in-words (crores, lakhs, thousands, hundreds, paise) into Decimal."""
    if not text or not isinstance(text, str):
        return None
    cleaned = text.lower().replace("-", " ")
    cleaned = re.sub(r"[^a-z\s]", " ", cleaned)
    stop_words = {"rupees", "rupee", "rs", "inr", "indian", "only"}
    raw_tokens = [t for t in cleaned.split() if t not in stop_words]
    if not raw_tokens:
        return None

    paise_val = Decimal("0.00")
    rupee_tokens = raw_tokens
    if "paise" in raw_tokens or "paisa" in raw_tokens:
        p_idx = raw_tokens.index("paise") if "paise" in raw_tokens else raw_tokens.index("paisa")
        before_p = raw_tokens[:p_idx]
        # Paise words are immediately before 'paise', optionally after 'and' or 'point'
        split_at = len(before_p)
        for i in range(len(before_p) - 1, -1, -1):
            if before_p[i] in ("and", "point"):
                split_at = i
                break
        if split_at == len(before_p):
            # Take up to last 2 number tokens for paise if no 'and' separator
            split_at = max(0, len(before_p) - 2)
        paise_tokens = [t for t in before_p[split_at:] if t not in ("and", "point")]
        rupee_tokens = before_p[:split_at]
        p_int = _parse_word_chunk(paise_tokens)
        if p_int is None or p_int < 0 or p_int > 99:
            return None
        paise_val = Decimal(p_int) / Decimal("100")

    rupee_int = 0
    if rupee_tokens:
        parsed_r = _parse_word_chunk(rupee_tokens)
        if parsed_r is None:
            return None
        rupee_int = parsed_r

    return q2(Decimal(rupee_int) + paise_val)


def validate_gstin_structure(gstin: str) -> GSTINValidation:
    """Validate GSTIN 15-character format, state code, and check digit (separate from ITC eligibility)."""
    code = (gstin or "").strip().upper()
    if not code:
        return GSTINValidation(gstin="", is_structurally_valid=False, reason="Empty GSTIN")
    if not _GSTIN_RE.fullmatch(code):
        return GSTINValidation(
            gstin=code,
            is_structurally_valid=False,
            state_code=code[:2] if len(code) >= 2 else "",
            checksum_valid=False,
            reason="Does not match 15-character GSTIN pattern",
        )
    state_code = code[:2]
    if state_code not in _VALID_STATE_CODES:
        return GSTINValidation(
            gstin=code,
            is_structurally_valid=False,
            state_code=state_code,
            checksum_valid=False,
            reason=f"Invalid GSTIN state code: {state_code}",
        )

    # Official Mod-36 checksum calculation over first 14 characters
    total = 0
    for idx, ch in enumerate(code[:14]):
        val = _GSTIN_CHARS.index(ch)
        prod = val * (1 if idx % 2 == 0 else 2)
        total += (prod // 36) + (prod % 36)
    expected_chk = _GSTIN_CHARS[(36 - (total % 36)) % 36]
    chk_ok = code[14] == expected_chk
    return GSTINValidation(
        gstin=code,
        is_structurally_valid=chk_ok,
        state_code=state_code,
        checksum_valid=chk_ok,
        reason="" if chk_ok else f"Invalid GSTIN checksum (expected {expected_chk}, got {code[14]})",
    )


_GSTIN_OCR_CONFUSIONS: dict[str, tuple[str, ...]] = {
    "8": ("9", "0", "6", "B", "3"),
    "9": ("8", "0", "3"),
    "0": ("8", "9", "O", "D", "Q"),
    "O": ("0", "D", "Q"),
    "D": ("0", "O"),
    "Q": ("0", "O"),
    "6": ("8", "5", "G"),
    "B": ("8", "3"),
    "1": ("I", "L", "7"),
    "I": ("1", "L"),
    "L": ("1", "I"),
    "7": ("1",),
    "5": ("S", "6"),
    "S": ("5",),
    "2": ("Z",),
    "Z": ("2",),
    "4": ("A",),
    "A": ("4",),
}


def _suggest_valid_gstin_ocr_repair(gstin: str) -> str:
    """Return a unique 1-char OCR-confusable checksum-valid GSTIN suggestion, if any."""
    code = (gstin or "").strip().upper()
    if len(code) != 15:
        return ""
    valid_cands: set[str] = set()
    for idx, ch in enumerate(code):
        for rep in _GSTIN_OCR_CONFUSIONS.get(ch, ()):
            cand = code[:idx] + rep + code[idx + 1:]
            if validate_gstin_structure(cand).is_structurally_valid:
                valid_cands.add(cand)
    return next(iter(valid_cands)) if len(valid_cands) == 1 else ""


def _pick_preferred_gstin(existing: str, candidate: str) -> str:
    """Prefer a checksum-valid GSTIN over an OCR-malformed one."""
    if not existing:
        return candidate
    if not candidate or existing == candidate:
        return existing
    if not validate_gstin_structure(existing).is_structurally_valid and validate_gstin_structure(candidate).is_structurally_valid:
        return candidate
    return existing


def _edit_dist_le2(a: str, b: str) -> int:
    """Bounded Levenshtein distance up to 3 for GSTIN OCR variant detection."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + (0 if ca == cb else 1)))
        prev = curr
    return prev[-1]


def _is_near_gstin_ocr_variant(a: str, b: str) -> bool:
    """True when two GSTIN strings are within edit distance <= 2 (handles 1-char OCR sub/ins/del typos)."""
    if not a or not b:
        return False
    if len(a) != 15 and len(b) != 15:
        return False
    if not (13 <= len(a) <= 17 and 13 <= len(b) <= 17):
        return False
    return _edit_dist_le2(a, b) <= 2


def _doc_type_from_dict(d: dict[str, Any]) -> str:
    dc = d.get("document_classification")
    dc_type = dc.get("document_type") if isinstance(dc, dict) else ""
    return str(d.get("document_type") or dc_type or "").strip()


def _flatten_doc(extracted_doc: Optional[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], str]:
    """Read-only extraction of document_type, fields, tables, and raw_text without mutating input."""
    if not extracted_doc or not isinstance(extracted_doc, dict):
        return "Unknown", [], [], ""
    pages = extracted_doc.get("pages")
    # If already consolidated by transaction_grouping, preserve primary document fields & avoid duplicate supporting amounts
    if "primary_role" in extracted_doc and "supporting_documents" in extracted_doc:
        raw_parts = [
            str((p.get("raw_ocr") or {}).get("raw_text") or p.get("raw_ocr_text") or p.get("raw_text") or "")
            for p in (pages or [])
            if isinstance(p, dict)
        ]
        if not any(raw_parts):
            top_rt = str(
                (extracted_doc.get("raw_ocr") or {}).get("raw_text")
                or extracted_doc.get("raw_ocr_text")
                or extracted_doc.get("raw_text")
                or ""
            )
            if top_rt:
                raw_parts = [top_rt]
        return (
            _doc_type_from_dict(extracted_doc) or "Unknown",
            list(extracted_doc.get("fields") or []),
            list(extracted_doc.get("tables") or []),
            "\n".join(rp for rp in raw_parts if rp),
        )
    if isinstance(pages, list) and pages:
        doc_type = _doc_type_from_dict(pages[0]) or _doc_type_from_dict(extracted_doc) or "Unknown"
        fields: list[dict[str, Any]] = []
        tables: list[dict[str, Any]] = []
        raw_parts: list[str] = []
        for p in pages:
            fields.extend(p.get("fields") or [])
            tables.extend(p.get("tables") or [])
            rt = (p.get("raw_ocr") or {}).get("raw_text") or p.get("raw_ocr_text") or p.get("raw_text") or ""
            if rt:
                raw_parts.append(str(rt))
        return doc_type, fields, tables, "\n".join(raw_parts)

    return (
        _doc_type_from_dict(extracted_doc) or "Unknown",
        list(extracted_doc.get("fields") or []),
        list(extracted_doc.get("tables") or []),
        str((extracted_doc.get("raw_ocr") or {}).get("raw_text") or extracted_doc.get("raw_ocr_text") or extracted_doc.get("raw_text") or ""),
    )


def _norm_key(fld: dict[str, Any]) -> str:
    return to_snake_case(str(fld.get("generated_key") or fld.get("original_label") or ""))


def _fld_str(fld: dict[str, Any]) -> str:
    val = fld.get("normalized_value")
    if val in ("", None):
        val = fld.get("raw_value", "")
    return str(val or "").strip()


def _detect_tax_type(label: str) -> Optional[str]:
    l = label.lower()
    if "cgst" in l or "central tax" in l:
        return "CGST"
    if "sgst" in l or "utgst" in l or "state tax" in l or "state/ut tax" in l or "state ut tax" in l:
        return "SGST"
    if "igst" in l or "integrated tax" in l:
        return "IGST"
    if "cess" in l:
        return "CESS"
    if "tcs" in l:
        return "TCS"
    if "gst" in l or "tax" in l:
        if any(
            ex in l
            for ex in ("taxable", "tax id", "gstin", "invoice", "total tax", "total gst", "before tax", "tax summary", "tax analysis")
        ):
            return None
        return "OTHER_TAX"
    return None


def _extract_rate_pct(text: str) -> Optional[Decimal]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if m:
        return to_decimal(m.group(1))
    return None


def _classify_charge_or_discount(label: str) -> Optional[str]:
    l = label.lower()
    if any(w in l for w in ("delivery note", "delivery challan", "delivery date", "delivery mode", "delivery terms")):
        return None
    if re.search(
        r"\b(state\s*code|code|pin|pincode|zip|gstin|hsn|sac|phone|mobile|date|number|no|id|mode|terms|address)\b",
        l,
    ):
        return None
    if any(w in l for w in ("discount", "rebate", "deduction", "less")):
        return "discount"
    if any(
        w in l
        for w in (
            "freight",
            "shipping",
            "packing",
            "delivery",
            "courier",
            "handling",
            "loading",
            "unloading",
            "transport",
            "insurance",
            "other charge",
            "extra charge",
            "misc charge",
            "service charge",
        )
    ):
        return "charge"
    return None


def _is_percentage_cell(val: Any) -> bool:
    s = str(val or "").strip()
    return bool(s and "%" in s and _extract_rate_pct(s) is not None)


def _is_pure_numeric_or_code_cell(val: Any) -> bool:
    s = str(val or "").strip()
    if not s:
        return True
    if _is_percentage_cell(s):
        return True
    if to_decimal(s) is not None:
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9\-/]{1,12}", s) and any(ch.isdigit() for ch in s))


def _parse_headerless_tax_row(row_vals: list[Any]) -> tuple[Optional[Decimal], list[TaxLine]]:
    """Extract (taxable_base, tax_lines) from a headerless HSN/GST tax summary row."""
    pct_indices = [i for i, v in enumerate(row_vals) if _is_percentage_cell(v)]
    if not pct_indices:
        return None, []

    first_pct_idx = pct_indices[0]
    taxable_base: Optional[Decimal] = None
    for i in range(first_pct_idx - 1, -1, -1):
        d = to_decimal(row_vals[i])
        if d is not None:
            taxable_base = q2(d)
            break

    pairs: list[tuple[Decimal, Decimal]] = []
    for idx in pct_indices:
        rate = _extract_rate_pct(str(row_vals[idx] or ""))
        if rate is None:
            continue
        tax_amt: Optional[Decimal] = None
        for j in range(idx + 1, len(row_vals)):
            if _is_percentage_cell(row_vals[j]):
                break
            d = to_decimal(row_vals[j])
            if d is not None:
                tax_amt = q2(d)
                break
        if tax_amt is not None:
            pairs.append((rate, tax_amt))

    if not pairs:
        return taxable_base, []

    if len(pairs) == 1:
        tax_types = ["IGST"]
    elif len(pairs) == 2:
        tax_types = ["CGST", "SGST"]
    else:
        tax_types = ["CGST", "SGST"] + ["CESS"] * (len(pairs) - 2)

    parsed_taxes = [
        TaxLine(
            tax_type=tt,
            rate_pct=rate,
            taxable_base=taxable_base,
            amount=amt,
        )
        for tt, (rate, amt) in zip(tax_types, pairs)
    ]
    return taxable_base, parsed_taxes


def _is_headerless_tax_summary_table(rows: list[Any], headers: list[str]) -> bool:
    """Detect HSN/GST tax summary tables when OCR omits column headers."""
    if any(headers):
        return False

    matched_tax_rows = 0
    for row in rows:
        row_vals = list(row.values()) if isinstance(row, dict) else (row if isinstance(row, list) else [])
        if not row_vals:
            continue
        row_text = " ".join(str(v or "") for v in row_vals).strip()
        row_l = row_text.lower()
        if not row_text or "total" in row_l:
            continue

        # Item tables with product/service descriptions contain non-code alphabetic words
        non_code_text_cells = [
            str(v or "").strip()
            for v in row_vals
            if str(v or "").strip() and not _is_pure_numeric_or_code_cell(v)
        ]
        if non_code_text_cells:
            return False

        taxable_base, parsed_taxes = _parse_headerless_tax_row(row_vals)
        if taxable_base is None or taxable_base <= Decimal("0.00") or not parsed_taxes:
            continue

        for tl in parsed_taxes:
            if tl.rate_pct is None:
                continue
            expected_tax = q2(taxable_base * tl.rate_pct / Decimal("100"))
            tol = max(Decimal("0.50"), q2(expected_tax * Decimal("0.02")))
            if abs(expected_tax - tl.amount) <= tol:
                matched_tax_rows += 1
                break

    return matched_tax_rows > 0


def _has_headerless_item_specs(row_vals: list[Any], amt: Optional[Decimal]) -> bool:
    """Detect numbered/qty-rate item rows (e.g. ['2', 'Service Charge', '', '1', '500.00', ..., '500.00'])."""
    if amt is None or len(row_vals) < 4:
        return False
    first = str(row_vals[0] or "").strip()
    if not re.fullmatch(r"\d{1,3}", first):
        return False
    numeric_vals = [to_decimal(v) for v in row_vals[1:-1]]
    non_null_nums = [n for n in numeric_vals if n is not None]
    return len(non_null_nums) >= 2


def _effective_charges_for_reconciliation(
    subtotal_taxable: Decimal,
    total_charges: Decimal,
    line_items_sum: Optional[Decimal],
    tol: Decimal,
) -> Decimal:
    """Avoid double-counting charges that are already included inside subtotal_taxable."""
    if (
        total_charges > Decimal("0.00")
        and line_items_sum is not None
        and abs((line_items_sum + total_charges) - subtotal_taxable) <= tol
    ):
        return Decimal("0.00")
    return total_charges


_SUPPORTING_TABLE_ROLES = frozenset({
    "INWARD_CHECKLIST",
    "DELIVERY_NOTE",
    "PURCHASE_ORDER",
    "OTHER_SUPPORTING_DOCUMENT",
})


def _is_numeric_only_party(val: str) -> bool:
    """Reject pure numbers/currency amounts (e.g. '1,416.00', '1416/-') as party names."""
    s = re.sub(r"[\s,₹$€£/-]+", "", str(val or ""))
    return bool(s) and bool(re.fullmatch(r"\d+(?:\.\d+)?", s))


def _table_signature(headers: list[str], rows: list[Any]) -> tuple[Any, ...]:
    norm_rows: list[tuple[str, ...]] = []
    for row in rows:
        if isinstance(row, dict):
            norm_rows.append(tuple(f"{k}:{str(v or '').strip()}" for k, v in row.items()))
        elif isinstance(row, list):
            norm_rows.append(tuple(str(v or "").strip() for v in row))
    return (tuple(headers), tuple(norm_rows))


def _is_negative_round_off_label(label: str, gkey: str = "") -> bool:
    """Return True when a round-off label explicitly indicates subtraction (e.g. 'Less: Rounded Off (-)')."""
    lbl_l = (label or "").strip().lower()
    key_l = (gkey or "").strip().lower()
    if "(-)" in lbl_l or "(less)" in lbl_l:
        return True
    if re.search(r"\bless\b", lbl_l) or key_l.startswith("less_") or "_less_" in key_l:
        return True
    return False


def _expand_packed_multiline_row(row: Any, headers: list[str], is_tax_table: bool) -> list[Any]:
    """
    Unpack a single table row when OCR packed an item line together with trailing
    GST / Round-Off lines inside newline-delimited description and amount cells.
    Returns [row] unchanged for normal rows.
    """
    if is_tax_table or not isinstance(row, list) or len(row) < 2:
        return [row]

    amt_idx: Optional[int] = None
    for i, h in enumerate(headers):
        if h in ("amount", "net_amount", "line_total", "total", "taxable_value") and i < len(row):
            amt_idx = i
            break
    if amt_idx is None:
        amt_idx = len(row) - 1

    amt_cell = str(row[amt_idx] or "")
    if "\n" not in amt_cell:
        return [row]
    amt_lines = [ln.strip() for ln in amt_cell.splitlines() if ln.strip() and to_decimal(ln.strip()) is not None]
    if len(amt_lines) < 2:
        return [row]

    desc_idx: Optional[int] = None
    for k in ("description_of_goods", "description", "particulars", "item", "item_name", "service"):
        if k in headers:
            idx = headers.index(k)
            if idx < len(row) and "\n" in str(row[idx] or ""):
                desc_idx = idx
                break
    if desc_idx is None:
        for i, v in enumerate(row):
            if i != amt_idx and "\n" in str(v or "") and not _is_pure_numeric_or_code_cell(v):
                desc_idx = i
                break
    if desc_idx is None:
        return [row]

    desc_lines = [ln.strip() for ln in str(row[desc_idx] or "").splitlines() if ln.strip()]
    if len(desc_lines) < 2:
        return [row]

    # Peel trailing tax / round-off lines from the bottom up while keeping >= 1 item line & >= 1 amount line
    trailing: list[str] = []
    idx = len(desc_lines) - 1
    while idx >= 1 and len(amt_lines) - len(trailing) >= 2:
        ln = desc_lines[idx]
        ln_l = ln.lower()
        is_ro = "round" in ln_l and "off" in ln_l
        is_tax = _detect_tax_type(ln) is not None
        if is_ro or is_tax:
            trailing.append(ln)
            idx -= 1
        else:
            break

    if not trailing:
        return [row]

    trailing.reverse()
    k = len(trailing)
    item_desc = "\n".join(desc_lines[: len(desc_lines) - k])
    item_amt = amt_lines[0] if len(amt_lines) == k + 1 else "\n".join(amt_lines[: len(amt_lines) - k])

    main_row = list(row)
    main_row[desc_idx] = item_desc
    main_row[amt_idx] = item_amt
    # If rate column also packed tax rates after the item rate, keep only the item's first rate line
    for i, cell in enumerate(main_row):
        if i not in (desc_idx, amt_idx) and "\n" in str(cell or "") and "%" in str(cell or ""):
            first_line = next((ln.strip() for ln in str(cell).splitlines() if ln.strip()), "")
            if first_line:
                main_row[i] = first_line

    expanded: list[Any] = [main_row]
    for label_line, sub_amt in zip(trailing, amt_lines[-k:]):
        syn = [""] * len(row)
        syn[desc_idx] = label_line
        syn[amt_idx] = sub_amt
        expanded.append(syn)
    return expanded


def _is_tax_rate_header(raw_hdr: str, hkey: str) -> bool:
    """True when column header holds a tax percentage (e.g. `CGST Tax%`, `CGST Rate`), False for slab-amount headers like `CGST 9%`."""
    if "rate" in hkey or "pct" in hkey:
        return True
    return bool("%" in raw_hdr and not re.search(r"\d+(?:\.\d+)?\s*%", raw_hdr))


def _parse_tables(
    tables: list[dict[str, Any]],
) -> tuple[list[AccountingLineItem], list[TaxLine], list[ChargeOrDiscount], list[ChargeOrDiscount], Optional[Decimal], Optional[Decimal], Optional[Decimal]]:
    line_items: list[AccountingLineItem] = []
    tax_lines: list[TaxLine] = []
    charges: list[ChargeOrDiscount] = []
    discounts: list[ChargeOrDiscount] = []
    round_off: Optional[Decimal] = None
    table_subtotal: Optional[Decimal] = None
    table_total: Optional[Decimal] = None
    seen_tax_signatures: set[tuple[Any, ...]] = set()

    for tbl in tables:
        if tbl.get("is_supporting") or str(tbl.get("source_role") or "").strip().upper() in _SUPPORTING_TABLE_ROLES:
            continue
        headers_raw = [str(h or "").strip() for h in (tbl.get("headers") or [])]
        headers = [to_snake_case(h) for h in headers_raw]
        rows = tbl.get("rows") or []
        tname = str(tbl.get("table_name") or "").lower()

        has_tax_cue = (
            "tax" in tname
            or any("taxable" in h or "central_tax" in h or "cgst" in h or "igst" in h for h in headers)
            or _is_headerless_tax_summary_table(rows, headers)
        )
        has_item_cols = (
            "tax" not in tname
            and any(
                h in headers
                for h in ("description", "description_of_goods", "particulars", "item", "item_name", "products", "product", "qty", "quantity", "uom", "unit")
            )
        )
        is_combined_item_tax_table = bool(has_tax_cue and has_item_cols and any(headers))
        is_tax_table = bool(has_tax_cue and not is_combined_item_tax_table)
        combined_tbl_taxes: list[TaxLine] = []
        if is_tax_table or is_combined_item_tax_table:
            sig = _table_signature(headers, rows)
            if sig in seen_tax_signatures:
                continue
            seen_tax_signatures.add(sig)
        tax_tbl_base_sum = Decimal("0.00")

        for raw_row in rows:
            for row in _expand_packed_multiline_row(raw_row, headers, is_tax_table):
                if isinstance(row, dict):
                    row_map = {to_snake_case(str(k)): v for k, v in row.items()}
                    row_vals = list(row.values())
                elif isinstance(row, list):
                    row_map = {headers[i]: row[i] for i in range(min(len(headers), len(row))) if headers[i]}
                    row_vals = row
                else:
                    continue

                row_text = " ".join(str(v or "") for v in row_vals).strip()
                row_l = row_text.lower()
                if not row_text:
                    continue

                # Summary row inside a table
                if "total" in row_l and not is_tax_table:
                    amt = None
                    for k in ("amount", "total", "total_amount", "net_amount"):
                        if k in row_map:
                            amt = to_decimal(row_map[k])
                            if amt is not None:
                                break
                    if amt is None and row_vals:
                        amt = to_decimal(row_vals[-1])
                    if amt is not None:
                        if "sub" in row_l or "taxable" in row_l:
                            table_subtotal = amt
                        else:
                            table_total = amt
                    continue

                if "round" in row_l and "off" in row_l:
                    r_amt = to_decimal(row_vals[-1]) if row_vals else None
                    if r_amt is not None:
                        if r_amt > Decimal("0.00") and _is_negative_round_off_label(row_text):
                            r_amt = -r_amt
                        round_off = (round_off or Decimal("0.00")) + r_amt
                    continue

                has_item_specs = any(
                    str(row_map.get(k) or "").strip() != ""
                    for k in ("hsn", "hsn_sac", "sac", "qty", "quantity", "pcs", "mtrs")
                ) or any(
                    str(row_map.get(k) or "").strip() != "" and not _is_percentage_cell(row_map.get(k))
                    for k in ("rate", "rate_per_qty", "unit_rate")
                )

                # Tax/Charge/Discount embedded as a line row inside an item table (only when no HSN/Qty/Rate)
                ttype = _detect_tax_type(row_text) if not has_item_specs else None
                if ttype and not is_tax_table:
                    amt = to_decimal(row_map.get("amount") or (row_vals[-1] if row_vals else None))
                    if amt is not None:
                        tax_lines.append(
                            TaxLine(tax_type=ttype, rate_pct=_extract_rate_pct(row_text), amount=q2(amt))
                        )
                    continue

                cd_kind = _classify_charge_or_discount(row_text) if not has_item_specs else None
                if cd_kind and not is_tax_table:
                    amt = to_decimal(row_map.get("amount") or (row_vals[-1] if row_vals else None))
                    if not any(headers) and _has_headerless_item_specs(row_vals, amt):
                        cd_kind = None
                if cd_kind and not is_tax_table:
                    amt = to_decimal(row_map.get("amount") or (row_vals[-1] if row_vals else None))
                    if amt is not None:
                        desc = str(row_map.get("description_of_goods") or row_map.get("particulars") or row_map.get("description") or row_text).strip()
                        if cd_kind == "discount":
                            discounts.append(ChargeOrDiscount(label=desc, amount=q2(abs(amt))))
                        else:
                            charges.append(ChargeOrDiscount(label=desc, amount=q2(amt)))
                    continue

                if is_tax_table or is_combined_item_tax_table:
                    if is_tax_table and "total" in row_l:
                        tv = to_decimal(row_map.get("taxable_value") or row_map.get("taxable_amount"))
                        if tv is None and not any(headers):
                            for cell in row_vals:
                                if _is_percentage_cell(cell):
                                    continue
                                d = to_decimal(cell)
                                if d is not None:
                                    tv = q2(d)
                                    break
                        if tv is not None and table_subtotal is None:
                            table_subtotal = tv
                        continue
                    if is_tax_table and not any(headers):
                        taxable_base, parsed_taxes = _parse_headerless_tax_row(row_vals)
                        has_pct = any(_is_percentage_cell(c) for c in row_vals)
                        if not has_pct and taxable_base is not None and tax_tbl_base_sum > Decimal("0.00") and abs(taxable_base - tax_tbl_base_sum) <= Decimal("0.05"):
                            continue
                        if taxable_base is not None:
                            tax_tbl_base_sum += taxable_base
                            table_subtotal = (table_subtotal or Decimal("0.00")) + taxable_base
                        tax_lines.extend(parsed_taxes)
                        continue
                    taxable_base = to_decimal(row_map.get("taxable_value") or row_map.get("taxable_amount"))
                    if taxable_base is not None and is_tax_table:
                        table_subtotal = (table_subtotal or Decimal("0.00")) + taxable_base
                    # Look for an explicit combined tax-slab rate column (e.g. 'Tax Rate': 'TAX @ 18%'); never treat unit-price 'Rate' as GST %
                    row_slab_rate: Optional[Decimal] = None
                    for rh_idx, rhkey in enumerate(headers):
                        if (
                            ("tax_rate" in rhkey or "gst_rate" in rhkey or "slab" in rhkey)
                            or ("rate" in rhkey and not any(t in rhkey for t in ("cgst", "sgst", "igst", "cess")) and _is_percentage_cell(row_vals[rh_idx] if isinstance(row, list) and rh_idx < len(row_vals) else row_map.get(rhkey)))
                        ):
                            rcell = row_vals[rh_idx] if isinstance(row, list) and rh_idx < len(row_vals) else row_map.get(rhkey)
                            row_slab_rate = _extract_rate_pct(str(rcell or "")) or to_decimal(rcell)
                            if row_slab_rate is not None:
                                break

                    has_cgst_and_sgst = (
                        any("cgst" in hk and not _is_tax_rate_header(headers_raw[hi] if hi < len(headers_raw) else hk, hk) and (to_decimal(row_vals[hi] if isinstance(row, list) and hi < len(row_vals) else row_map.get(hk)) or Decimal("0")) > 0 for hi, hk in enumerate(headers))
                        and any(("sgst" in hk or "utgst" in hk) and not _is_tax_rate_header(headers_raw[hi] if hi < len(headers_raw) else hk, hk) and (to_decimal(row_vals[hi] if isinstance(row, list) and hi < len(row_vals) else row_map.get(hk)) or Decimal("0")) > 0 for hi, hk in enumerate(headers))
                    )

                    # Look for CGST / SGST / IGST / CESS columns in tax summary row (skip % rate columns cleanly)
                    for h_idx, hkey in enumerate(headers):
                        if "total" in hkey:
                            continue
                        raw_hdr = headers_raw[h_idx] if h_idx < len(headers_raw) else hkey
                        cell_v = row_vals[h_idx] if isinstance(row, list) and h_idx < len(row_vals) else row_map.get(hkey)
                        t_col = _detect_tax_type(hkey.replace("_", " "))
                        is_rate_col = _is_tax_rate_header(raw_hdr, hkey)
                        if t_col and not is_rate_col and not _is_percentage_cell(cell_v):
                            t_amt = to_decimal(cell_v)
                            if t_amt is not None and t_amt != Decimal("0"):
                                rate_val = _extract_rate_pct(raw_hdr)
                                if rate_val is None and h_idx > 0:
                                    prev_h = headers[h_idx - 1]
                                    prev_raw = headers_raw[h_idx - 1] if h_idx - 1 < len(headers_raw) else prev_h
                                    if _is_tax_rate_header(prev_raw, prev_h):
                                        prev_cell = row_vals[h_idx - 1] if isinstance(row, list) else row_map.get(prev_h)
                                        rate_val = _extract_rate_pct(str(prev_cell or "")) or to_decimal(prev_cell)
                                if rate_val is None and row_slab_rate is not None:
                                    if t_col in ("CGST", "SGST") and has_cgst_and_sgst:
                                        rate_val = row_slab_rate / Decimal("2")
                                    elif t_col == "IGST":
                                        rate_val = row_slab_rate
                                t_obj = TaxLine(
                                    tax_type=t_col,
                                    rate_pct=rate_val,
                                    taxable_base=q2(taxable_base) if taxable_base is not None else None,
                                    amount=q2(t_amt),
                                )
                                if is_combined_item_tax_table:
                                    combined_tbl_taxes.append(t_obj)
                                else:
                                    tax_lines.append(t_obj)
                    if is_tax_table:
                        continue

                # Regular product/service line item row
                desc = ""
                for k in ("description_of_goods", "description", "particulars", "item", "item_name", "service", "products", "product"):
                    if row_map.get(k):
                        desc = str(row_map[k]).strip()
                        break
                if not desc:
                    for k, v in row_map.items():
                        if v and any(t in k for t in ("product", "description", "particular", "item", "goods", "service", "material")) and not any(
                            ex in k for ex in ("code", "hsn", "sac", "rate", "qty", "quantity", "unit", "tax", "gst", "amount", "price", "disc")
                        ):
                            desc = str(v).strip()
                            break
                if not desc and not any(headers):
                    text_cells = [
                        str(v or "").strip()
                        for v in row_vals
                        if str(v or "").strip() and not _is_pure_numeric_or_code_cell(v)
                    ]
                    if text_cells:
                        desc = " ".join(text_cells)
                amt = None
                amt_keys = (
                    ("taxable_value", "taxable_amount", "amount", "net_amount", "line_total", "total")
                    if is_combined_item_tax_table
                    else ("amount", "net_amount", "line_total", "total", "taxable_value")
                )
                for k in amt_keys:
                    if row_map.get(k) not in ("", None):
                        amt = to_decimal(row_map[k])
                        if amt is not None:
                            break
                if amt is None and row_vals:
                    amt = to_decimal(row_vals[-1])
                if desc or amt is not None:
                    raw_qty = row_map.get("quantity") or row_map.get("qty")
                    if raw_qty in ("", None):
                        for k, v in row_map.items():
                            if v not in ("", None) and ("qty" in k or "quantity" in k or "mtrs" in k or "meters" in k or "metres" in k or k.startswith("units_") or "weight" in k) and "rate" not in k and not k.startswith("per_"):
                                raw_qty = v
                                break
                    if raw_qty in ("", None):
                        for k, v in row_map.items():
                            if v not in ("", None) and k in ("pcs", "nos", "pieces", "units"):
                                raw_qty = v
                                break
                    qty = to_decimal(raw_qty)
                    parsed_unit = str(row_map.get("per") or row_map.get("per_unit") or row_map.get("unit") or row_map.get("uom") or "").strip()
                    if not parsed_unit:
                        for k, v in row_map.items():
                            if v not in ("", None) and ("uom" in k or k.endswith("_unit") or k == "units"):
                                parsed_unit = str(v).strip()
                                break
                    if qty is None and raw_qty not in ("", None):
                        first_qty_line = str(raw_qty).strip().splitlines()[0].strip()
                        mq = re.match(r"^([0-9]+(?:,[0-9]{2,3})*(?:\.[0-9]+)?)\s*([A-Za-z]{1,12})?", first_qty_line)
                        if mq:
                            qty = to_decimal(mq.group(1))
                            if not parsed_unit and mq.group(2):
                                parsed_unit = mq.group(2).strip()
                    rate = to_decimal(row_map.get("rate_per_qty") or row_map.get("rate") or row_map.get("unit_rate") or row_map.get("price") or row_map.get("unit_price"))
                    if rate is None:
                        for k, v in row_map.items():
                            if v not in ("", None) and ("rate" in k or "price" in k) and not any(ex in k for ex in ("tax_rate", "gst_rate", "cgst", "sgst", "igst", "cess", "disc", "incl", "total")):
                                cand_r = to_decimal(v)
                                if cand_r is not None:
                                    rate = cand_r
                                    break
                    disc = to_decimal(row_map.get("discount") or row_map.get("disc_amt")) or Decimal("0.00")
                    hsn = str(row_map.get("hsn_sac") or row_map.get("hsn") or row_map.get("sac") or row_map.get("hsn_code") or row_map.get("hsn_code_no") or "").strip()
                    if not hsn:
                        for k, v in row_map.items():
                            if v not in ("", None) and ("hsn" in k or "sac" in k):
                                hsn = str(v).strip()
                                break
                    tax_pct = _extract_rate_pct(
                        str(row_map.get("gst_rate") or row_map.get("tax_rate") or row_map.get("tax") or row_map.get("gst") or "")
                    )
                    if tax_pct is None and is_combined_item_tax_table:
                        row_tax_sum = Decimal("0.00")
                        for hi, hk in enumerate(headers):
                            rh = headers_raw[hi] if hi < len(headers_raw) else hk
                            if _detect_tax_type(hk.replace("_", " ")) and _is_tax_rate_header(rh, hk):
                                rv = to_decimal(row_vals[hi] if isinstance(row, list) and hi < len(row_vals) else row_map.get(hk))
                                if rv is not None and rv > Decimal("0"):
                                    row_tax_sum += rv
                        if row_tax_sum > Decimal("0"):
                            tax_pct = row_tax_sum
                    # Skip unlabeled subtotal/summary rows that only carry a trailing amount
                    if not desc and not hsn and qty is None and rate is None:
                        continue
                    line_items.append(
                        AccountingLineItem(
                            description=desc,
                            hsn_sac=hsn,
                            quantity=qty,
                            unit=parsed_unit,
                            rate=rate,
                            discount=q2(abs(disc)),
                            taxable_amount=q2(amt) if amt is not None else None,
                            tax_rate_pct=tax_pct,
                            amount=q2(amt) if amt is not None else Decimal("0.00"),
                        )
                    )

        # Aggregate item-level GST lines by (tax_type, rate_pct) across combined tables so identical item rows are summed cleanly, not collapsed
        if combined_tbl_taxes:
            agg: dict[tuple[str, Optional[Decimal]], dict[str, Decimal]] = {}
            agg_order: list[tuple[str, Optional[Decimal]]] = []
            for tl in combined_tbl_taxes:
                akey = (tl.tax_type, tl.rate_pct)
                if akey not in agg:
                    agg[akey] = {"amount": Decimal("0.00"), "base": Decimal("0.00"), "has_base": Decimal("0")}
                    agg_order.append(akey)
                agg[akey]["amount"] += tl.amount
                if tl.taxable_base is not None:
                    agg[akey]["base"] += tl.taxable_base
                    agg[akey]["has_base"] = Decimal("1")
            for akey in agg_order:
                bucket = agg[akey]
                tax_lines.append(
                    TaxLine(
                        tax_type=akey[0],
                        rate_pct=akey[1],
                        taxable_base=q2(bucket["base"]) if bucket["has_base"] > 0 else None,
                        amount=q2(bucket["amount"]),
                    )
                )

    return line_items, tax_lines, charges, discounts, round_off, table_subtotal, table_total


def _dedupe_tax_lines(tax_lines: list[TaxLine]) -> list[TaxLine]:
    """Avoid double-counting identical or summary-duplicated tax lines across tables and fields."""
    by_key: dict[tuple[str, Decimal], TaxLine] = {}
    kept: list[TaxLine] = []
    for tl in tax_lines:
        sig = (tl.tax_type, q2(tl.amount))
        existing = by_key.get(sig)
        if existing is not None:
            # Prefer entry that carries rate_pct / taxable_base metadata
            if (existing.rate_pct is None and tl.rate_pct is not None) or (
                existing.taxable_base is None and tl.taxable_base is not None
            ):
                idx = kept.index(existing)
                kept[idx] = tl
                by_key[sig] = tl
            continue
        by_key[sig] = tl
        kept.append(tl)

    # If a single tax_type has both itemized lines (with taxable_base) and an aggregate summary line equal to their sum, drop the duplicate summary line
    by_type: dict[str, list[TaxLine]] = {}
    for tl in kept:
        by_type.setdefault(tl.tax_type, []).append(tl)

    filtered: list[TaxLine] = []
    for tl in kept:
        group = by_type.get(tl.tax_type, [])
        if len(group) > 1 and tl.taxable_base is None and tl.rate_pct is None:
            others_sum = q2(sum((o.amount for o in group if o is not tl), Decimal("0.00")))
            if abs(q2(tl.amount) - others_sum) <= Decimal("0.05"):
                continue
        filtered.append(tl)
    return filtered


def _merge_tax_sources(tbl_taxes: list[TaxLine], field_taxes: list[TaxLine]) -> list[TaxLine]:
    """Combine table-extracted and field-extracted taxes without double-counting matching tax-type totals."""
    tbl_clean = _dedupe_tax_lines(tbl_taxes)
    fld_clean = _dedupe_tax_lines(field_taxes)
    if not tbl_clean:
        return fld_clean
    if not fld_clean:
        return tbl_clean

    tbl_by_type: dict[str, list[TaxLine]] = {}
    for t in tbl_clean:
        tbl_by_type.setdefault(t.tax_type, []).append(t)
    fld_by_type: dict[str, list[TaxLine]] = {}
    for f in fld_clean:
        fld_by_type.setdefault(f.tax_type, []).append(f)

    merged: list[TaxLine] = []
    seen_types: set[str] = set()
    for ttype in [t.tax_type for t in tbl_clean] + [f.tax_type for f in fld_clean]:
        if ttype in seen_types:
            continue
        seen_types.add(ttype)
        t_list = tbl_by_type.get(ttype, [])
        f_list = fld_by_type.get(ttype, [])
        if t_list and f_list:
            t_sum = q2(sum((x.amount for x in t_list), Decimal("0.00")))
            f_sum = q2(sum((x.amount for x in f_list), Decimal("0.00")))
            if abs(t_sum - f_sum) <= Decimal("0.05"):
                # Prefer itemized/base-annotated table breakdown when available, else field summary
                merged.extend(t_list if any(x.taxable_base is not None or x.rate_pct is not None for x in t_list) else f_list)
                continue
        merged.extend(t_list)
        merged.extend(f_list)
    return merged


def _strip_ocr_annotations(val: str) -> str:
    """Remove bracketed OCR placeholders and trailing signatory labels from party names."""
    cleaned = re.sub(r"\[[^\]]*\]", " ", val or "")
    cleaned = re.sub(r"(?:\s*[-,|]?\s*\bAuthori[sz]ed\s+Signatory\b\.?)+\s*$", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip(" ,;-")


def _normalize_company_for_match(name: str) -> str:
    """Normalize company/party legal suffixes, punctuation, & spaced acronyms for generic matching."""
    s = (name or "").lower()
    s = re.sub(r"\bm\s*/\s*s\.?\b", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\bpvt\s*ltd\b", " private limited ", s)
    repl = {"pvt": "private", "priv": "private", "ltd": "limited", "co": "company", "inc": "incorporated", "corp": "corporation"}
    raw_tokens = [repl.get(t, t) for t in s.split() if t]
    # Merge consecutive single-letter tokens (e.g. 'r l t' -> 'rlt')
    merged: list[str] = []
    i = 0
    while i < len(raw_tokens):
        if len(raw_tokens[i]) == 1 and raw_tokens[i].isalpha():
            j = i
            letters: list[str] = []
            while j < len(raw_tokens) and len(raw_tokens[j]) == 1 and raw_tokens[j].isalpha():
                letters.append(raw_tokens[j])
                j += 1
            if len(letters) >= 2:
                merged.append("".join(letters))
                i = j
                continue
        merged.append(raw_tokens[i])
        i += 1
    return " ".join(merged)


def _classify_voucher_provisional(
    *,
    doc_type: str,
    seller_name: str,
    seller_gstin: str,
    buyer_name: str,
    buyer_gstin: str,
    payment_mode: str,
    raw_text: str,
    client_company_name: str,
    client_company_gstin: str,
    header_company_only: bool = False,
) -> tuple[str, str, str, str]:
    """Return (voucher_type_candidate, confidence, reason, party_role_provisional)."""
    dt_l = doc_type.lower()
    raw_l = raw_text.lower()
    c_gstin = (client_company_gstin or "").strip().upper()
    c_name = (client_company_name or "").strip().lower()
    c_norm = _normalize_company_for_match(c_name)

    is_buyer = bool(
        (c_gstin and buyer_gstin and c_gstin == buyer_gstin.upper())
        or (c_name and buyer_name and c_name in buyer_name.lower())
        or (c_norm and buyer_name and c_norm in _normalize_company_for_match(buyer_name))
    )
    is_seller = bool(
        (c_gstin and seller_gstin and c_gstin == seller_gstin.upper())
        or (c_name and seller_name and c_name in seller_name.lower())
        or (c_norm and seller_name and c_norm in _normalize_company_for_match(seller_name))
    )
    if is_buyer and not is_seller:
        role_hint = "client_is_buyer"
    elif is_seller and not is_buyer:
        role_hint = "client_is_seller"
    else:
        role_hint = "unconfirmed_without_client_profile"

    # 1. Detect explicit non-invoice accounting voucher types BEFORE company buyer/seller matching,
    # so a Payment/Receipt/Contra/Journal header carrying the client's own Company Name is never misread as Sales.
    if "credit note" in dt_l or "credit note" in raw_l:
        return "Credit Note", "medium", "Document title indicates Credit Note (provisional)", role_hint
    if "debit note" in dt_l or "debit note" in raw_l:
        return "Debit Note", "medium", "Document title indicates Debit Note (provisional)", role_hint
    if "contra" in dt_l or "cash deposit" in raw_l or "cash withdrawal" in raw_l:
        return "Contra", "medium", "Cash/bank transfer cues detected (provisional)", role_hint
    has_tax_invoice_cue = "tax invoice" in dt_l or "tax invoice" in raw_l or "invoice" in dt_l
    is_explicit_receipt = "receipt voucher" in dt_l or "receipt voucher" in raw_l or "cash receipt" in dt_l or "cash receipt" in raw_l
    if ("receipt" in dt_l or "receipt voucher" in raw_l) and (
        is_explicit_receipt or not (has_tax_invoice_cue and (is_buyer or is_seller))
    ):
        return "Receipt", "medium", "Receipt cues detected (provisional)", role_hint
    if "payment" in dt_l or "payment voucher" in raw_l or "petty cash" in raw_l:
        return "Payment", "medium", "Payment voucher cues detected (provisional)", role_hint
    if "journal" in dt_l or "journal voucher" in raw_l:
        return "Journal", "medium", "Journal cues detected (provisional)", role_hint

    # 2. Only then use buyer/seller/company matching to infer Purchase or Sales on commercial/invoice docs
    has_commercial_cue = (
        "invoice" in dt_l
        or "bill" in dt_l
        or "sales" in dt_l
        or "purchase" in dt_l
        or "tax invoice" in raw_l
        or bool(buyer_name.strip() or buyer_gstin.strip())
    )
    if (c_gstin or c_name) and (not header_company_only or has_commercial_cue):
        if is_buyer and not is_seller:
            return "Purchase", "high", "Client matches buyer on invoice/voucher", "client_is_buyer"
        if is_seller and not is_buyer and has_commercial_cue:
            return "Sales", "high", "Client matches seller on invoice/voucher", "client_is_seller"

    if "invoice" in dt_l or "tax invoice" in raw_l:
        return (
            "Unknown",
            "low",
            "Invoice detected, but Purchase vs Sales depends on unconfigured client company identity",
            "unconfirmed_without_client_profile",
        )
    return "Unknown", "low", "Voucher type could not be determined without client rules", "unconfirmed_without_client_profile"


def _classify_date_role(gkey: str, label: str, section: str, is_supporting_block: bool) -> tuple[str, int]:
    """Classify a date field into a semantic role and selection priority (lower = higher priority)."""
    k = gkey.lower()
    l = label.lower()
    s = section.lower()
    if any(w in k for w in ("purchase_entry", "entry_date")) or "purchase entry" in l:
        return "purchase_entry_date", 2
    if (
        is_supporting_block
        or "check list" in s
        or "checklist" in s
        or any(w in k for w in ("inward", "checking", "received", "grn", "prepared"))
        or any(w in l for w in ("inward", "checking", "received", "prepared"))
    ):
        return "inward_checking_date", 4
    if k in ("invoice_date", "bill_date", "voucher_date") or any(w in l for w in ("invoice date", "bill date", "voucher date")):
        return "invoice_date", 1
    if is_supporting_block:
        return "inward_checking_date", 4
    return "other_date", 3


def _build_supporting_field_counter(snapshot: Optional[dict[str, Any]]) -> dict[tuple[str, str, str], int]:
    """Count (section, original_label, value) occurrences belonging to supporting_documents."""
    counts: dict[tuple[str, str, str], int] = {}
    if not isinstance(snapshot, dict):
        return counts
    for sd in snapshot.get("supporting_documents") or []:
        if not isinstance(sd, dict):
            continue
        for fld in sd.get("fields") or []:
            if not isinstance(fld, dict):
                continue
            sig = (
                str(fld.get("section") or "").strip().lower(),
                str(fld.get("original_label") or "").strip().lower(),
                _fld_str(fld),
            )
            counts[sig] = counts.get(sig, 0) + 1
    return counts


def _segment_field_blocks(
    fields: list[dict[str, Any]],
    snapshot: Optional[dict[str, Any]],
) -> list[tuple[dict[str, Any], bool]]:
    """
    Tag each field with whether it belongs to a supporting/checklist document block.
    Uses supporting_documents signatures when present, plus generic header/checklist block cues.
    """
    sup_counts = _build_supporting_field_counter(snapshot)
    has_supporting_docs = bool(sup_counts)

    # First pass: split into contiguous blocks whenever source_page changes or a new header/supplier block begins
    raw_blocks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    seen_non_header = False
    prev_page: Any = None
    _block_start_secs = ("header", "supplier details", "vendor details", "seller details", "invoice header")
    for fld in fields:
        sec_l = str(fld.get("section") or "").strip().lower()
        fld_page = fld.get("source_page")
        page_changed = fld_page is not None and prev_page is not None and fld_page != prev_page
        if (page_changed or (sec_l in _block_start_secs and seen_non_header)) and cur:
            raw_blocks.append(cur)
            cur = []
            seen_non_header = False
        elif sec_l not in _block_start_secs:
            seen_non_header = True
        if fld_page is not None:
            prev_page = fld_page
        cur.append(fld)
    if cur:
        raw_blocks.append(cur)

    tagged: list[tuple[dict[str, Any], bool]] = []
    remaining_sup = dict(sup_counts)
    for blk in raw_blocks:
        # Check if this block is a checklist / inward / supporting block by its own content
        blk_is_checklist = False
        for fld in blk:
            sec_l = str(fld.get("section") or "").strip().lower()
            gkey = _norm_key(fld)
            val_l = _fld_str(fld).lower()
            if "check list" in sec_l or "checklist" in sec_l:
                blk_is_checklist = True
                break
            if gkey in ("document_title", "title") and any(
                w in val_l for w in ("check list", "checklist", "inward", "delivery note", "challan", "purchase order")
            ):
                blk_is_checklist = True
                break

        # Also check supporting_documents multiset match if available
        if has_supporting_docs and not blk_is_checklist:
            matched_sup = 0
            for fld in blk:
                sig = (
                    str(fld.get("section") or "").strip().lower(),
                    str(fld.get("original_label") or "").strip().lower(),
                    _fld_str(fld),
                )
                if remaining_sup.get(sig, 0) > 0:
                    matched_sup += 1
            if matched_sup > 0 and matched_sup >= max(1, len(blk) // 2):
                blk_is_checklist = True
                for fld in blk:
                    sig = (
                        str(fld.get("section") or "").strip().lower(),
                        str(fld.get("original_label") or "").strip().lower(),
                        _fld_str(fld),
                    )
                    if remaining_sup.get(sig, 0) > 0:
                        remaining_sup[sig] -= 1
        elif has_supporting_docs and blk_is_checklist:
            for fld in blk:
                sig = (
                    str(fld.get("section") or "").strip().lower(),
                    str(fld.get("original_label") or "").strip().lower(),
                    _fld_str(fld),
                )
                if remaining_sup.get(sig, 0) > 0:
                    remaining_sup[sig] -= 1

        for fld in blk:
            tagged.append((fld, blk_is_checklist))
    return tagged


def interpret_and_validate_accounting(
    extracted_doc: Optional[dict[str, Any]],
    *,
    client_company_name: Optional[str] = None,
    client_company_gstin: Optional[str] = None,
    tolerance: Optional[Decimal] = None,
) -> dict[str, Any]:
    """
    Interpret raw extracted OCR output into a separate ProposedAccounting structure
    without mutating raw extraction or generating unconfirmed Dr/Cr ledger entries.
    """
    snapshot = copy.deepcopy(extracted_doc) if extracted_doc is not None else None
    c_name = client_company_name if client_company_name is not None else os.getenv("CLIENT_COMPANY_NAME", "")
    c_gstin = client_company_gstin if client_company_gstin is not None else os.getenv("CLIENT_COMPANY_GSTIN", "")
    tol = tolerance if tolerance is not None else (
        to_decimal(os.getenv("ACCOUNTING_RECON_TOLERANCE", "0.50")) or Decimal("0.50")
    )

    doc_type, fields, tables, raw_text = _flatten_doc(snapshot)

    date_candidates: list[dict[str, Any]] = []
    voucher_number = ""
    reference_number = ""
    payment_mode = ""
    seller_name = ""
    seller_gstin = ""
    supporting_header_name = ""
    has_explicit_seller_field = False
    buyer_name = ""
    buyer_gstin = ""
    generic_party = ""
    generic_gstin = ""
    amount_in_words = ""
    amount_in_words_candidates: list[tuple[int, str]] = []
    field_subtotal: Optional[Decimal] = None
    field_total: Optional[Decimal] = None
    field_round_off: Optional[Decimal] = None
    supporting_round_off: Optional[Decimal] = None
    field_taxes: list[TaxLine] = []
    field_tax_rates: dict[str, Decimal] = {}
    field_charges: list[ChargeOrDiscount] = []
    field_discounts: list[ChargeOrDiscount] = []
    errors: list[str] = []
    warnings: list[str] = []
    escalation_reasons: list[str] = []

    tagged_fields = _segment_field_blocks(fields, snapshot)

    for fld, is_supporting_block in tagged_fields:
        gkey = _norm_key(fld)
        sec = str(fld.get("section") or "").lower()
        orig_label = str(fld.get("original_label") or gkey)
        val = _fld_str(fld)
        if not val:
            continue

        if any(w in gkey for w in ("date", "dated")) and "no" not in gkey and "number" not in gkey and "due" not in gkey:
            iso, ok = normalize_date_str(val)
            if ok and iso:
                sem_role, prio = _classify_date_role(gkey, orig_label, sec, is_supporting_block)
                # Keep distinct (date, semantic_role) evidence
                if not any(dc["date"] == iso and dc["semantic_role"] == sem_role for dc in date_candidates):
                    date_candidates.append({
                        "date": iso,
                        "semantic_role": sem_role,
                        "priority": prio,
                        "label": orig_label,
                        "section": str(fld.get("section") or ""),
                        "source_role": "supporting" if is_supporting_block else "primary",
                    })
            continue

        if gkey in (
            "invoice_no",
            "invoice_number",
            "tax_invoice_no",
            "tax_invoice_number",
            "gst_invoice_no",
            "gst_invoice_number",
            "inv_no",
            "inv_number",
            "voucher_no",
            "voucher_number",
            "bill_no",
            "bill_number",
            "receipt_no",
            "cash_memo_no",
        ):
            if not voucher_number or not is_supporting_block:
                if not voucher_number:
                    voucher_number = val
                elif not is_supporting_block:
                    voucher_number = val
            continue

        if any(w in gkey for w in ("reference", "refrence", "cheque_no", "utr", "order_no")):
            if not reference_number:
                reference_number = val
            continue

        if "payment" in gkey and ("mode" in gkey or "terms" in gkey):
            if not payment_mode:
                payment_mode = val
            continue

        if "amount" in gkey and "word" in gkey and "tax" not in gkey:
            prio = 1 if any(w in gkey for w in ("chargeable", "bill", "total", "grand", "net", "invoice")) else 2
            amount_in_words_candidates.append((prio, val))
            continue

        sec_norm = re.sub(r"[^a-z0-9]+", " ", sec).strip()
        is_buyer_sec = any(
            b in sec_norm
            for b in ("buyer", "customer", "billing", "billed to", "bill to", "consignee", "shipped to", "ship to", "receiver", "recipient")
        )
        if "gstin" in gkey:
            g_up = val.upper()
            if is_buyer_sec or "buyer" in gkey or "customer" in gkey:
                buyer_gstin = _pick_preferred_gstin(buyer_gstin, g_up)
            elif "seller" in sec_norm or "supplier" in sec_norm or "seller" in gkey or "supplier" in gkey:
                seller_gstin = _pick_preferred_gstin(seller_gstin, g_up)
            elif not is_supporting_block and ("header" in sec_norm or not generic_gstin):
                seller_gstin = _pick_preferred_gstin(seller_gstin, g_up)
            else:
                generic_gstin = _pick_preferred_gstin(generic_gstin, g_up)
            continue

        if any(w in gkey for w in ("party", "paid_to", "received_from", "payee")) and not any(
            ex in gkey for ex in ("contact", "person", "phone", "mobile", "email", "dc_no", "gstin", "address")
        ):
            clean_party_val = _strip_ocr_annotations(val)
            if clean_party_val and not is_buyer_sec and not _is_numeric_only_party(clean_party_val) and not generic_party:
                generic_party = clean_party_val
            elif clean_party_val and is_buyer_sec and not _is_numeric_only_party(clean_party_val) and not buyer_name:
                buyer_name = clean_party_val
            continue

        _gkey_tokens = set(gkey.split("_"))
        _non_name_attr = (
            bool(_gkey_tokens & {"ref", "reference", "state", "code", "phone", "mobile", "email", "pan", "pin", "pincode", "contact", "person", "bank", "account", "ifsc", "swift", "branch"})
            or ("address" in _gkey_tokens and "name" not in _gkey_tokens)
        )
        if (
            is_buyer_sec
            and (gkey == "name" or gkey.endswith("_name"))
            and not any(ex in gkey for ex in ("state_name", "bank_name", "branch_name"))
            and not _non_name_attr
        ):
            clean_buyer_val = _strip_ocr_annotations(val)
            if clean_buyer_val and not _is_numeric_only_party(clean_buyer_val) and not buyer_name:
                buyer_name = clean_buyer_val
            continue
        if any(w in gkey for w in ("supplier", "seller", "vendor", "company_name", "from")) and not _non_name_attr:
            is_explicit_seller_key = any(w in gkey for w in ("supplier", "seller", "vendor"))
            clean_seller_val = _strip_ocr_annotations(val)
            if clean_seller_val and not _is_numeric_only_party(clean_seller_val):
                if is_supporting_block and not is_explicit_seller_key:
                    # Supporting checklist Header company_name is internal receiver, not invoice seller
                    if not supporting_header_name:
                        supporting_header_name = clean_seller_val
                elif not seller_name or (not is_supporting_block and is_explicit_seller_key):
                    seller_name = clean_seller_val
            if is_explicit_seller_key:
                has_explicit_seller_field = True
            continue

        if (
            any(w in gkey for w in ("buyer", "customer", "consignee"))
            or gkey.startswith("bill_to")
            or gkey.startswith("billed_to")
        ) and "total" not in gkey and "amount" not in gkey and not _non_name_attr:
            clean_buyer_val = _strip_ocr_annotations(val)
            if clean_buyer_val and not _is_numeric_only_party(clean_buyer_val) and not buyer_name:
                buyer_name = clean_buyer_val
            continue

        if "round" in gkey and "off" in gkey:
            d = to_decimal(val)
            if d is not None:
                if d > Decimal("0.00") and _is_negative_round_off_label(str(fld.get("original_label") or ""), gkey):
                    d = -d
                if is_supporting_block:
                    if supporting_round_off is None:
                        supporting_round_off = d
                elif field_round_off is None:
                    field_round_off = d
            continue

        cd_kind = _classify_charge_or_discount(gkey.replace("_", " "))
        if cd_kind:
            d = to_decimal(val)
            if d is not None:
                lbl = str(fld.get("original_label") or gkey)
                if cd_kind == "discount":
                    field_discounts.append(ChargeOrDiscount(label=lbl, amount=q2(abs(d))))
                else:
                    field_charges.append(ChargeOrDiscount(label=lbl, amount=q2(d)))
            continue

        ttype = _detect_tax_type(str(fld.get("original_label") or gkey.replace("_", " ")))
        if ttype:
            orig_tax_lbl = str(fld.get("original_label") or "")
            is_rate_only_field = ("%" in val) or any(w in gkey.split("_") for w in ("rate", "pct", "percentage")) or "rate" in orig_tax_lbl.lower()
            if is_rate_only_field:
                r_pct = _extract_rate_pct(val) or to_decimal(val)
                if r_pct is not None and Decimal("0") < r_pct <= Decimal("28"):
                    field_tax_rates.setdefault(ttype, q2(r_pct))
                continue
            d = to_decimal(val)
            if d is not None:
                field_taxes.append(
                    TaxLine(
                        tax_type=ttype,
                        rate_pct=_extract_rate_pct(orig_tax_lbl) or field_tax_rates.get(ttype),
                        amount=q2(d),
                    )
                )
            continue

        if any(w in gkey for w in ("taxable_value", "taxable_amount", "subtotal", "sub_total", "before_tax")):
            d = to_decimal(val)
            if d is not None:
                field_subtotal = d
            continue

        if gkey in (
            "total_amount",
            "total",
            "grand_total",
            "net_amount",
            "invoice_total",
            "invoice_amount",
            "bill_amount",
            "bill_total",
            "total_invoice_value",
            "final_amount",
            "net_payable",
        ):
            d = to_decimal(val)
            if d is not None:
                field_total = d
            continue

    line_items, tbl_taxes, tbl_charges, tbl_discounts, tbl_round_off, tbl_subtotal, tbl_total = _parse_tables(tables)

    for ft in field_taxes:
        if ft.rate_pct is None and ft.tax_type in field_tax_rates:
            ft.rate_pct = field_tax_rates[ft.tax_type]
    tax_lines = _merge_tax_sources(tbl_taxes, field_taxes)
    # Propagate uniform single-slab line-item tax rate onto TaxLines missing explicit rate_pct
    distinct_item_slabs = {li.tax_rate_pct for li in line_items if li.tax_rate_pct is not None and li.tax_rate_pct > Decimal("0")}
    if len(distinct_item_slabs) == 1 and tax_lines:
        slab = next(iter(distinct_item_slabs))
        has_intra = any(t.tax_type in ("CGST", "SGST", "UTGST") for t in tax_lines)
        has_igst = any(t.tax_type == "IGST" for t in tax_lines)
        for tl in tax_lines:
            if tl.rate_pct is None:
                if tl.tax_type in ("CGST", "SGST", "UTGST") and has_intra and not has_igst:
                    tl.rate_pct = q2(slab / Decimal("2"))
                elif tl.tax_type == "IGST" and has_igst and not has_intra:
                    tl.rate_pct = q2(slab)

    # Fallback: extract non-buyer seller GSTIN from raw_text if absent from structured fields
    if not seller_gstin and not generic_gstin and raw_text:
        for gm in re.finditer(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", raw_text.upper()):
            g_cand = gm.group(0)
            if g_cand != (buyer_gstin or "").upper() and g_cand != (c_gstin or "").upper():
                if validate_gstin_structure(g_cand).is_structurally_valid:
                    seller_gstin = g_cand
                    break

    charges = tbl_charges + field_charges
    discounts = tbl_discounts + field_discounts
    eff_field_ro = field_round_off if field_round_off is not None else supporting_round_off
    round_off = q2((tbl_round_off or Decimal("0.00")) + (eff_field_ro or Decimal("0.00")))

    total_tax = q2(sum((t.amount for t in tax_lines), Decimal("0.00")))
    total_charges = q2(sum((c.amount for c in charges), Decimal("0.00")))
    total_discount = q2(sum((d.amount for d in discounts), Decimal("0.00")))

    line_items_sum = q2(sum((li.amount for li in line_items), Decimal("0.00"))) if line_items else None
    if field_subtotal is not None and line_items_sum is not None and abs(field_subtotal - line_items_sum) <= Decimal("0.50"):
        subtotal_taxable = field_subtotal
    else:
        subtotal_taxable = tbl_subtotal if tbl_subtotal is not None else (field_subtotal if field_subtotal is not None else line_items_sum)
    if subtotal_taxable is not None:
        subtotal_taxable = q2(subtotal_taxable)

    total_amount = field_total if field_total is not None else tbl_total
    if total_amount is not None:
        total_amount = q2(total_amount)

    # Deduplicate OCR-corrupted generic_gstin when it is just a near-OCR variant of seller_gstin
    if generic_gstin and seller_gstin and generic_gstin != seller_gstin and _is_near_gstin_ocr_variant(seller_gstin, generic_gstin):
        if validate_gstin_structure(seller_gstin).is_structurally_valid or not validate_gstin_structure(generic_gstin).is_structurally_valid:
            generic_gstin = ""
        elif validate_gstin_structure(generic_gstin).is_structurally_valid:
            seller_gstin = generic_gstin
            generic_gstin = ""

    # Validate GSTINs structurally (separate from GST eligibility)
    gstin_validations: list[GSTINValidation] = []
    for g in {x for x in (seller_gstin, buyer_gstin, generic_gstin) if x}:
        gv = validate_gstin_structure(g)
        gstin_validations.append(gv)
        if not gv.is_structurally_valid:
            sug = _suggest_valid_gstin_ocr_repair(gv.gstin)
            sug_note = f" (Suggested valid GSTIN: {sug} — verify & update in Extraction & Review)" if sug else ""
            errors.append(f"Invalid GSTIN structure ({gv.gstin}): {gv.reason}{sug_note}")

    # Select best amount_in_words candidate: explicit bill/chargeable total over generic 'Amount (in words)'
    if amount_in_words_candidates:
        amount_in_words_candidates.sort(key=lambda x: x[0])
        best_prio = amount_in_words_candidates[0][0]
        amount_in_words = amount_in_words_candidates[0][1]
        if total_amount is not None:
            for prio, cand_val in amount_in_words_candidates:
                if prio == best_prio:
                    p_dec = parse_indian_amount_in_words(cand_val)
                    if p_dec is not None and abs(p_dec - total_amount) <= Decimal("0.01"):
                        amount_in_words = cand_val
                        break

    # Parse amount_in_words and cross-check (or recover total_amount when OCR only extracted amount in words)
    words_parsed = parse_indian_amount_in_words(amount_in_words) if amount_in_words else None
    if total_amount is None and words_parsed is not None:
        total_amount = q2(words_parsed)
    if amount_in_words and words_parsed is None:
        warnings.append(f"Could not parse amount_in_words: '{amount_in_words}'")
    elif words_parsed is not None and total_amount is not None:
        if abs(words_parsed - total_amount) > Decimal("0.01"):
            errors.append(
                f"Amount mismatch: numeric total ({total_amount}) != amount_in_words ({words_parsed})"
            )
            escalation_reasons.append("amount_in_words_mismatch")

    # Arithmetic reconciliation
    reconciliation: dict[str, Any] = {
        "tolerance": str(q2(tol)),
        "status": "not_checked",
        "expected_total": None,
        "actual_total": str(total_amount) if total_amount is not None else None,
        "difference": None,
    }
    if subtotal_taxable is not None and total_amount is not None:
        effective_charges = _effective_charges_for_reconciliation(subtotal_taxable, total_charges, line_items_sum, tol)
        expected_total = q2(subtotal_taxable + total_tax + effective_charges - total_discount + round_off)
        diff = q2(abs(expected_total - total_amount))
        reconciliation.update(
            {
                "expected_total": str(expected_total),
                "difference": str(diff),
                "status": "matched" if diff <= tol else "mismatch",
            }
        )
        if diff > tol:
            errors.append(
                f"Arithmetic mismatch: subtotal({subtotal_taxable}) + tax({total_tax}) + charges({effective_charges}) "
                f"- discount({total_discount}) + round_off({round_off}) = {expected_total}, but total is {total_amount}"
            )
            escalation_reasons.append("arithmetic_reconciliation_mismatch")
        elif diff > Decimal("0.00"):
            warnings.append(f"Minor rounding difference of {diff} within tolerance ({tol})")

    if line_items_sum is not None and subtotal_taxable is not None and abs(line_items_sum - subtotal_taxable) > tol:
        warnings.append(f"Line items sum ({line_items_sum}) differs from subtotal ({subtotal_taxable})")

    if total_amount is None:
        errors.append("Missing total_amount")
        escalation_reasons.append("missing_total_amount")

    has_inward_supporting = isinstance(snapshot, dict) and any(
        "inward" in str(sd.get("role") or sd.get("document_type") or "").lower()
        for sd in (snapshot.get("supporting_documents") or [])
        if isinstance(sd, dict)
    )
    is_client_supporting_header = bool(
        c_name
        and supporting_header_name
        and _normalize_company_for_match(c_name)
        and _normalize_company_for_match(c_name) in _normalize_company_for_match(supporting_header_name)
    )
    if (
        not seller_name
        and supporting_header_name
        and not buyer_name
        and not has_inward_supporting
        and not is_client_supporting_header
    ):
        seller_name = supporting_header_name

    # Recover OCR-clipped leading characters in header company_name using full "For <COMPANY>" signature line
    if seller_name and not has_explicit_seller_field and raw_text:
        s_low = seller_name.strip().lower()
        for m_for in re.finditer(r"(?im)^\s*for\s+([A-Z][A-Za-z0-9&.,' \-]{3,60})\s*$", raw_text):
            cand_full = _strip_ocr_annotations(m_for.group(1))
            if not cand_full:
                continue
            c_low = cand_full.lower()
            if (
                len(cand_full) > len(seller_name.strip())
                and s_low in c_low
                and not (c_name and _normalize_company_for_match(c_name) in _normalize_company_for_match(cand_full))
            ):
                seller_name = cand_full
                break
    if (
        has_inward_supporting
        and seller_name
        and not buyer_name
        and supporting_header_name
        and supporting_header_name.strip().lower() != seller_name.strip().lower()
    ):
        buyer_name = supporting_header_name

    # Semantic date selection: prefer primary invoice_date over purchase_entry_date over inward_checking_date
    sorted_dates = sorted(
        date_candidates,
        key=lambda dc: (dc["priority"], 0 if dc["source_role"] == "primary" else 1),
    )
    distinct_dates: list[str] = []
    for dc in sorted_dates:
        if dc["date"] not in distinct_dates:
            distinct_dates.append(dc["date"])

    voucher_date = distinct_dates[0] if distinct_dates else None
    date_conflict_requires_decision = len(distinct_dates) > 1
    if voucher_date is None:
        warnings.append("Missing or unparsed voucher_date")
        escalation_reasons.append("missing_voucher_date")
    elif date_conflict_requires_decision:
        desc_parts = [f"{dc['label']} ({dc['date']})" for dc in sorted_dates[:4]]
        warnings.append(
            f"Conflicting dates detected ({'; '.join(desc_parts)}); confirm governing accounting date"
        )

    vtype_cand, conf, reason, role_prov = _classify_voucher_provisional(
        doc_type=doc_type,
        seller_name=seller_name,
        seller_gstin=seller_gstin or generic_gstin,
        buyer_name=buyer_name,
        buyer_gstin=buyer_gstin,
        payment_mode=payment_mode,
        raw_text=raw_text,
        client_company_name=c_name,
        client_company_gstin=c_gstin,
        header_company_only=(bool(seller_name) and not has_explicit_seller_field),
    )
    if vtype_cand == "Unknown" or role_prov == "unconfirmed_without_client_profile":
        warnings.append("Voucher classification and party role are provisional pending confirmed client accounting rules")

    # Determine counterparty for duplicate detection/preview
    if role_prov == "client_is_buyer":
        counterparty_name = (seller_name if not (c_name and seller_name and c_name.lower() in seller_name.lower()) else "") or generic_party
        counterparty_gstin = seller_gstin or generic_gstin
    elif role_prov == "client_is_seller":
        counterparty_name = buyer_name or generic_party
        counterparty_gstin = buyer_gstin
    else:
        non_client_seller = "" if (c_name and seller_name and c_name.lower() in seller_name.lower()) else seller_name
        counterparty_name = generic_party or non_client_seller or buyer_name or seller_name
        counterparty_gstin = seller_gstin or generic_gstin or buyer_gstin

    needs_escalation = len(escalation_reasons) > 0
    review_required = bool(errors or warnings or needs_escalation or vtype_cand == "Unknown")

    model = ProposedAccounting(
        voucher_type_candidate=vtype_cand,
        classification_confidence=conf,
        classification_reason=reason,
        party_role_provisional=role_prov,
        dr_cr_status="unconfirmed_pending_client_rules",
        ledger_entries=[],
        voucher_date=voucher_date,
        alternate_dates=distinct_dates[1:],
        date_candidates=[{k: v for k, v in dc.items() if k != "priority"} for dc in sorted_dates],
        date_conflict_requires_decision=date_conflict_requires_decision,
        voucher_number=voucher_number,
        reference_number=reference_number,
        payment_mode=payment_mode,
        seller_name=seller_name,
        seller_gstin=seller_gstin or generic_gstin,
        buyer_name=buyer_name,
        buyer_gstin=buyer_gstin,
        counterparty_name=counterparty_name,
        counterparty_gstin=counterparty_gstin,
        line_items=line_items,
        tax_lines=tax_lines,
        additional_charges=charges,
        discounts=discounts,
        round_off=round_off,
        subtotal_taxable=subtotal_taxable,
        total_tax=total_tax,
        total_charges=total_charges,
        total_discount=total_discount,
        total_amount=total_amount,
        amount_in_words=amount_in_words,
        amount_in_words_parsed=words_parsed,
        gstin_validations=gstin_validations,
        reconciliation=reconciliation,
        validation_errors=errors,
        validation_warnings=warnings,
        needs_escalation=needs_escalation,
        escalation_reasons=escalation_reasons,
        review_required=review_required,
    )
    return model.model_dump(mode="json")


def revalidate_proposed_accounting(
    edited_data: dict[str, Any],
    *,
    client_company_name: Optional[str] = None,
    client_company_gstin: Optional[str] = None,
    tolerance: Optional[Decimal] = None,
) -> dict[str, Any]:
    """
    Re-validate an edited ProposedAccounting dictionary using Decimal arithmetic,
    preserving dr_cr_status='unconfirmed_pending_client_rules' and empty ledger_entries.
    """
    data = copy.deepcopy(edited_data or {})
    c_name = client_company_name if client_company_name is not None else os.getenv("CLIENT_COMPANY_NAME", "")
    c_gstin = client_company_gstin if client_company_gstin is not None else os.getenv("CLIENT_COMPANY_GSTIN", "")
    tol = tolerance if tolerance is not None else (
        to_decimal(os.getenv("ACCOUNTING_RECON_TOLERANCE", "0.50")) or Decimal("0.50")
    )

    line_items: list[AccountingLineItem] = []
    for li in data.get("line_items") or []:
        if not isinstance(li, dict):
            continue
        amt = to_decimal(li.get("amount"))
        qty = to_decimal(li.get("quantity"))
        rate = to_decimal(li.get("rate"))
        disc = to_decimal(li.get("discount")) or Decimal("0.00")
        taxable = to_decimal(li.get("taxable_amount"))
        tax_pct = to_decimal(li.get("tax_rate_pct"))
        desc = str(li.get("description") or "").strip()
        hsn = str(li.get("hsn_sac") or "").strip()
        unit = str(li.get("unit") or "").strip()
        if not desc and amt is None and qty is None and rate is None:
            continue
        line_items.append(
            AccountingLineItem(
                description=desc,
                hsn_sac=hsn,
                quantity=qty,
                unit=unit,
                rate=rate,
                discount=q2(abs(disc)),
                taxable_amount=q2(taxable) if taxable is not None else (q2(amt) if amt is not None else None),
                tax_rate_pct=tax_pct,
                amount=q2(amt) if amt is not None else Decimal("0.00"),
            )
        )

    tax_lines: list[TaxLine] = []
    for tl in data.get("tax_lines") or []:
        if not isinstance(tl, dict):
            continue
        amt = to_decimal(tl.get("amount"))
        ttype = str(tl.get("tax_type") or "OTHER_TAX").strip().upper()
        if amt is None and not ttype:
            continue
        tax_lines.append(
            TaxLine(
                tax_type=ttype or "OTHER_TAX",
                rate_pct=to_decimal(tl.get("rate_pct")),
                taxable_base=q2(to_decimal(tl.get("taxable_base"))) if to_decimal(tl.get("taxable_base")) is not None else None,
                amount=q2(amt) if amt is not None else Decimal("0.00"),
            )
        )

    charges: list[ChargeOrDiscount] = []
    for ch in data.get("additional_charges") or []:
        if not isinstance(ch, dict):
            continue
        lbl = str(ch.get("label") or "").strip()
        amt = to_decimal(ch.get("amount"))
        if not lbl and amt is None:
            continue
        charges.append(ChargeOrDiscount(label=lbl or "Charge", amount=q2(amt) if amt is not None else Decimal("0.00")))

    discounts: list[ChargeOrDiscount] = []
    for dc in data.get("discounts") or []:
        if not isinstance(dc, dict):
            continue
        lbl = str(dc.get("label") or "").strip()
        amt = to_decimal(dc.get("amount"))
        if not lbl and amt is None:
            continue
        discounts.append(ChargeOrDiscount(label=lbl or "Discount", amount=q2(abs(amt)) if amt is not None else Decimal("0.00")))

    round_off = q2(to_decimal(data.get("round_off")) or Decimal("0.00"))
    total_tax = q2(sum((t.amount for t in tax_lines), Decimal("0.00")))
    total_charges = q2(sum((c.amount for c in charges), Decimal("0.00")))
    total_discount = q2(sum((d.amount for d in discounts), Decimal("0.00")))

    line_items_sum = q2(sum((li.amount for li in line_items), Decimal("0.00"))) if line_items else None
    sub_dec = to_decimal(data.get("subtotal_taxable"))
    subtotal_taxable = q2(sub_dec) if sub_dec is not None else line_items_sum

    tot_dec = to_decimal(data.get("total_amount"))
    total_amount = q2(tot_dec) if tot_dec is not None else None

    raw_date = str(data.get("voucher_date") or "").strip()
    voucher_date: Optional[str] = None
    errors: list[str] = []
    warnings: list[str] = []
    if raw_date:
        iso, ok = normalize_date_str(raw_date)
        if ok and iso:
            voucher_date = iso
        else:
            errors.append(f"Invalid voucher_date format: '{raw_date}'")
    else:
        errors.append("Missing voucher_date")

    seller_name = str(data.get("seller_name") or "").strip()
    seller_gstin = str(data.get("seller_gstin") or "").strip().upper()
    buyer_name = str(data.get("buyer_name") or "").strip()
    buyer_gstin = str(data.get("buyer_gstin") or "").strip().upper()
    counterparty_name = str(data.get("counterparty_name") or "").strip() or seller_name or buyer_name
    counterparty_gstin = str(data.get("counterparty_gstin") or "").strip().upper() or seller_gstin or buyer_gstin

    gstin_validations: list[GSTINValidation] = []
    for g in {x for x in (seller_gstin, buyer_gstin, counterparty_gstin) if x}:
        gv = validate_gstin_structure(g)
        gstin_validations.append(gv)
        if not gv.is_structurally_valid:
            errors.append(f"Invalid GSTIN structure ({gv.gstin}): {gv.reason}")

    amount_in_words = str(data.get("amount_in_words") or "").strip()
    words_parsed = parse_indian_amount_in_words(amount_in_words) if amount_in_words else None
    if amount_in_words and words_parsed is None:
        warnings.append(f"Could not parse amount_in_words: '{amount_in_words}'")
    elif words_parsed is not None and total_amount is not None and abs(words_parsed - total_amount) > Decimal("0.01"):
        errors.append(f"Amount mismatch: numeric total ({total_amount}) != amount_in_words ({words_parsed})")

    if total_amount is None:
        errors.append("Missing total_amount")

    reconciliation: dict[str, Any] = {
        "tolerance": str(q2(tol)),
        "status": "not_checked",
        "expected_total": None,
        "actual_total": str(total_amount) if total_amount is not None else None,
        "difference": None,
    }
    if subtotal_taxable is not None and total_amount is not None:
        effective_charges = _effective_charges_for_reconciliation(subtotal_taxable, total_charges, line_items_sum, tol)
        expected_total = q2(subtotal_taxable + total_tax + effective_charges - total_discount + round_off)
        diff = q2(abs(expected_total - total_amount))
        reconciliation.update(
            {
                "expected_total": str(expected_total),
                "difference": str(diff),
                "status": "matched" if diff <= tol else "mismatch",
            }
        )
        if diff > tol:
            errors.append(
                f"Arithmetic mismatch: subtotal({subtotal_taxable}) + tax({total_tax}) + charges({effective_charges}) "
                f"- discount({total_discount}) + round_off({round_off}) = {expected_total}, but total is {total_amount}"
            )
        elif diff > Decimal("0.00"):
            warnings.append(f"Minor rounding difference of {diff} within tolerance ({tol})")

    if line_items_sum is not None and subtotal_taxable is not None and abs(line_items_sum - subtotal_taxable) > tol:
        warnings.append(f"Line items sum ({line_items_sum}) differs from subtotal ({subtotal_taxable})")

    vtype_cand = str(data.get("voucher_type_candidate") or "Unknown").strip() or "Unknown"
    role_prov = str(data.get("party_role_provisional") or "unconfirmed_without_client_profile").strip()
    conf = str(data.get("classification_confidence") or "medium").strip()
    reason = str(data.get("classification_reason") or "").strip()
    if c_gstin or c_name:
        if (c_gstin and buyer_gstin == c_gstin.upper()) or (c_name and c_name.lower() in buyer_name.lower()):
            role_prov = "client_is_buyer"
        elif (c_gstin and seller_gstin == c_gstin.upper()) or (c_name and c_name.lower() in seller_name.lower()):
            role_prov = "client_is_seller"

    if vtype_cand == "Unknown" or role_prov == "unconfirmed_without_client_profile":
        warnings.append("Voucher classification and party role are provisional pending confirmed client accounting rules")

    dup_warnings = list(data.get("accounting_duplicate_warnings") or [])
    if dup_warnings:
        warnings.append("Possible accounting duplicate detected; verify before approval")

    review_required = bool(errors or warnings or vtype_cand == "Unknown")

    model = ProposedAccounting(
        voucher_type_candidate=vtype_cand,
        classification_confidence=conf,
        classification_reason=reason or "Reviewed/edited by user",
        party_role_provisional=role_prov,
        dr_cr_status="unconfirmed_pending_client_rules",
        ledger_entries=[],
        voucher_date=voucher_date,
        alternate_dates=list(data.get("alternate_dates") or []),
        voucher_number=str(data.get("voucher_number") or "").strip(),
        reference_number=str(data.get("reference_number") or "").strip(),
        payment_mode=str(data.get("payment_mode") or "").strip(),
        seller_name=seller_name,
        seller_gstin=seller_gstin,
        buyer_name=buyer_name,
        buyer_gstin=buyer_gstin,
        counterparty_name=counterparty_name,
        counterparty_gstin=counterparty_gstin,
        line_items=line_items,
        tax_lines=tax_lines,
        additional_charges=charges,
        discounts=discounts,
        round_off=round_off,
        subtotal_taxable=subtotal_taxable,
        total_tax=total_tax,
        total_charges=total_charges,
        total_discount=total_discount,
        total_amount=total_amount,
        amount_in_words=amount_in_words,
        amount_in_words_parsed=words_parsed,
        notes=str(data.get("notes") or "").strip(),
        gstin_validations=gstin_validations,
        reconciliation=reconciliation,
        accounting_duplicate_warnings=dup_warnings,
        validation_errors=errors,
        validation_warnings=warnings,
        needs_escalation=False,
        escalation_reasons=[],
        review_required=review_required,
    )
    return model.model_dump(mode="json")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _norm_party_token(gstin: str, name: str) -> str:
    if gstin and gstin.strip():
        return f"gstin:{gstin.strip().upper()}"
    return f"name:{re.sub(r'[^a-z0-9]+', '', (name or '').lower())}"


def check_accounting_duplicate(
    proposed_accounting: dict[str, Any],
    *,
    voucher_id: str,
    file_id: str = "",
    index_path: Path = ACCOUNTING_INDEX_FILE,
    register: bool = True,
) -> dict[str, Any]:
    """
    Detect potential duplicate accounting transactions as a warning only.
    Never automatically rejects or deletes records.
    """
    vdate = (proposed_accounting.get("voucher_date") or "").strip()
    total = proposed_accounting.get("total_amount")
    vnum = re.sub(r"[^a-z0-9]+", "", (proposed_accounting.get("voucher_number") or "").lower())
    party_tok = _norm_party_token(
        proposed_accounting.get("counterparty_gstin") or "",
        proposed_accounting.get("counterparty_name") or "",
    )

    if not vdate or total in (None, "") or (not vnum and party_tok == "name:"):
        return {"is_duplicate_accounting": False, "warnings": [], "fingerprint": None}

    total_str = str(q2(to_decimal(total) or Decimal("0.00")))
    fingerprint = f"{party_tok}|{vnum}|{vdate}|{total_str}"

    with _ACC_LOCK:
        entries: list[dict[str, Any]] = []
        if index_path.exists():
            entries = json.loads(index_path.read_text(encoding="utf-8"))

        matches = [
            e
            for e in entries
            if e.get("fingerprint") == fingerprint
            and e.get("voucher_id") != voucher_id
            and (not file_id or e.get("file_id") != file_id)
        ]

        if register and not any(e.get("voucher_id") == voucher_id and e.get("fingerprint") == fingerprint for e in entries):
            entries.append(
                {
                    "voucher_id": voucher_id,
                    "file_id": file_id,
                    "fingerprint": fingerprint,
                    "voucher_date": vdate,
                    "voucher_number": proposed_accounting.get("voucher_number") or "",
                    "total_amount": total_str,
                    "counterparty": proposed_accounting.get("counterparty_name") or proposed_accounting.get("counterparty_gstin") or "",
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            _atomic_write_json(index_path, entries)

    warnings = [
        {
            "type": "possible_accounting_duplicate",
            "matched_voucher_id": m.get("voucher_id"),
            "matched_file_id": m.get("file_id"),
            "fingerprint": fingerprint,
            "message": f"Possible duplicate transaction matching voucher {m.get('voucher_id')} ({vdate}, {total_str})",
        }
        for m in matches
    ]
    return {
        "is_duplicate_accounting": len(warnings) > 0,
        "warnings": warnings,
        "fingerprint": fingerprint,
    }
