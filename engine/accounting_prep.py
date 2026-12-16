from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import sys
from typing import Any, Optional

from engine.accounting import (
    interpret_and_validate_accounting,
    q2,
    to_decimal,
)
from engine.transaction_grouping import (
    PRIMARY_ACCOUNTING_ROLES,
    classify_page_role,
    consolidate_transaction_pages,
)

_TALLY_POC_DIR = Path(__file__).resolve().parent.parent / "tally_integration_poc"
if str(_TALLY_POC_DIR) not in sys.path:
    sys.path.insert(0, str(_TALLY_POC_DIR))

from ledger_mapper import (  # noqa: E402
    DEFAULT_APPROVED_PATH,
    is_group_compatible,
    load_approved_mappings,
    map_ledger_name,
    normalize_ledger_name,
    save_approved_mapping,
)

SUPPORTED_VOUCHER_TYPES: tuple[str, ...] = (
    "Purchase",
    "Sales",
    "Payment",
    "Receipt",
    "Contra",
    "Journal",
    "Debit Note",
    "Credit Note",
)
_SUPPORTED_VTYPES_BY_LOW: dict[str, str] = {v.lower(): v for v in SUPPORTED_VOUCHER_TYPES}
_REVIEWED_STATUSES: set[str] = {"reviewed", "approved"}
_BLOCKING_MATCH_STATUSES: set[str] = {"UNMATCHED", "AMBIGUOUS", "FUZZY_REVIEW", "INCOMPATIBLE_GROUP"}

_ROUNDING_TOLERANCE = Decimal("0.50")

_PRIMARY_GROUP_PREFERENCE: dict[tuple[str, str], tuple[tuple[str, ...], ...]] = {
    ("purchase", "expense_or_purchase"): (("Purchase Accounts",), ("Direct Expenses", "Indirect Expenses")),
    ("debit note", "expense_or_purchase"): (("Purchase Accounts",), ("Direct Expenses", "Indirect Expenses")),
    ("sales", "income_or_sales"): (("Sales Accounts",), ("Direct Incomes", "Indirect Incomes")),
    ("credit note", "income_or_sales"): (("Sales Accounts",), ("Direct Incomes", "Indirect Incomes")),
    ("payment", "expense_or_purchase"): (("Indirect Expenses", "Direct Expenses"), ("Purchase Accounts",)),
    ("receipt", "income_or_sales"): (("Indirect Incomes", "Direct Incomes"), ("Sales Accounts",)),
    ("journal", "expense_or_purchase"): (("Indirect Expenses", "Direct Expenses"),),
    ("journal", "income_or_sales"): (("Indirect Incomes", "Direct Incomes"),),
}

_TAX_KEYWORDS: dict[str, tuple[str, ...]] = {
    "CGST": ("cgst", "central tax", "central gst"),
    "SGST": ("sgst", "utgst", "state tax", "state gst"),
    "IGST": ("igst", "integrated tax", "integrated gst"),
    "CESS": ("cess",),
    "TCS": ("tcs",),
}


def _compatible_ledgers(
    snapshot: dict[str, Any],
    voucher_type: str,
    role: str,
) -> list[dict[str, Any]]:
    ancestors = snapshot.get("group_ancestors") or {}
    return [
        l
        for l in (snapshot.get("ledgers") or [])
        if is_group_compatible(l.get("parent_group", ""), voucher_type, role, ancestors)
    ]


def _pick_dynamic_ledger(
    *,
    snapshot: dict[str, Any],
    voucher_type: str,
    role: str,
    override_name: Optional[str],
    approved_mappings: dict[str, Any],
    hint_terms: list[str] | None = None,
    exclude_ledger_names: set[str] | None = None,
) -> dict[str, Any]:
    """
    Resolve a compatible ledger dynamically from synced Tally masters without
    ever relying on hardcoded company/demo ledger names.
    """
    if override_name and override_name.strip():
        return map_ledger_name(
            extracted_name=override_name.strip(),
            snapshot=snapshot,
            voucher_type=voucher_type,
            role=role,
            approved_mappings=approved_mappings,
        )

    excluded = {n.strip().lower() for n in (exclude_ledger_names or set()) if n}
    compatible = [
        l
        for l in _compatible_ledgers(snapshot, voucher_type, role)
        if l.get("ledger_name", "").strip().lower() not in excluded
    ]

    if not compatible:
        return {
            "extracted_name": "",
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "dynamic_role_pool",
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": f"No compatible '{role}' ledger found in synced Tally masters for {voucher_type}.",
            "alternative_candidates": [],
            "requires_human_approval": True,
        }

    # Check if any hint term (e.g. description / label / bank name) resolves cleanly via 5-tier mapper
    _STOPWORDS = {
        "charges", "charge", "expense", "expenses", "income", "incomes",
        "account", "accounts", "received", "paid", "other", "extra",
        "misc", "miscellaneous", "ledger", "amount", "total", "inward", "outward",
    }
    for hint in (hint_terms or []):
        h = (hint or "").strip()
        if not h:
            continue
        res = map_ledger_name(
            extracted_name=h,
            snapshot=snapshot,
            voucher_type=voucher_type,
            role=role,
            approved_mappings=approved_mappings,
        )
        if res["match_status"] in ("MATCHED", "FUZZY_REVIEW"):
            return res
        h_tokens = {t for t in re.findall(r"[a-z0-9]+", h.lower()) if len(t) >= 4 and t not in _STOPWORDS}
        if h_tokens:
            kw_hits = [
                l
                for l in compatible
                if h_tokens & {t for t in re.findall(r"[a-z0-9]+", l["ledger_name"].lower()) if len(t) >= 4 and t not in _STOPWORDS}
            ]
            if len(kw_hits) == 1:
                m = kw_hits[0]
                return {
                    "extracted_name": h,
                    "matched_ledger": m["ledger_name"],
                    "matched_parent_group": m["parent_group"],
                    "match_method": "keyword_token_match",
                    "match_status": "FUZZY_REVIEW",
                    "confidence_score": 0.82,
                    "reason": f"Keyword overlap matched '{h}' to '{m['ledger_name']}'; review recommended.",
                    "alternative_candidates": [],
                    "requires_human_approval": True,
                }

    # Narrow to preferred primary group tier(s) in priority order
    pref_tiers = _PRIMARY_GROUP_PREFERENCE.get((voucher_type.strip().lower(), role.strip().lower()), ())
    pool = compatible
    for tier_groups in pref_tiers:
        tier_hits = [l for l in compatible if l.get("parent_group") in tier_groups]
        if tier_hits:
            if len(tier_hits) > 1 and role in ("expense_or_purchase", "income_or_sales"):
                non_adj = [
                    l
                    for l in tier_hits
                    if not any(w in l["ledger_name"].lower() for w in ("round off", "rounding", "discount", "freight"))
                ]
                tier_hits = non_adj if non_adj else tier_hits
            pool = tier_hits
            break
    if pool is compatible and len(pool) > 1 and role in ("expense_or_purchase", "income_or_sales"):
        non_adj = [
            l
            for l in pool
            if not any(w in l["ledger_name"].lower() for w in ("round off", "rounding", "discount", "freight"))
        ]
        if non_adj:
            pool = non_adj

    if len(pool) == 1:
        chosen = pool[0]
        return {
            "extracted_name": chosen["ledger_name"],
            "matched_ledger": chosen["ledger_name"],
            "matched_parent_group": chosen["parent_group"],
            "match_method": "single_compatible_ledger",
            "match_status": "MATCHED",
            "confidence_score": 0.95,
            "reason": f"Unique compatible ledger '{chosen['ledger_name']}' under '{chosen['parent_group']}'.",
            "alternative_candidates": [
                {"ledger_name": c["ledger_name"], "parent_group": c["parent_group"], "score": 0.8}
                for c in compatible
                if c["ledger_name"] != chosen["ledger_name"]
            ][:5],
            "requires_human_approval": False,
        }

    return {
        "extracted_name": "",
        "matched_ledger": None,
        "matched_parent_group": None,
        "match_method": "dynamic_role_pool",
        "match_status": "AMBIGUOUS",
        "confidence_score": 0.0,
        "reason": f"Multiple compatible '{role}' ledgers found ({len(pool)}); select the exact ledger.",
        "alternative_candidates": [
            {"ledger_name": c["ledger_name"], "parent_group": c["parent_group"], "score": 0.75}
            for c in pool[:8]
        ],
        "requires_human_approval": True,
    }


