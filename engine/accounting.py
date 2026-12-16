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
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    s = re.sub(r"(?i)^(rs\.?|inr|₹)\s*", "", s)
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


def _flatten_doc(extracted_doc: Optional[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], str]:
    """Read-only extraction of document_type, fields, tables, and raw_text without mutating input."""
    if not extracted_doc or not isinstance(extracted_doc, dict):
        return "Unknown", [], [], ""
    pages = extracted_doc.get("pages")
    # If already consolidated by transaction_grouping, preserve primary document fields & avoid duplicate supporting amounts
    if "primary_role" in extracted_doc and "supporting_documents" in extracted_doc:
        raw_parts = [str((p.get("raw_ocr") or {}).get("raw_text") or "") for p in (pages or []) if isinstance(p, dict)]
        return (
            str(extracted_doc.get("document_type") or "Unknown"),
            list(extracted_doc.get("fields") or []),
            list(extracted_doc.get("tables") or []),
            "\n".join(rp for rp in raw_parts if rp),
        )
    if isinstance(pages, list) and pages:
        doc_type = str(pages[0].get("document_type") or extracted_doc.get("document_type") or "Unknown")
        fields: list[dict[str, Any]] = []
        tables: list[dict[str, Any]] = []
        raw_parts: list[str] = []
        for p in pages:
            fields.extend(p.get("fields") or [])
            tables.extend(p.get("tables") or [])
            rt = (p.get("raw_ocr") or {}).get("raw_text") or ""
            if rt:
                raw_parts.append(str(rt))
        return doc_type, fields, tables, "\n".join(raw_parts)

    return (
        str(extracted_doc.get("document_type") or "Unknown"),
        list(extracted_doc.get("fields") or []),
        list(extracted_doc.get("tables") or []),
        str((extracted_doc.get("raw_ocr") or {}).get("raw_text") or ""),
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
    if "sgst" in l or "utgst" in l or "state tax" in l:
        return "SGST"
    if "igst" in l or "integrated tax" in l:
        return "IGST"
    if "cess" in l:
        return "CESS"
    if "tcs" in l:
        return "TCS"
    if "gst" in l or "tax" in l:
        if "taxable" in l or "tax id" in l or "gstin" in l or "invoice" in l:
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

    for tbl in tables:
        headers_raw = [str(h or "").strip() for h in (tbl.get("headers") or [])]
        headers = [to_snake_case(h) for h in headers_raw]
        rows = tbl.get("rows") or []
        tname = str(tbl.get("table_name") or "").lower()

        is_tax_table = "tax" in tname or any("taxable" in h or "central_tax" in h or "cgst" in h or "igst" in h for h in headers)

        for row in rows:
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
                    round_off = (round_off or Decimal("0.00")) + r_amt
                continue

            has_item_specs = any(
                str(row_map.get(k) or "").strip() != ""
                for k in ("hsn", "hsn_sac", "sac", "qty", "quantity", "rate", "rate_per_qty", "unit_rate")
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
                if amt is not None:
                    desc = str(row_map.get("description_of_goods") or row_map.get("particulars") or row_map.get("description") or row_text).strip()
                    if cd_kind == "discount":
                        discounts.append(ChargeOrDiscount(label=desc, amount=q2(abs(amt))))
                    else:
                        charges.append(ChargeOrDiscount(label=desc, amount=q2(amt)))
                continue

            if is_tax_table:
                if "total" in row_l:
                    tv = to_decimal(row_map.get("taxable_value") or row_map.get("taxable_amount"))
                    if tv is not None and table_subtotal is None:
                        table_subtotal = tv
                    continue
                taxable_base = to_decimal(row_map.get("taxable_value") or row_map.get("taxable_amount"))
                if taxable_base is not None:
                    table_subtotal = (table_subtotal or Decimal("0.00")) + taxable_base
                # Look for CGST / SGST / IGST / CESS columns in tax summary row
                for h_idx, hkey in enumerate(headers):
                    cell_v = row_vals[h_idx] if isinstance(row, list) and h_idx < len(row_vals) else row_map.get(hkey)
                    t_col = _detect_tax_type(hkey.replace("_", " "))
                    if t_col and "rate" not in hkey:
                        t_amt = to_decimal(cell_v)
                        if t_amt is not None and t_amt != Decimal("0"):
                            rate_val = _extract_rate_pct(headers_raw[h_idx] if h_idx < len(headers_raw) else hkey)
                            if rate_val is None and h_idx > 0 and "rate" in headers[h_idx - 1]:
                                prev_cell = row_vals[h_idx - 1] if isinstance(row, list) else row_map.get(headers[h_idx - 1])
                                rate_val = _extract_rate_pct(str(prev_cell or "")) or to_decimal(prev_cell)
                            tax_lines.append(
                                TaxLine(
                                    tax_type=t_col,
                                    rate_pct=rate_val,
                                    taxable_base=q2(taxable_base) if taxable_base is not None else None,
                                    amount=q2(t_amt),
                                )
                            )
                continue

            # Regular product/service line item row
            desc = ""
            for k in ("description_of_goods", "description", "particulars", "item", "item_name", "service"):
                if row_map.get(k):
                    desc = str(row_map[k]).strip()
                    break
            amt = None
            for k in ("amount", "net_amount", "line_total", "total", "taxable_value"):
                if row_map.get(k) not in ("", None):
                    amt = to_decimal(row_map[k])
                    if amt is not None:
                        break
            if amt is None and row_vals:
                amt = to_decimal(row_vals[-1])
            if desc or amt is not None:
                qty = to_decimal(row_map.get("quantity") or row_map.get("qty"))
                rate = to_decimal(row_map.get("rate_per_qty") or row_map.get("rate") or row_map.get("unit_rate"))
                disc = to_decimal(row_map.get("discount") or row_map.get("disc_amt")) or Decimal("0.00")
                hsn = str(row_map.get("hsn_sac") or row_map.get("hsn") or row_map.get("sac") or "").strip()
                tax_pct = _extract_rate_pct(str(row_map.get("gst_rate") or row_map.get("tax_rate") or ""))
                line_items.append(
                    AccountingLineItem(
                        description=desc,
                        hsn_sac=hsn,
                        quantity=qty,
                        unit=str(row_map.get("per") or row_map.get("unit") or "").strip(),
                        rate=rate,
                        discount=q2(abs(disc)),
                        taxable_amount=q2(amt) if amt is not None else None,
                        tax_rate_pct=tax_pct,
                        amount=q2(amt) if amt is not None else Decimal("0.00"),
                    )
                )

    return line_items, tax_lines, charges, discounts, round_off, table_subtotal, table_total


def _dedupe_tax_lines(tax_lines: list[TaxLine]) -> list[TaxLine]:
    """Avoid double-counting identical tax lines extracted from both item table and HSN tax table."""
    seen: set[tuple[str, Optional[Decimal], Decimal]] = set()
    kept: list[TaxLine] = []
    for tl in tax_lines:
        sig = (tl.tax_type, tl.rate_pct, q2(tl.amount))
        if sig in seen:
            continue
        seen.add(sig)
        kept.append(tl)
    return kept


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

    is_buyer = bool(
        (c_gstin and buyer_gstin and c_gstin == buyer_gstin.upper())
        or (c_name and buyer_name and c_name in buyer_name.lower())
    )
    is_seller = bool(
        (c_gstin and seller_gstin and c_gstin == seller_gstin.upper())
        or (c_name and seller_name and c_name in seller_name.lower())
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
    if "receipt" in dt_l or "receipt voucher" in raw_l:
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

    dates_found: list[str] = []
    voucher_number = ""
    reference_number = ""
    payment_mode = ""
    seller_name = ""
    seller_gstin = ""
    has_explicit_seller_field = False
    buyer_name = ""
    buyer_gstin = ""
    generic_party = ""
    generic_gstin = ""
    amount_in_words = ""
    field_subtotal: Optional[Decimal] = None
    field_total: Optional[Decimal] = None
    field_round_off: Optional[Decimal] = None
    field_taxes: list[TaxLine] = []
    field_charges: list[ChargeOrDiscount] = []
    field_discounts: list[ChargeOrDiscount] = []
    errors: list[str] = []
    warnings: list[str] = []
    escalation_reasons: list[str] = []

    for fld in fields:
        gkey = _norm_key(fld)
        sec = str(fld.get("section") or "").lower()
        val = _fld_str(fld)
        if not val:
            continue

        if any(w in gkey for w in ("date", "dated")) and "no" not in gkey and "number" not in gkey:
            iso, ok = normalize_date_str(val)
            if ok and iso and iso not in dates_found:
                dates_found.append(iso)
            continue

        if gkey in ("invoice_no", "invoice_number", "voucher_no", "voucher_number", "bill_no", "bill_number", "receipt_no"):
            if not voucher_number:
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

        if "amount" in gkey and "word" in gkey:
            amount_in_words = val
            continue

        if "gstin" in gkey:
            g_up = val.upper()
            if "buyer" in sec or "buyer" in gkey or "bill_to" in sec:
                buyer_gstin = buyer_gstin or g_up
            elif "seller" in sec or "supplier" in sec or "seller" in gkey or "supplier" in gkey:
                seller_gstin = seller_gstin or g_up
            else:
                generic_gstin = generic_gstin or g_up
            continue

        if any(w in gkey for w in ("party", "paid_to", "received_from", "payee")):
            if not generic_party:
                generic_party = val
            continue

        if any(w in gkey for w in ("supplier", "seller", "vendor", "company_name", "from")) and "ref" not in gkey:
            if not seller_name:
                seller_name = val
            if any(w in gkey for w in ("supplier", "seller", "vendor")):
                has_explicit_seller_field = True
            continue

        if any(w in gkey for w in ("buyer", "customer", "bill_to")):
            if not buyer_name:
                buyer_name = val
            continue

        if "round" in gkey and "off" in gkey:
            d = to_decimal(val)
            if d is not None:
                field_round_off = (field_round_off or Decimal("0.00")) + d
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
        if ttype and "%" not in val:
            d = to_decimal(val)
            if d is not None:
                field_taxes.append(
                    TaxLine(
                        tax_type=ttype,
                        rate_pct=_extract_rate_pct(str(fld.get("original_label") or "")),
                        amount=q2(d),
                    )
                )
            continue

        if any(w in gkey for w in ("taxable_value", "taxable_amount", "subtotal", "sub_total")):
            d = to_decimal(val)
            if d is not None:
                field_subtotal = d
            continue

        if gkey in ("total_amount", "total", "grand_total", "net_amount", "invoice_total", "bill_amount"):
            d = to_decimal(val)
            if d is not None:
                field_total = d
            continue

    line_items, tbl_taxes, tbl_charges, tbl_discounts, tbl_round_off, tbl_subtotal, tbl_total = _parse_tables(tables)

    tax_lines = _dedupe_tax_lines(tbl_taxes + field_taxes)
    charges = tbl_charges + field_charges
    discounts = tbl_discounts + field_discounts
    round_off = q2((tbl_round_off or Decimal("0.00")) + (field_round_off or Decimal("0.00")))

    total_tax = q2(sum((t.amount for t in tax_lines), Decimal("0.00")))
    total_charges = q2(sum((c.amount for c in charges), Decimal("0.00")))
    total_discount = q2(sum((d.amount for d in discounts), Decimal("0.00")))

    line_items_sum = q2(sum((li.amount for li in line_items), Decimal("0.00"))) if line_items else None
    subtotal_taxable = tbl_subtotal if tbl_subtotal is not None else (field_subtotal if field_subtotal is not None else line_items_sum)
    if subtotal_taxable is not None:
        subtotal_taxable = q2(subtotal_taxable)

    total_amount = field_total if field_total is not None else tbl_total
    if total_amount is not None:
        total_amount = q2(total_amount)

    # Validate GSTINs structurally (separate from GST eligibility)
    gstin_validations: list[GSTINValidation] = []
    for g in {x for x in (seller_gstin, buyer_gstin, generic_gstin) if x}:
        gv = validate_gstin_structure(g)
        gstin_validations.append(gv)
        if not gv.is_structurally_valid:
            errors.append(f"Invalid GSTIN structure ({gv.gstin}): {gv.reason}")

    # Parse amount_in_words and cross-check
    words_parsed = parse_indian_amount_in_words(amount_in_words) if amount_in_words else None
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
        expected_total = q2(subtotal_taxable + total_tax + total_charges - total_discount + round_off)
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
                f"Arithmetic mismatch: subtotal({subtotal_taxable}) + tax({total_tax}) + charges({total_charges}) "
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

    voucher_date = dates_found[0] if dates_found else None
    if voucher_date is None:
        warnings.append("Missing or unparsed voucher_date")
        escalation_reasons.append("missing_voucher_date")
    elif len(dates_found) > 1:
        warnings.append(f"Multiple dates detected ({', '.join(dates_found)}); verify governing accounting date")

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
        alternate_dates=dates_found[1:],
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
        expected_total = q2(subtotal_taxable + total_tax + total_charges - total_discount + round_off)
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
                f"Arithmetic mismatch: subtotal({subtotal_taxable}) + tax({total_tax}) + charges({total_charges}) "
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