def resolve_gst_ledger(
    *,
    tax_type: str,
    rate_pct: Optional[float | Decimal],
    voucher_type: str,
    snapshot: dict[str, Any],
    approved_mappings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Resolve a GST / duty ledger dynamically from synced `Duties & Taxes` masters
    considering tax type (CGST/SGST/IGST/CESS), Input vs Output direction, and rate %.
    Never silently selects an ambiguous tax ledger.
    """
    t_upper = (tax_type or "TAX").strip().upper()
    v_low = (voucher_type or "").strip().lower()
    rate_dec = to_decimal(rate_pct) if rate_pct is not None else None
    rate_num_str = (
        str(int(rate_dec)) if rate_dec is not None and rate_dec == int(rate_dec) else (str(rate_dec) if rate_dec is not None else "")
    )

    direction = ""
    if v_low in ("purchase", "debit note"):
        direction = "input"
    elif v_low in ("sales", "credit note"):
        direction = "output"
    opp_direction = "output" if direction == "input" else ("input" if direction == "output" else "")

    # 1. Check explicit human-approved alias mapping for this tax signature
    if approved_mappings and approved_mappings.get("mappings"):
        for probe in (f"{direction} {t_upper} {rate_num_str}%".strip(), f"{t_upper} {rate_num_str}%".strip(), t_upper):
            if not probe:
                continue
            direct = map_ledger_name(
                extracted_name=probe,
                snapshot=snapshot,
                voucher_type=voucher_type,
                role="tax",
                approved_mappings=approved_mappings,
            )
            if direct["match_method"] == "approved_mapping" and direct["match_status"] == "MATCHED":
                return direct

    tax_pool = _compatible_ledgers(snapshot, voucher_type, "tax")
    if not tax_pool:
        return {
            "extracted_name": t_upper,
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "gst_tax_rule",
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": "No ledgers found under compatible 'Duties & Taxes' group.",
            "alternative_candidates": [],
            "requires_human_approval": True,
        }

    kws = _TAX_KEYWORDS.get(t_upper, (t_upper.lower(),))

    def _matches_tax_type(led: dict[str, Any]) -> bool:
        lname_l = led.get("ledger_name", "").lower()
        duty_l = str(led.get("gst_duty_head") or "").lower()
        return any(k in lname_l or k in duty_l for k in kws)

    candidates = [l for l in tax_pool if _matches_tax_type(l)]
    if not candidates:
        return {
            "extracted_name": t_upper,
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "gst_tax_rule",
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": f"No {t_upper} ledger found under 'Duties & Taxes'.",
            "alternative_candidates": [
                {"ledger_name": c["ledger_name"], "parent_group": c["parent_group"], "score": 0.5}
                for c in tax_pool[:5]
            ],
            "requires_human_approval": True,
        }

    # Filter out opposite direction ledgers (e.g. Output CGST on Purchase)
    if opp_direction:
        non_opp = [l for l in candidates if opp_direction not in l["ledger_name"].lower()]
        if non_opp:
            candidates = non_opp
        else:
            # Only opposite-direction tax ledgers exist
            return {
                "extracted_name": t_upper,
                "matched_ledger": None,
                "matched_parent_group": None,
                "match_method": "gst_tax_rule",
                "match_status": "UNMATCHED",
                "confidence_score": 0.0,
                "reason": f"Only {opp_direction} {t_upper} ledgers exist; expected {direction} {t_upper} for {voucher_type}.",
                "alternative_candidates": [
                    {"ledger_name": c["ledger_name"], "parent_group": c["parent_group"], "score": 0.5}
                    for c in candidates[:5]
                ],
                "requires_human_approval": True,
            }

    # Prefer matching Input/Output direction when labeled ledgers exist
    if direction:
        dir_matched = [l for l in candidates if direction in l["ledger_name"].lower()]
        if dir_matched:
            candidates = dir_matched

    # Rate filtering: exclude explicitly different rates, prefer exact rate match when known
    if rate_dec is not None:
        exact_rate: list[dict[str, Any]] = []
        generic_rate: list[dict[str, Any]] = []
        for l in candidates:
            found_rates = [to_decimal(r) for r in re.findall(r"(\d+(?:\.\d+)?)\s*%?", l["ledger_name"])]
            found_rates = [r for r in found_rates if r is not None]
            if not found_rates:
                generic_rate.append(l)
            elif any(r == rate_dec for r in found_rates):
                exact_rate.append(l)
        if exact_rate:
            candidates = exact_rate
        elif generic_rate:
            candidates = generic_rate
        else:
            return {
                "extracted_name": f"{t_upper} {rate_num_str}%",
                "matched_ledger": None,
                "matched_parent_group": None,
                "match_method": "gst_tax_rule",
                "match_status": "UNMATCHED",
                "confidence_score": 0.0,
                "reason": f"No {t_upper} ledger matched {rate_num_str}% rate.",
                "alternative_candidates": [
                    {"ledger_name": c["ledger_name"], "parent_group": c["parent_group"], "score": 0.6}
                    for c in candidates[:5]
                ],
                "requires_human_approval": True,
            }

    if len(candidates) == 1:
        m = candidates[0]
        return {
            "extracted_name": t_upper,
            "matched_ledger": m["ledger_name"],
            "matched_parent_group": m["parent_group"],
            "match_method": "gst_tax_rule",
            "match_status": "MATCHED",
            "confidence_score": 0.96,
            "reason": f"Matched {direction or 'generic'} {t_upper} ledger '{m['ledger_name']}' under '{m['parent_group']}'.",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }

    return {
        "extracted_name": t_upper,
        "matched_ledger": None,
        "matched_parent_group": None,
        "match_method": "gst_tax_rule",
        "match_status": "AMBIGUOUS",
        "confidence_score": 0.75,
        "reason": f"Multiple {t_upper} ledgers match ({', '.join(c['ledger_name'] for c in candidates[:4])}); human selection required.",
        "alternative_candidates": [
            {"ledger_name": c["ledger_name"], "parent_group": c["parent_group"], "score": 0.8}
            for c in candidates[:6]
        ],
        "requires_human_approval": True,
    }


def _resolve_round_off_ledger(
    snapshot: dict[str, Any],
    voucher_type: str,
    is_positive_round: bool,
    approved_mappings: dict[str, Any],
) -> dict[str, Any]:
    """Find a round-off ledger in synced masters without hardcoding its exact name."""
    direct = map_ledger_name(
        extracted_name="Round Off",
        snapshot=snapshot,
        voucher_type=voucher_type,
        role="any",
        approved_mappings=approved_mappings,
    )
    if direct["match_status"] in ("MATCHED", "FUZZY_REVIEW"):
        return direct
    role = "expense_or_purchase" if is_positive_round else "income_or_sales"
    pool = [l for l in _compatible_ledgers(snapshot, voucher_type, role) if "round" in l["ledger_name"].lower()]
    if len(pool) == 1:
        m = pool[0]
        return {
            "extracted_name": "Round Off",
            "matched_ledger": m["ledger_name"],
            "matched_parent_group": m["parent_group"],
            "match_method": "normalized_name",
            "match_status": "MATCHED",
            "confidence_score": 0.9,
            "reason": f"Matched round-off ledger '{m['ledger_name']}'.",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }
    return direct


def _collect_compatible_counter_options(snapshot: dict[str, Any], voucher_type: str) -> list[str]:
    v_low = (voucher_type or "").strip().lower()
    roles = ["settlement"] if v_low == "contra" else (
        ["expense_or_purchase", "settlement"] if v_low in ("purchase", "debit note", "payment", "journal")
        else ["income_or_sales", "settlement"]
    )
    seen: set[str] = set()
    names: list[str] = []
    for r in roles:
        for l in _compatible_ledgers(snapshot, voucher_type, r):
            n = l["ledger_name"]
            if n not in seen:
                seen.add(n)
                names.append(n)
    return names


def _extract_bank_or_cash_hints(doc: dict[str, Any], interp: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    pm = str(interp.get("payment_mode") or "").strip()
    if pm:
        hints.append(pm)
    raw_fields: list[dict[str, Any]] = []
    if isinstance(doc.get("fields"), list):
        raw_fields.extend(doc["fields"])
    for sec in doc.get("sections") or []:
        raw_fields.extend(sec.get("fields") or [])
    for pg in doc.get("pages") or []:
        if isinstance(pg, dict):
            raw_fields.extend(pg.get("fields") or [])
    for fld in raw_fields:
        lbl = str(fld.get("original_label") or fld.get("generated_key") or "").lower()
        val = str(fld.get("raw_value") or fld.get("normalized_value") or "").strip()
        if not val:
            continue
        if any(w in lbl for w in ("bank", "cash", "settlement", "paid_from", "deposited", "account_name")):
            hints.append(val)
    return hints


def _extract_narration_from_doc(doc: Any, interp: dict[str, Any]) -> str:
    """Extract explicit OCR narration/remarks from primary document fields if present."""
    if not isinstance(doc, dict):
        return ""
    candidates: list[dict[str, Any]] = []
    if isinstance(doc.get("fields"), list):
        candidates.extend(doc["fields"])
    for sec in doc.get("sections") or []:
        if isinstance(sec, dict):
            candidates.extend(sec.get("fields") or [])
    if not candidates:
        for pg in doc.get("pages") or []:
            if isinstance(pg, dict):
                candidates.extend(pg.get("fields") or [])
                for sec in pg.get("sections") or []:
                    if isinstance(sec, dict):
                        candidates.extend(sec.get("fields") or [])

    fallback_remark = ""
    for fld in candidates:
        if not isinstance(fld, dict):
            continue
        k = str(fld.get("generated_key") or fld.get("field_key") or fld.get("original_label") or "").strip().lower()
        val = fld.get("normalized_value")
        if val in ("", None):
            val = fld.get("raw_value", "")
        text = str(val or "").strip()
        if not text or text in ("-", "N/A", "n/a", "null", "None", "unclear"):
            continue
        if "narration" in k:
            return text
        if k in ("remarks", "remark", "note", "notes") and not fallback_remark:
            fallback_remark = text
    if fallback_remark:
        return fallback_remark
    notes = str(interp.get("notes") or doc.get("narration") or "").strip()
    return notes


def prepare_accounting_proposal(
    *,
    batch_id: str,
    file_id: str,
    doc: dict[str, Any],
    snapshot: Optional[dict[str, Any]],
    tally_cfg: dict[str, Any],
    approved_mappings: dict[str, Any],
    voucher_type_override: Optional[str] = None,
    party_ledger_override: Optional[str] = None,
    counter_ledger_override: Optional[str] = None,
) -> dict[str, Any]:
    """
    Build a client-independent, Decimal-exact accounting proposal and Tally ledger mapping.
    """
    comp_name = (snapshot or {}).get("company_name") or tally_cfg.get("company_name") or None
    comp_gstin = (
        (snapshot or {}).get("company_gstin")
        or (snapshot or {}).get("gstin")
        or tally_cfg.get("company_gstin")
        or None
    )

    # Ensure multi-page inputs run through role-aware consolidation before accounting interpretation
    doc_for_acc = doc
    if (
        isinstance(doc, dict)
        and isinstance(doc.get("pages"), list)
        and len(doc["pages"]) > 1
        and ("primary_role" not in doc or "supporting_documents" not in doc)
    ):
        doc_for_acc = consolidate_transaction_pages(doc["pages"], document_id=file_id)

    interp = interpret_and_validate_accounting(
        doc_for_acc,
        client_company_name=comp_name,
        client_company_gstin=comp_gstin,
    )

    vtype = voucher_type_override or interp.get("voucher_type_candidate") or "Unknown"
    party_raw = (
        party_ledger_override
        or interp.get("counterparty_name")
        or interp.get("seller_name")
        or interp.get("buyer_name")
        or ""
    )

    ledger_rows: list[dict[str, Any]] = []
    compatible_counter_ledgers: list[str] = []
    selected_counter_ledger = ""
    unresolved_warnings: list[str] = []

    recon = interp.get("reconciliation") or {}
    tol = to_decimal(recon.get("tolerance")) or _ROUNDING_TOLERANCE
    total_dec = to_decimal(interp.get("total_amount"))
    subtotal_dec = to_decimal(interp.get("subtotal_taxable"))
    tax_lines = interp.get("tax_lines") or []
    charges = interp.get("additional_charges") or []
    discounts = interp.get("discounts") or []
    explicit_round_off = q2(to_decimal(interp.get("round_off")) or Decimal("0.00"))

    tax_sum = q2(sum((q2(to_decimal(t.get("amount")) or Decimal("0.00")) for t in tax_lines), Decimal("0.00")))
    charges_sum = q2(sum((q2(to_decimal(c.get("amount")) or Decimal("0.00")) for c in charges), Decimal("0.00")))
    discounts_sum = q2(sum((q2(to_decimal(d.get("amount")) or Decimal("0.00")) for d in discounts), Decimal("0.00")))

    arithmetic_blocked = recon.get("status") == "mismatch"
    can_prepare_entries = not arithmetic_blocked

    # Compute exact Decimal base_amt and effective round-off without double-counting taxes
    base_dec: Optional[Decimal] = None
    effective_round_off = explicit_round_off

    if can_prepare_entries:
        if subtotal_dec is not None and total_dec is not None:
            expected = q2(subtotal_dec + tax_sum + charges_sum - discounts_sum + explicit_round_off)
            diff = q2(total_dec - expected)
            if abs(diff) <= tol:
                base_dec = q2(subtotal_dec)
                effective_round_off = q2(explicit_round_off + diff)
            else:
                arithmetic_blocked = True
                can_prepare_entries = False
        elif subtotal_dec is not None and total_dec is None:
            base_dec = q2(subtotal_dec)
            total_dec = q2(subtotal_dec + tax_sum + charges_sum - discounts_sum + explicit_round_off)
        elif total_dec is not None:
            if tax_sum > 0 or charges_sum > 0 or discounts_sum > 0 or explicit_round_off != Decimal("0.00"):
                derived = q2(total_dec - tax_sum - charges_sum + discounts_sum - explicit_round_off)
                if derived >= Decimal("0.00"):
                    base_dec = derived
                else:
                    arithmetic_blocked = True
                    can_prepare_entries = False
                    interp.setdefault("validation_errors", []).append(
                        f"Extracted tax/charges ({tax_sum + charges_sum}) exceed total_amount ({total_dec}); cannot derive positive base amount."
                    )
            else:
                base_dec = q2(total_dec)

    if snapshot and can_prepare_entries and total_dec is not None and total_dec > Decimal("0.00"):
        compatible_counter_ledgers = _collect_compatible_counter_options(snapshot, vtype)
        v_low = vtype.strip().lower()
        bank_hints = _extract_bank_or_cash_hints(doc_for_acc, interp)

        def _row_from_map(
            mapping: dict[str, Any],
            fallback_name: str,
            dr: Decimal,
            cr: Decimal,
            is_party: bool = False,
            role_tag: str = "",
        ) -> dict[str, Any]:
            if mapping.get("match_status") != "MATCHED":
                msg = mapping.get("reason") or f"Unresolved ledger ({mapping.get('match_status')})"
                if msg not in unresolved_warnings:
                    unresolved_warnings.append(msg)
            return {
                "ledger": mapping.get("matched_ledger") or fallback_name,
                "group": mapping.get("matched_parent_group") or "-",
                "debit": float(q2(dr)),
                "credit": float(q2(cr)),
                "mapping": mapping,
                "is_party_ledger": is_party,
                "role": role_tag,
            }

        if v_low == "contra":
            # Both debit and credit are settlement ledgers (Cash-in-Hand / Bank Accounts / Bank OD A/c)
            dr_hints = [party_raw] if party_raw else bank_hints
            dr_map = _pick_dynamic_ledger(
                snapshot=snapshot,
                voucher_type=vtype,
                role="settlement",
                override_name=party_ledger_override,
                approved_mappings=approved_mappings,
                hint_terms=dr_hints,
            )
            excl = {dr_map["matched_ledger"]} if dr_map.get("matched_ledger") else set()
            cr_map = _pick_dynamic_ledger(
                snapshot=snapshot,
                voucher_type=vtype,
                role="settlement",
                override_name=counter_ledger_override,
                approved_mappings=approved_mappings,
                hint_terms=bank_hints,
                exclude_ledger_names=excl,
            )
            selected_counter_ledger = cr_map.get("matched_ledger") or counter_ledger_override or ""
            ledger_rows.append(_row_from_map(dr_map, party_raw or "Settlement (Dr)", total_dec, Decimal("0.00"), is_party=True, role_tag="settlement"))
            ledger_rows.append(_row_from_map(cr_map, counter_ledger_override or "Settlement (Cr)", Decimal("0.00"), total_dec, is_party=False, role_tag="settlement"))

        elif v_low in ("payment", "receipt"):
            # Determine if extracted party_raw is actually a settlement (Cash/Bank) account or a party/expense/income
            probe_settlement = (
                map_ledger_name(
                    extracted_name=party_raw,
                    snapshot=snapshot,
                    voucher_type=vtype,
                    role="settlement",
                    approved_mappings=approved_mappings,
                )
                if party_raw
                else None
            )
            party_is_settlement = bool(
                probe_settlement and probe_settlement.get("match_status") in ("MATCHED", "FUZZY_REVIEW")
            )

            if party_is_settlement:
                settlement_map = probe_settlement
                counter_role = "expense_or_purchase" if v_low == "payment" else "income_or_sales"
                counter_map = _pick_dynamic_ledger(
                    snapshot=snapshot,
                    voucher_type=vtype,
                    role=counter_role,
                    override_name=counter_ledger_override,
                    approved_mappings=approved_mappings,
                    hint_terms=[li.get("description", "") for li in (interp.get("line_items") or [])],
                )
                selected_counter_ledger = counter_map.get("matched_ledger") or counter_ledger_override or ""
                if v_low == "payment":
                    # Dr Expense/Purchase, Cr Settlement (Cash/Bank)
                    ledger_rows.append(_row_from_map(counter_map, counter_ledger_override or "", total_dec, Decimal("0.00"), role_tag=counter_role))
                    ledger_rows.append(_row_from_map(settlement_map, party_raw, Decimal("0.00"), total_dec, is_party=True, role_tag="settlement"))
                else:
                    # Receipt: Dr Settlement (Cash/Bank), Cr Income/Sales
                    ledger_rows.append(_row_from_map(settlement_map, party_raw, total_dec, Decimal("0.00"), is_party=True, role_tag="settlement"))
                    ledger_rows.append(_row_from_map(counter_map, counter_ledger_override or "", Decimal("0.00"), total_dec, role_tag=counter_role))
            else:
                # party_raw is a vendor/customer/expense/income -> map settlement account dynamically
                settlement_map = _pick_dynamic_ledger(
                    snapshot=snapshot,
                    voucher_type=vtype,
                    role="settlement",
                    override_name=counter_ledger_override,
                    approved_mappings=approved_mappings,
                    hint_terms=bank_hints,
                )
                selected_counter_ledger = settlement_map.get("matched_ledger") or counter_ledger_override or ""
                primary_role = "party"
                primary_map = (
                    map_ledger_name(
                        extracted_name=party_raw,
                        snapshot=snapshot,
                        voucher_type=vtype,
                        role=primary_role,
                        approved_mappings=approved_mappings,
                    )
                    if party_raw
                    else _pick_dynamic_ledger(
                        snapshot=snapshot,
                        voucher_type=vtype,
                        role="expense_or_purchase" if v_low == "payment" else "income_or_sales",
                        override_name=None,
                        approved_mappings=approved_mappings,
                    )
                )
                # If payment/receipt is direct expense/income (e.g. expense ledger not under Sundry Creditors), retry expense/income role
                if primary_map.get("match_status") == "INCOMPATIBLE_GROUP":
                    alt_role = "expense_or_purchase" if v_low == "payment" else "income_or_sales"
                    alt_map = map_ledger_name(
                        extracted_name=party_raw,
                        snapshot=snapshot,
                        voucher_type=vtype,
                        role=alt_role,
                        approved_mappings=approved_mappings,
                    )
                    if alt_map.get("match_status") in ("MATCHED", "FUZZY_REVIEW"):
                        primary_map = alt_map
                        primary_role = alt_role

                if v_low == "payment":
                    ledger_rows.append(_row_from_map(primary_map, party_raw, total_dec, Decimal("0.00"), is_party=True, role_tag=primary_role))
                    ledger_rows.append(_row_from_map(settlement_map, counter_ledger_override or "", Decimal("0.00"), total_dec, role_tag="settlement"))
                else:
                    ledger_rows.append(_row_from_map(settlement_map, counter_ledger_override or "", total_dec, Decimal("0.00"), role_tag="settlement"))
                    ledger_rows.append(_row_from_map(primary_map, party_raw, Decimal("0.00"), total_dec, is_party=True, role_tag=primary_role))

        else:
            # Purchase, Debit Note, Sales, Credit Note, Journal, Unknown
            is_purchase_side = v_low in ("purchase", "debit note", "journal")
            counter_role = "expense_or_purchase" if is_purchase_side else "income_or_sales"

            party_map = map_ledger_name(
                extracted_name=party_raw,
                snapshot=snapshot,
                voucher_type=vtype,
                role="party",
                approved_mappings=approved_mappings,
            )
            counter_map = _pick_dynamic_ledger(
                snapshot=snapshot,
                voucher_type=vtype,
                role=counter_role,
                override_name=counter_ledger_override,
                approved_mappings=approved_mappings,
                hint_terms=[li.get("description", "") for li in (interp.get("line_items") or [])],
            )
            selected_counter_ledger = counter_map.get("matched_ledger") or counter_ledger_override or ""

            if base_dec is not None and base_dec > Decimal("0.00"):
                dr, cr = (base_dec, Decimal("0.00")) if is_purchase_side else (Decimal("0.00"), base_dec)
                ledger_rows.append(_row_from_map(counter_map, counter_ledger_override or "", dr, cr, role_tag=counter_role))

            for tl in tax_lines:
                t_type = str(tl.get("tax_type") or "TAX")
                t_amt = q2(to_decimal(tl.get("amount")) or Decimal("0.00"))
                if t_amt <= Decimal("0.00"):
                    continue
                tmap = resolve_gst_ledger(
                    tax_type=t_type,
                    rate_pct=tl.get("rate_pct"),
                    voucher_type=vtype,
                    snapshot=snapshot,
                    approved_mappings=approved_mappings,
                )
                dr, cr = (t_amt, Decimal("0.00")) if is_purchase_side else (Decimal("0.00"), t_amt)
                ledger_rows.append(_row_from_map(tmap, t_type, dr, cr, role_tag="tax"))

            for ch in charges:
                ch_lbl = str(ch.get("label") or "Additional Charges")
                ch_amt = q2(to_decimal(ch.get("amount")) or Decimal("0.00"))
                if ch_amt <= Decimal("0.00"):
                    continue
                ch_role = "expense_or_purchase" if is_purchase_side else "income_or_sales"
                ch_map = _pick_dynamic_ledger(
                    snapshot=snapshot,
                    voucher_type=vtype,
                    role=ch_role,
                    override_name=None,
                    approved_mappings=approved_mappings,
                    hint_terms=[ch_lbl],
                )
                # Prefer direct name match for charge label if pool picked generic ledger
                direct_ch = map_ledger_name(
                    extracted_name=ch_lbl,
                    snapshot=snapshot,
                    voucher_type=vtype,
                    role=ch_role,
                    approved_mappings=approved_mappings,
                )
                chosen_ch = direct_ch if direct_ch["match_status"] in ("MATCHED", "FUZZY_REVIEW") else ch_map
                dr, cr = (ch_amt, Decimal("0.00")) if is_purchase_side else (Decimal("0.00"), ch_amt)
                ledger_rows.append(_row_from_map(chosen_ch, ch_lbl, dr, cr, role_tag=ch_role))

            for disc in discounts:
                d_lbl = str(disc.get("label") or "Discount")
                d_amt = q2(to_decimal(disc.get("amount")) or Decimal("0.00"))
                if d_amt <= Decimal("0.00"):
                    continue
                # Discount reduces net payable/receivable: Credit on Purchase, Debit on Sales
                d_role = "income_or_sales" if is_purchase_side else "expense_or_purchase"
                d_map = map_ledger_name(
                    extracted_name=d_lbl,
                    snapshot=snapshot,
                    voucher_type=vtype,
                    role=d_role,
                    approved_mappings=approved_mappings,
                )
                dr, cr = (Decimal("0.00"), d_amt) if is_purchase_side else (d_amt, Decimal("0.00"))
                ledger_rows.append(_row_from_map(d_map, d_lbl, dr, cr, role_tag=d_role))

            if effective_round_off != Decimal("0.00"):
                r_abs = abs(effective_round_off)
                if is_purchase_side:
                    is_dr_round = effective_round_off > Decimal("0.00")
                else:
                    is_dr_round = effective_round_off < Decimal("0.00")
                r_map = _resolve_round_off_ledger(snapshot, vtype, is_dr_round, approved_mappings)
                dr, cr = (r_abs, Decimal("0.00")) if is_dr_round else (Decimal("0.00"), r_abs)
                ledger_rows.append(_row_from_map(r_map, "Round Off", dr, cr, role_tag="round_off"))

            dr, cr = (Decimal("0.00"), total_dec) if is_purchase_side else (total_dec, Decimal("0.00"))
            ledger_rows.append(_row_from_map(party_map, party_raw, dr, cr, is_party=True, role_tag="party"))

    dr_dec = q2(sum((q2(to_decimal(r["debit"]) or Decimal("0.00")) for r in ledger_rows), Decimal("0.00")))
    cr_dec = q2(sum((q2(to_decimal(r["credit"]) or Decimal("0.00")) for r in ledger_rows), Decimal("0.00")))
    is_balanced = (not arithmetic_blocked) and dr_dec > Decimal("0.00") and abs(dr_dec - cr_dec) <= Decimal("0.01")

    proposed_date = str(interp.get("voucher_date") or "").replace("-", "")
    blocking_errors: list[str] = list(interp.get("validation_errors") or [])
    if not snapshot:
        blocking_errors.append("Tally master snapshot is not synchronized. Sync masters in Settings.")
    if not vtype or vtype.strip().lower() not in _SUPPORTED_VTYPES_BY_LOW:
        blocking_errors.append(f"Voucher type '{vtype}' is unsupported or Unknown.")
    if not _is_valid_yyyymmdd(proposed_date):
        blocking_errors.append("Missing or invalid voucher date (YYYYMMDD required).")
    if arithmetic_blocked and not any("arithmetic" in e.lower() for e in blocking_errors):
        blocking_errors.append("Arithmetic mismatch detected; balanced Dr/Cr entries cannot be generated.")
    if not party_raw.strip():
        blocking_errors.append("Missing party / primary ledger name.")
    for r in ledger_rows:
        m = r.get("mapping") or {}
        st = m.get("match_status") or "UNMATCHED"
        if st in _BLOCKING_MATCH_STATUSES:
            blocking_errors.append(
                f"Ledger '{r.get('ledger') or m.get('extracted_name') or 'Unknown'}' is {st}: "
                f"{m.get('reason') or 'human resolution required.'}"
            )
    if snapshot and not arithmetic_blocked and not is_balanced:
        blocking_errors.append(f"Debit ({float(dr_dec):.2f}) and Credit ({float(cr_dec):.2f}) totals do not balance.")

    supporting_summary = []
    if isinstance(doc_for_acc, dict):
        for sd in doc_for_acc.get("supporting_documents") or []:
            supporting_summary.append({
                "source_page": sd.get("source_page"),
                "role": sd.get("role"),
                "document_type": sd.get("document_type"),
            })

    extracted_narration = _extract_narration_from_doc(doc_for_acc, interp)
    fallback_narration = f"{vtype} - {party_raw}".strip() if party_raw else str(vtype or "").strip()
    proposed_narration = extracted_narration or fallback_narration

    return {
        "batch_id": batch_id,
        "file_id": file_id,
        "has_tally_snapshot": snapshot is not None,
        "tally_company": (snapshot or {}).get("company_name") or "",
        "tally_company_gstin": comp_gstin or "",
        "available_ledgers": [l["ledger_name"] for l in (snapshot or {}).get("ledgers", [])],
        "compatible_counter_ledgers": compatible_counter_ledgers,
        "selected_counter_ledger": selected_counter_ledger,
        "available_voucher_types": [v["voucher_type_name"] for v in (snapshot or {}).get("voucher_types", []) if v.get("is_active")],
        "accounting": interp,
        "proposed_voucher_type": vtype,
        "proposed_date": proposed_date,
        "proposed_party": party_raw,
        "extracted_narration": extracted_narration,
        "proposed_narration": proposed_narration,
        "ledger_rows": ledger_rows,
        "debit_total": float(dr_dec),
        "credit_total": float(cr_dec),
        "is_balanced": is_balanced,
        "arithmetic_blocked": arithmetic_blocked,
        "unresolved_warnings": unresolved_warnings,
        "blocking_errors": blocking_errors,
        "can_confirm": len(blocking_errors) == 0,
        "is_consolidated": bool(isinstance(doc_for_acc, dict) and doc_for_acc.get("primary_role")),
        "primary_role": doc_for_acc.get("primary_role") if isinstance(doc_for_acc, dict) else None,
        "supporting_documents_summary": supporting_summary,
    }


def _is_valid_yyyymmdd(date_str: str) -> bool:
    s = str(date_str or "").strip()
    if not re.fullmatch(r"\d{8}", s):
        return False
    try:
        datetime.strptime(s, "%Y%m%d")
        return True
    except ValueError:
        return False


def evaluate_transaction_review_status(
    batch: Optional[dict[str, Any]],
    file_id: str,
    res: Optional[dict[str, Any]],
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """
    Verify review status of a transaction AND every constituent/supporting document.
    Returns `(all_reviewed, blocking_reasons, source_statuses)`.
    """
    items_by_id: dict[str, dict[str, Any]] = {}
    for it in (batch or {}).get("items") or []:
        if it.get("file_id"):
            items_by_id[str(it["file_id"])] = it
        if it.get("voucher_id"):
            items_by_id[str(it["voucher_id"])] = it

    main_item = items_by_id.get(file_id) or {}
    main_status = str(main_item.get("status") or (res or {}).get("status") or "extracted").strip().lower()
    main_name = str(
        main_item.get("filename")
        or main_item.get("relative_path")
        or (res or {}).get("filename")
        or file_id
    )

    reasons: list[str] = []
    source_statuses: list[dict[str, Any]] = []

    src_docs = (res or {}).get("source_documents")
    if isinstance(src_docs, list) and src_docs:
        for sd in src_docs:
            sfid = str(sd.get("file_id") or "")
            svid = str(sd.get("voucher_id") or sfid)
            live_item = items_by_id.get(sfid) or items_by_id.get(svid) or {}
            st = str(live_item.get("status") or sd.get("status") or "extracted").strip().lower()
            fname = str(live_item.get("filename") or sd.get("filename") or sfid or svid)
            role = str(sd.get("role") or "DOCUMENT")
            is_prim = bool(sd.get("is_primary", role in PRIMARY_ACCOUNTING_ROLES))
            source_statuses.append({
                "file_id": sfid,
                "voucher_id": svid,
                "filename": fname,
                "role": role,
                "is_primary": is_prim,
                "status": st,
                "reviewed": st in _REVIEWED_STATUSES,
            })
            if st not in _REVIEWED_STATUSES:
                kind = "primary document" if is_prim else "supporting document"
                reasons.append(
                    f"Document review required before accounting: {kind} '{fname}' ({role}, status='{st}') has not been reviewed."
                )
        # Also verify the consolidated item itself wasn't left unreviewed if someone edited it without re-marking reviewed
        if not reasons and main_status not in _REVIEWED_STATUSES:
            reasons.append(
                f"Document review required before accounting: consolidated transaction '{main_name}' (status='{main_status}') must be marked as reviewed."
            )
        return len(reasons) == 0, reasons, source_statuses

    # Single-item or pre-OCR merged multi-page transaction
    eff = ((res or {}).get("corrected_extracted") or (res or {}).get("extracted") or {}) if res else {}
    supps = eff.get("supporting_documents") or []
    source_statuses.append({
        "file_id": file_id,
        "voucher_id": str(main_item.get("voucher_id") or file_id),
        "filename": main_name,
        "role": str(eff.get("primary_role") or eff.get("document_type") or "DOCUMENT"),
        "is_primary": True,
        "status": main_status,
        "reviewed": main_status in _REVIEWED_STATUSES,
    })
    if main_status not in _REVIEWED_STATUSES:
        supp_note = ""
        if supps:
            supp_roles = ", ".join(str(s.get("document_type") or s.get("role") or "Supporting Doc") for s in supps)
            supp_note = f" (including supporting documents: {supp_roles})"
        reasons.append(
            f"Document review required before accounting: '{main_name}'{supp_note} (status='{main_status}') must be marked as reviewed in Extraction & Review."
        )
    return len(reasons) == 0, reasons, source_statuses


def validate_and_save_manual_mapping(
    *,
    snapshot: Optional[dict[str, Any]],
    extracted_name: str,
    target_ledger: str,
    voucher_type: str,
    role: str = "party",
    actor: str = "reviewer",
    approved_path: Path = DEFAULT_APPROVED_PATH,
) -> dict[str, Any]:
    """
    Validate a manual ledger mapping candidate against the synced Tally snapshot and
    required group compatibility before persisting via `save_approved_mapping()`.
    Never permits unknown ledgers, blank names, or incompatible groups.
    """
    if not snapshot or not snapshot.get("company_name"):
        raise ValueError("Tally master snapshot is not synchronized; sync masters before approving mappings.")

    clean_vtype = _SUPPORTED_VTYPES_BY_LOW.get(str(voucher_type or "").strip().lower())
    if not clean_vtype:
        raise ValueError(f"Cannot approve ledger mapping for unsupported or Unknown voucher type '{voucher_type}'.")

    clean_ext = str(extracted_name or "").strip()
    clean_target = str(target_ledger or "").strip()
    if not clean_ext:
        raise ValueError("Extracted ledger name is required for manual mapping approval.")
    if not clean_target:
        raise ValueError("Target Tally ledger selection is required for manual mapping approval.")

    ledgers = snapshot.get("ledgers") or []
    exact_matches = [l for l in ledgers if l.get("ledger_name") == clean_target]
    if len(exact_matches) != 1:
        raise ValueError(
            f"Selected target ledger '{clean_target}' must match an exact single ledger in synced Tally masters."
        )
    chosen = exact_matches[0]
    parent_group = str(chosen.get("parent_group") or "")
    ancestors = snapshot.get("group_ancestors") or {}

    clean_role = str(role or "party").strip().lower()
    if clean_role == "round_off":
        compat_roles = ("expense_or_purchase", "income_or_sales")
        is_compat = any(is_group_compatible(parent_group, clean_vtype, r, ancestors) for r in compat_roles)
        effective_save_role = "any"
    elif clean_role in ("party", "settlement", "expense_or_purchase", "income_or_sales", "tax"):
        is_compat = is_group_compatible(parent_group, clean_vtype, clean_role, ancestors)
        effective_save_role = clean_role
    else:
        raise ValueError(f"Unsupported ledger mapping role '{role}'.")

    if not is_compat:
        raise ValueError(
            f"Incompatible Tally group: ledger '{clean_target}' belongs to '{parent_group}', "
            f"which is not compatible with {clean_vtype} ({clean_role})."
        )

    return save_approved_mapping(
        company_name=str(snapshot["company_name"]),
        extracted_name=clean_ext,
        target_ledger=chosen["ledger_name"],
        role=effective_save_role,
        approved_by=(actor or "reviewer").strip() or "reviewer",
        approved_path=approved_path,
    )


def _allowed_roles_for_confirm_entry(voucher_type: str, is_party: bool, side: str) -> tuple[str, ...]:
    v_low = voucher_type.strip().lower()
    if v_low == "contra":
        return ("settlement",)
    if v_low in ("payment", "receipt"):
        if is_party:
            return ("party", "settlement", "expense_or_purchase" if v_low == "payment" else "income_or_sales")
        return ("settlement", "expense_or_purchase" if v_low == "payment" else "income_or_sales", "tax")
    if v_low in ("purchase", "debit note"):
        if is_party:
            return ("party",)
        if side == "dr":
            return ("expense_or_purchase", "tax")
        return ("income_or_sales", "expense_or_purchase")
    if v_low in ("sales", "credit note"):
        if is_party:
            return ("party",)
        if side == "cr":
            return ("income_or_sales", "tax")
        return ("expense_or_purchase", "income_or_sales")
    if v_low == "journal":
        if is_party:
            return ("party", "expense_or_purchase", "income_or_sales")
        return ("expense_or_purchase", "income_or_sales", "party", "tax")
    return ("party", "settlement", "expense_or_purchase", "income_or_sales", "tax")


def validate_confirm_submission(
    *,
    batch_id: str,
    file_id: str,
    batch: Optional[dict[str, Any]],
    res: Optional[dict[str, Any]],
    snapshot: Optional[dict[str, Any]],
    tally_cfg: dict[str, Any],
    require_review: bool,
    voucher_type: str,
    voucher_date: str,
    party_ledger: str,
    ledger_entries: list[dict[str, Any]],
    approved_path: Path = DEFAULT_APPROVED_PATH,
    save_alias_extracted_name: Optional[str] = None,
    save_alias_target_ledger: Optional[str] = None,
    save_alias_role: str = "party",
    approved_aliases: Optional[list[dict[str, Any]]] = None,
    actor: str = "reviewer",
) -> dict[str, Any]:
    """
    Authoritative backend safety validation executed before saving a Tally-ready voucher.
    Raises ValueError on any violation of Gates 1-9.
    """
    if not res or not res.get("extracted"):
        raise ValueError(f"Extracted document '{file_id}' not found in batch '{batch_id}'.")

    # Gate 1: Document review enforcement (when enabled)
    if require_review:
        rev_ok, rev_reasons, _ = evaluate_transaction_review_status(batch, file_id, res)
        if not rev_ok:
            raise ValueError(rev_reasons[0])

    # Gate 2: Voucher date present & valid YYYYMMDD
    clean_date = str(voucher_date or "").strip()
    if not _is_valid_yyyymmdd(clean_date):
        raise ValueError(f"Invalid or missing voucher_date '{voucher_date}': expected valid YYYYMMDD format.")

    # Gate 3: Voucher type supported & not Unknown
    v_canon = _SUPPORTED_VTYPES_BY_LOW.get(str(voucher_type or "").strip().lower())
    if not v_canon:
        raise ValueError(f"Unsupported or Unknown voucher type '{voucher_type}'. Select a valid accounting voucher type.")

    if not snapshot or not snapshot.get("company_name"):
        raise ValueError("Tally master snapshot is not synchronized. Synchronize Tally masters in Settings before confirming.")

    vtypes_in_snap = snapshot.get("voucher_types") or []
    if vtypes_in_snap:
        matching_vt = [v for v in vtypes_in_snap if str(v.get("voucher_type_name") or "").strip().lower() == v_canon.lower()]
        if matching_vt and matching_vt[0].get("is_active") is False:
            raise ValueError(f"Voucher type '{v_canon}' is inactive in the synchronized Tally company.")

    # Gate 9 (basic structure) & Gate 4 (party ledger present)
    clean_party = str(party_ledger or "").strip()
    if not clean_party:
        raise ValueError("Missing required transaction information: party_ledger cannot be empty.")

    if not isinstance(ledger_entries, list) or len(ledger_entries) < 2:
        raise ValueError("Missing required transaction information: at least two ledger entries (Debit and Credit) are required.")

    # Gate 8: Decimal debit/credit balance & finite positive amounts
    dr_dec = Decimal("0.00")
    cr_dec = Decimal("0.00")
    has_dr = False
    has_cr = False
    for idx, entry in enumerate(ledger_entries):
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid ledger entry at index {idx}.")
        lname = str(entry.get("ledger_name") or "").strip()
        if not lname:
            raise ValueError(f"Ledger entry #{idx + 1} is missing ledger_name.")
        deemed = str(entry.get("is_deemed_positive") or "").strip().lower()
        if deemed not in ("yes", "no"):
            raise ValueError(f"Ledger entry '{lname}' has invalid is_deemed_positive='{entry.get('is_deemed_positive')}'.")
        try:
            amt = Decimal(str(entry.get("amount")))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Ledger entry '{lname}' has invalid numeric amount '{entry.get('amount')}'.") from exc
        if not amt.is_finite() or abs(amt) <= Decimal("0.00"):
            raise ValueError(f"Ledger entry '{lname}' amount must be a positive non-zero value.")
        mag = q2(abs(amt))
        if deemed == "yes":
            dr_dec = q2(dr_dec + mag)
            has_dr = True
        else:
            cr_dec = q2(cr_dec + mag)
            has_cr = True

    if not has_dr or not has_cr or dr_dec <= Decimal("0.00") or abs(dr_dec - cr_dec) > Decimal("0.01"):
        raise ValueError(f"Voucher entries must balance within 0.01 tolerance (Dr={float(dr_dec):.2f}, Cr={float(cr_dec):.2f}).")

    # Save any validated inline manual alias approvals BEFORE checking ledger mappings
    aliases_to_save: list[dict[str, str]] = []
    if save_alias_extracted_name and save_alias_target_ledger:
        aliases_to_save.append({
            "extracted_name": save_alias_extracted_name,
            "target_ledger": save_alias_target_ledger,
            "role": save_alias_role or "party",
        })
    for al in (approved_aliases or []):
        if isinstance(al, dict) and al.get("extracted_name") and al.get("target_ledger"):
            aliases_to_save.append({
                "extracted_name": str(al["extracted_name"]),
                "target_ledger": str(al["target_ledger"]),
                "role": str(al.get("role") or "party"),
            })
    for al in aliases_to_save:
        validate_and_save_manual_mapping(
            snapshot=snapshot,
            extracted_name=al["extracted_name"],
            target_ledger=al["target_ledger"],
            voucher_type=v_canon,
            role=al["role"],
            actor=actor,
            approved_path=approved_path,
        )

    approved_mappings = load_approved_mappings(approved_path)
    doc = res.get("corrected_extracted") or res.get("extracted")
    baseline = prepare_accounting_proposal(
        batch_id=batch_id,
        file_id=file_id,
        doc=doc,
        snapshot=snapshot,
        tally_cfg=tally_cfg,
        approved_mappings=approved_mappings,
        voucher_type_override=v_canon,
    )

    # Gate 7: Document arithmetic & validation error checks
    interp_errs = list((baseline.get("accounting") or {}).get("validation_errors") or [])
    if baseline.get("arithmetic_blocked") or interp_errs:
        reason = "; ".join(interp_errs) if interp_errs else "Arithmetic reconciliation failed."
        raise ValueError(f"Arithmetic/document validation failed: {reason}")

    # Gate 4: Validate submitted party_ledger resolves cleanly to a compatible Tally ledger
    party_roles = _allowed_roles_for_confirm_entry(v_canon, True, "cr")
    party_resolutions = [
        map_ledger_name(
            extracted_name=clean_party,
            snapshot=snapshot,
            voucher_type=v_canon,
            role=r,
            approved_mappings=approved_mappings,
        )
        for r in party_roles
    ]
    party_matched = next((m for m in party_resolutions if m.get("match_status") == "MATCHED"), None)
    if not party_matched:
        incomp = next((m for m in party_resolutions if m.get("match_status") == "INCOMPATIBLE_GROUP"), None)
        if incomp:
            raise ValueError(incomp["reason"])
        raise ValueError(f"Party ledger '{clean_party}' is unresolved or requires manual approval against synced Tally masters.")

    # Check if document's extracted party was AMBIGUOUS or FUZZY_REVIEW and NOT explicitly approved
    baseline_party_rows = [r for r in (baseline.get("ledger_rows") or []) if r.get("is_party_ledger")]
    if baseline_party_rows:
        bp_map = baseline_party_rows[0].get("mapping") or {}
        bp_status = bp_map.get("match_status")
        if bp_status in ("FUZZY_REVIEW", "AMBIGUOUS", "UNMATCHED", "INCOMPATIBLE_GROUP") and bp_map.get("extracted_name"):
            explicit_party_ok = any(
                normalize_ledger_name(al["extracted_name"]) == normalize_ledger_name(bp_map["extracted_name"])
                for al in aliases_to_save
            ) or any(
                bool(e.get("is_party_ledger")) and bool(e.get("explicitly_approved"))
                for e in ledger_entries
            )
            if not explicit_party_ok:
                raise ValueError(
                    f"Party mapping for '{bp_map['extracted_name']}' is {bp_status} and requires explicit manual approval "
                    f"before confirmation."
                )

    # Gate 5 & 6: Validate every ledger entry in ledger_entries
    base_rows = baseline.get("ledger_rows") or []
    for idx, entry in enumerate(ledger_entries):
        lname = str(entry["ledger_name"]).strip()
        is_party = bool(entry.get("is_party_ledger"))
        side = "dr" if str(entry.get("is_deemed_positive")).lower() == "yes" else "cr"
        explicit_role = str(entry.get("role") or "").strip().lower()
        roles_to_check = (explicit_role,) if explicit_role in ("party", "settlement", "expense_or_purchase", "income_or_sales", "tax") else _allowed_roles_for_confirm_entry(v_canon, is_party, side)

        resolutions = [
            map_ledger_name(
                extracted_name=lname,
                snapshot=snapshot,
                voucher_type=v_canon,
                role=r,
                approved_mappings=approved_mappings,
            )
            for r in roles_to_check
        ]
        if not any(m.get("match_status") == "MATCHED" for m in resolutions):
            incomp = next((m for m in resolutions if m.get("match_status") == "INCOMPATIBLE_GROUP"), None)
            if incomp:
                raise ValueError(incomp["reason"])
            fuzzy = next((m for m in resolutions if m.get("match_status") == "FUZZY_REVIEW"), None)
            if fuzzy:
                raise ValueError(
                    f"Ledger '{lname}' resolved only as FUZZY_REVIEW -> '{fuzzy.get('matched_ledger')}'; "
                    f"select an exact ledger or explicitly approve the mapping first."
                )
            amb = next((m for m in resolutions if m.get("match_status") == "AMBIGUOUS"), None)
            if amb:
                raise ValueError(f"Ledger '{lname}' is AMBIGUOUS; select and approve a specific Tally ledger.")
            raise ValueError(f"Ledger '{lname}' is UNMATCHED against synced Tally masters.")

        # Also block unapproved FUZZY_REVIEW / AMBIGUOUS rows from baseline OCR if submitted without approval
        if idx < len(base_rows) and not entry.get("explicitly_approved"):
            bm = base_rows[idx].get("mapping") or {}
            bm_ext = str(bm.get("extracted_name") or "").strip()
            bm_status = bm.get("match_status")
            if bm_ext and bm_status == "FUZZY_REVIEW" and bm.get("matched_ledger") == lname:
                already_saved_alias = any(
                    normalize_ledger_name(al["extracted_name"]) == normalize_ledger_name(bm_ext)
                    for al in aliases_to_save
                )
                if not already_saved_alias:
                    raise ValueError(
                        f"Ledger '{lname}' was fuzzy-matched from '{bm_ext}' (FUZZY_REVIEW) and requires explicit manual approval."
                    )

    return {
        "voucher_type": v_canon,
        "voucher_date": clean_date,
        "party_ledger": party_matched["matched_ledger"] or clean_party,
        "debit_total": float(dr_dec),
        "credit_total": float(cr_dec),
    }
