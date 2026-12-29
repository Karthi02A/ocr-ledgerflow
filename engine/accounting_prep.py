from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Callable, Optional
import uuid

from engine.accounting import (
    interpret_and_validate_accounting,
    q2,
    to_decimal,
    validate_gstin_structure,
)
from engine.item_classifier import classify_and_map_line_item, classify_item_nature
from engine.transaction_grouping import (
    PRIMARY_ACCOUNTING_ROLES,
    classify_page_role,
    consolidate_transaction_pages,
)

_TALLY_POC_DIR = Path(__file__).resolve().parent.parent / "tally_integration_poc"
if str(_TALLY_POC_DIR) not in sys.path:
    sys.path.insert(0, str(_TALLY_POC_DIR))

from idempotency import (  # noqa: E402
    build_voucher_xml_with_marker,
    compute_voucher_uid,
)
from ledger_mapper import (  # noqa: E402
    DEFAULT_APPROVED_PATH,
    GROUP_COMPATIBILITY,
    is_group_compatible,
    load_approved_mappings,
    map_ledger_name,
    map_stock_item_name,
    map_unit_name,
    normalize_ledger_name,
    save_approved_mapping,
    save_approved_stock_item_mapping,
)
from master_sync import DEFAULT_SNAPSHOT_PATH, load_snapshot, sync_masters  # noqa: E402
from tally_client import build_ledger_create_xml, post_tally_xml  # noqa: E402

MASTER_AUDIT_FILE = Path("data") / "master_audit.jsonl"
_MASTER_CREATE_LOCK = threading.RLock()

_STATE_CODE_MAP: dict[str, str] = {
    "01": "Jammu & Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh",
    "05": "Uttarakhand", "06": "Haryana", "07": "Delhi", "08": "Rajasthan",
    "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim", "12": "Arunachal Pradesh",
    "13": "Nagaland", "14": "Manipur", "15": "Mizoram", "16": "Tripura",
    "17": "Meghalaya", "18": "Assam", "19": "West Bengal", "20": "Jharkhand",
    "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
    "26": "Dadra & Nagar Haveli and Daman & Diu", "27": "Maharashtra", "29": "Karnataka",
    "30": "Goa", "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu",
    "34": "Puducherry", "35": "Andaman & Nicobar Islands", "36": "Telangana",
    "37": "Andhra Pradesh", "38": "Ladakh",
}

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
_BLOCKING_MATCH_STATUSES: set[str] = {"UNMATCHED", "AMBIGUOUS", "FUZZY_REVIEW", "GSTIN_REVIEW", "INCOMPATIBLE_GROUP"}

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


def compatible_ledgers_for_role(
    snapshot: Optional[dict[str, Any]],
    voucher_type: str,
    role: str,
) -> list[str]:
    """Return sorted/ordered ledger names from snapshot compatible with (voucher_type, role)."""
    if not snapshot:
        return []
    r_low = (role or "").strip().lower()
    if r_low == "round_off":
        seen: set[str] = set()
        out: list[str] = []
        for sub_role in ("expense_or_purchase", "income_or_sales"):
            for l in _compatible_ledgers(snapshot, voucher_type, sub_role):
                name = l["ledger_name"]
                if name not in seen:
                    seen.add(name)
                    out.append(name)
        return out
    if r_low in ("party", "settlement", "expense_or_purchase", "income_or_sales", "tax"):
        return [l["ledger_name"] for l in _compatible_ledgers(snapshot, voucher_type, r_low)]
    return []


def get_compatible_ledgers_by_role(
    snapshot: Optional[dict[str, Any]],
    voucher_type: str,
) -> dict[str, list[str]]:
    """Build role-filtered ledger lists for Accounting Preparation UI."""
    roles = ("party", "tax", "settlement", "expense_or_purchase", "income_or_sales", "round_off")
    return {r: compatible_ledgers_for_role(snapshot, voucher_type, r) for r in roles}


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


_NARRATION_BOILERPLATE_MARKERS = (
    "computer generated",
    "computer genarated",
    "seal & sign",
    "seal and sign",
    "signature not required",
    "sign not required",
    "no signature required",
    "subject to",
    "jurisdiction",
    "goods once sold",
    "e. & o.e",
    "e.&o.e",
    "e&oe",
    "see overleaf",
    "received on ",
    "material received",
    "checked by ",
    "to be continued",
)


def _is_boilerplate_narration(text: str) -> bool:
    low = (text or "").strip().lower()
    return bool(low and any(m in low for m in _NARRATION_BOILERPLATE_MARKERS))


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
        if "narration" in k and not _is_boilerplate_narration(text):
            return text
        is_uncertain = bool(fld.get("uncertain")) or str(fld.get("mapping_status") or "").strip().lower() == "uncertain"
        sec_low = str(fld.get("section") or "").strip().lower()
        is_margin_note = "handwritten" in sec_low or "margin" in sec_low
        if (
            k in ("remarks", "remark", "note", "notes")
            and not fallback_remark
            and not is_uncertain
            and not is_margin_note
            and not _is_boilerplate_narration(text)
        ):
            fallback_remark = text
    if fallback_remark:
        return fallback_remark
    notes = str(interp.get("notes") or doc.get("narration") or "").strip()
    return "" if _is_boilerplate_narration(notes) else notes


def _snapshot_max_age() -> tuple[timedelta, str]:
    mins_raw = (os.getenv("TALLY_SNAPSHOT_MAX_AGE_MINUTES") or "").strip()
    if mins_raw:
        try:
            mins = float(mins_raw)
            if mins > 0:
                return timedelta(minutes=mins), f"{mins:g} minute(s)"
        except ValueError:
            pass
    hrs_raw = (os.getenv("TALLY_SNAPSHOT_MAX_AGE_HOURS") or "24").strip()
    try:
        hrs = float(hrs_raw)
        if hrs > 0:
            return timedelta(hours=hrs), f"{hrs:g} hour(s)"
    except ValueError:
        pass
    return timedelta(hours=24), "24 hour(s)"


def validate_tally_snapshot(
    snapshot: Optional[dict[str, Any]],
    tally_cfg: Optional[dict[str, Any]] = None,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Validate synced Tally master snapshot for presence, active company match,
    and timestamp freshness (`TALLY_SNAPSHOT_MAX_AGE_MINUTES` / `TALLY_SNAPSHOT_MAX_AGE_HOURS`).
    """
    configured_company = str((tally_cfg or {}).get("company_name") or "").strip()
    if not snapshot or not isinstance(snapshot, dict) or not str(snapshot.get("company_name") or "").strip():
        return {
            "valid": False,
            "is_stale": True,
            "company_mismatch": False,
            "snapshot_company": "",
            "configured_company": configured_company,
            "synced_at": None,
            "blocking_errors": [
                "Tally master snapshot is not synchronized or invalid. Synchronize Tally masters in Settings before confirming."
            ],
            "warnings": [],
        }

    snap_company = str(snapshot.get("company_name") or "").strip()
    blocking_errors: list[str] = []
    warnings: list[str] = []
    company_mismatch = False
    if configured_company and snap_company.lower() != configured_company.lower():
        company_mismatch = True
        blocking_errors.append(
            f"Tally master snapshot belongs to '{snap_company}', but active Tally company is '{configured_company}'. Re-sync masters in Settings."
        )

    synced_raw = str(snapshot.get("synced_at") or "").strip()
    is_stale = False
    if not synced_raw:
        is_stale = True
        warnings.append("Tally master snapshot is missing a sync timestamp ('synced_at'). Re-sync masters in Settings.")
    else:
        try:
            synced_dt = datetime.fromisoformat(synced_raw.replace("Z", "+00:00"))
            if synced_dt.tzinfo is None:
                synced_dt = synced_dt.replace(tzinfo=timezone.utc)
            now_dt = now or datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            max_age, label = _snapshot_max_age()
            age = now_dt - synced_dt
            if age > max_age:
                is_stale = True
                age_hrs = max(0.0, age.total_seconds() / 3600.0)
                warnings.append(
                    f"Tally master snapshot for '{snap_company}' is stale (synced {age_hrs:.1f} hour(s) ago, threshold {label}). Re-sync masters in Settings."
                )
        except ValueError:
            is_stale = True
            warnings.append(f"Tally master snapshot has an invalid 'synced_at' timestamp ('{synced_raw}'). Re-sync masters in Settings.")

    return {
        "valid": len(blocking_errors) == 0,
        "is_stale": is_stale,
        "company_mismatch": company_mismatch,
        "snapshot_company": snap_company,
        "configured_company": configured_company,
        "synced_at": synced_raw or None,
        "blocking_errors": blocking_errors,
        "warnings": warnings,
    }


def validate_gst_treatment(
    *,
    interp: dict[str, Any],
    company_gstin: Optional[str],
    voucher_type: str,
    tax_lines: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Validate GSTIN format/state-code and check intra-state (CGST+SGST) vs
    inter-state (IGST) expectations without inventing tax treatment or ledgers.
    """
    comp_raw = str(company_gstin or "").strip().upper()
    party_raw = _extract_party_gstin(interp, voucher_type).strip().upper()
    seller_g = str(interp.get("seller_gstin") or "").strip().upper()
    buyer_g = str(interp.get("buyer_gstin") or "").strip().upper()
    tax_types = {
        str(t.get("tax_type") or "").strip().upper()
        for t in (tax_lines or [])
        if str(t.get("tax_type") or "").strip()
    }
    gst_types = tax_types & {"CGST", "SGST", "IGST", "UTGST"}

    warnings: list[str] = []
    comp_gv = validate_gstin_structure(comp_raw) if comp_raw else None
    party_gv = validate_gstin_structure(party_raw) if party_raw else None
    seller_gv = validate_gstin_structure(seller_g) if seller_g else None
    buyer_gv = validate_gstin_structure(buyer_g) if buyer_g else None

    if comp_raw and comp_gv and not comp_gv.is_structurally_valid:
        warnings.append(f"Company GSTIN '{comp_raw}' is malformed ({comp_gv.reason}); cannot determine GST place of supply.")
    if party_raw and party_gv and not party_gv.is_structurally_valid:
        warnings.append(f"Supplier/party GSTIN '{party_raw}' is malformed ({party_gv.reason}); cannot determine GST place of supply.")

    comp_ok = bool(comp_gv and comp_gv.is_structurally_valid)
    party_ok = bool(party_gv and party_gv.is_structurally_valid)
    seller_ok = bool(seller_gv and seller_gv.is_structurally_valid)
    buyer_ok = bool(buyer_gv and buyer_gv.is_structurally_valid)

    company_config_missing = not comp_raw
    gst_evidence_missing = (not seller_g and not buyer_g) or not gst_types
    gst_evidence_conflict = bool(
        (comp_raw and comp_gv and not comp_gv.is_structurally_valid)
        or (party_raw and party_gv and not party_gv.is_structurally_valid)
    )

    document_supply_evidence = "missing"
    if seller_ok and buyer_ok:
        doc_intra = seller_gv.state_code == buyer_gv.state_code
        if doc_intra:
            if "IGST" in gst_types or (gst_types and not ({"CGST", "SGST"} <= gst_types)):
                document_supply_evidence = "conflicting"
                gst_evidence_conflict = True
                warnings.append(
                    f"Document GST evidence conflict: Seller state ({seller_gv.state_code}) matches Buyer state ({buyer_gv.state_code}), "
                    f"but extracted taxes are {', '.join(sorted(gst_types))}."
                )
            elif gst_types:
                document_supply_evidence = "intra_state"
        else:
            if gst_types & {"CGST", "SGST", "UTGST"}:
                document_supply_evidence = "conflicting"
                gst_evidence_conflict = True
                warnings.append(
                    f"Document GST evidence conflict: Seller state ({seller_gv.state_code}) differs from Buyer state ({buyer_gv.state_code}), "
                    f"but extracted taxes are {', '.join(sorted(gst_types))}."
                )
            elif "IGST" in gst_types:
                document_supply_evidence = "inter_state"

    if not comp_ok or not party_ok:
        if gst_types:
            if company_config_missing:
                ev_note = (
                    f" Document evidence shows {document_supply_evidence.replace('_', '-')} GST "
                    f"(Seller state {seller_gv.state_code}, Buyer state {buyer_gv.state_code}, {', '.join(sorted(gst_types))}), "
                    f"but full GST validation requires configuring Client Company GSTIN in Settings."
                    if document_supply_evidence in ("intra_state", "inter_state")
                    else ""
                )
                warnings.append(
                    f"Client company GSTIN is not configured; cannot verify GST treatment against company identity ({', '.join(sorted(gst_types))}).{ev_note}"
                )
            if not party_raw:
                warnings.append(
                    f"Missing GST evidence: supplier/party GSTIN not extracted ({', '.join(sorted(gst_types))})."
                )
        return {
            "supply_type": "undetermined",
            "document_supply_evidence": document_supply_evidence,
            "company_config_missing": company_config_missing,
            "gst_evidence_missing": gst_evidence_missing,
            "gst_evidence_conflict": gst_evidence_conflict,
            "company_state_code": comp_gv.state_code if comp_ok else "",
            "party_state_code": party_gv.state_code if party_ok else "",
            "seller_state_code": seller_gv.state_code if seller_ok else "",
            "buyer_state_code": buyer_gv.state_code if buyer_ok else "",
            "tax_types": sorted(gst_types),
            "warnings": warnings,
        }

    comp_state = comp_gv.state_code
    party_state = party_gv.state_code
    is_intra = comp_state == party_state
    supply_type = "intra_state" if is_intra else "inter_state"

    if is_intra:
        if "IGST" in gst_types or (gst_types and not ({"CGST", "SGST"} <= gst_types)):
            gst_evidence_conflict = True
            warnings.append(
                f"Intra-state GST mismatch: Company state ({comp_state}) matches party state ({party_state}); expected CGST + SGST rather than {', '.join(sorted(gst_types))}."
            )
    else:
        if "CGST" in gst_types or "SGST" in gst_types or (gst_types and "IGST" not in gst_types):
            gst_evidence_conflict = True
            warnings.append(
                f"Inter-state GST mismatch: Company state ({comp_state}) differs from party state ({party_state}); expected IGST rather than {', '.join(sorted(gst_types))}."
            )

    return {
        "supply_type": supply_type,
        "document_supply_evidence": document_supply_evidence,
        "company_config_missing": False,
        "gst_evidence_missing": gst_evidence_missing,
        "gst_evidence_conflict": gst_evidence_conflict,
        "company_state_code": comp_state,
        "party_state_code": party_state,
        "seller_state_code": seller_gv.state_code if seller_ok else "",
        "buyer_state_code": buyer_gv.state_code if buyer_ok else "",
        "tax_types": sorted(gst_types),
        "warnings": warnings,
    }


def _extract_party_gstin(interp: dict[str, Any], voucher_type: str) -> str:
    v_low = (voucher_type or "").strip().lower()
    seller_g = str(interp.get("seller_gstin") or "").strip()
    buyer_g = str(interp.get("buyer_gstin") or "").strip()
    if v_low in ("purchase", "debit note"):
        return seller_g
    if v_low in ("sales", "credit note"):
        return buyer_g
    return seller_g or buyer_g


def _validate_date_decision(
    date_conflict_requires_decision: bool,
    date_decision: Optional[dict[str, Any]],
    submitted_date: Optional[str] = None,
) -> tuple[bool, Optional[dict[str, Any]], Optional[str]]:
    """
    Single shared validation gate for conflicting-date decisions across
    prepare_accounting_proposal (can_confirm), validate_confirm_submission, and generate_voucher_xml_preview.
    """
    norm_decision: Optional[dict[str, Any]] = None
    if isinstance(date_decision, dict) and date_decision.get("confirmed_date"):
        c_yyyymmdd = str(date_decision.get("confirmed_date") or "").strip().replace("-", "")
        if _is_valid_yyyymmdd(c_yyyymmdd):
            norm_decision = dict(date_decision)
            norm_decision["confirmed_date_yyyymmdd"] = c_yyyymmdd
            norm_decision["confirmed_date"] = f"{c_yyyymmdd[0:4]}-{c_yyyymmdd[4:6]}-{c_yyyymmdd[6:8]}"

    if not date_conflict_requires_decision:
        return True, norm_decision, None

    if not norm_decision:
        return (
            False,
            None,
            "Conflicting dates detected; accountant must explicitly confirm the governing accounting date before XML preview or confirmation.",
        )

    if submitted_date is not None:
        clean_sub = str(submitted_date or "").strip().replace("-", "")
        if clean_sub != norm_decision["confirmed_date_yyyymmdd"]:
            return (
                False,
                norm_decision,
                f"Submitted voucher_date ({clean_sub}) does not match confirmed governing date ({norm_decision['confirmed_date_yyyymmdd']}).",
            )

    return True, norm_decision, None


def _format_item_description_line(li: dict[str, Any]) -> str:
    """Format a concise accounting-mode description line for Tally `<BASICUSERDESCRIPTION>` / Narration."""
    desc = " ".join(str(li.get("description") or "").splitlines()).strip()
    if not desc:
        return ""
    qty = to_decimal(li.get("quantity"))
    unit = str(li.get("unit") or "").strip()
    rate = to_decimal(li.get("rate"))
    amt = to_decimal(li.get("amount"))
    parts: list[str] = []
    if qty is not None and qty > Decimal("0"):
        q_str = f"{qty:f}".rstrip("0").rstrip(".") or str(qty)
        parts.append(f"{q_str} {unit}".strip() if unit else q_str)
    if rate is not None and rate > Decimal("0"):
        parts.append(f"@ {q2(rate)}")
    qty_rate_txt = " ".join(parts)
    if qty_rate_txt and amt is not None and amt > Decimal("0"):
        return f"{desc[:90]} | {qty_rate_txt} = {q2(amt):,}"
    if amt is not None and amt > Decimal("0"):
        return f"{desc[:90]} = {q2(amt):,}"
    return desc[:110]


def _summarize_items_for_narration(line_items_list: list[dict[str, Any]], max_len: int = 240) -> str:
    """Build compact Day Book narration item text while keeping `(+N more)` marker intact for multi-item invoices."""
    if not line_items_list:
        return ""
    first_lines = str((line_items_list[0] or {}).get("description") or "").splitlines()
    first_desc = first_lines[0].strip() if first_lines else ""
    if len(line_items_list) == 1:
        line1 = _format_item_description_line(line_items_list[0])
        return (line1 or first_desc)[:120]

    summary_chunks: list[str] = []
    seen_chunks: dict[str, int] = {}
    for li in line_items_list:
        desc_l = " ".join(str(li.get("description") or "").splitlines()).strip()
        qty = to_decimal(li.get("quantity"))
        unit = str(li.get("unit") or "").strip()
        amt = to_decimal(li.get("amount"))
        if not desc_l:
            continue
        short_d = desc_l[:40]
        if qty is not None and qty > Decimal("0"):
            q_s = f"{qty:f}".rstrip("0").rstrip(".")
            spec = f"{short_d} ({q_s} {unit})".strip() if unit else f"{short_d} ({q_s})"
        elif amt is not None and amt > Decimal("0"):
            spec = f"{short_d} ({q2(amt):,})"
        else:
            spec = short_d
        if spec in seen_chunks:
            seen_chunks[spec] += 1
        else:
            seen_chunks[spec] = 1
            summary_chunks.append(spec)

    formatted_parts = [f"{sc} x{seen_chunks[sc]}" if seen_chunks[sc] > 1 else sc for sc in summary_chunks]
    joined = ""
    for fp in formatted_parts:
        cand = f"{joined}; {fp}" if joined else fp
        if len(cand) > max_len:
            break
        joined = cand
    head = first_desc[:50] if first_desc else ""
    marker = f"{head} (+{len(line_items_list) - 1} more)" if head else f"(+{len(line_items_list) - 1} items)"
    return f"{marker} [{joined}]" if joined else marker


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
    item_ledger_overrides: Optional[dict[str, str]] = None,
    narration_override: Optional[str] = None,
    date_decision: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Build a client-independent, Decimal-exact accounting proposal and Tally ledger mapping.
    """
    comp_name = tally_cfg.get("client_company_name") or (snapshot or {}).get("company_name") or tally_cfg.get("company_name") or None
    comp_gstin = (
        tally_cfg.get("client_company_gstin")
        or (snapshot or {}).get("company_gstin")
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
    vtype_low_init = vtype.strip().lower()
    if party_ledger_override:
        party_raw = party_ledger_override
    elif vtype_low_init in ("purchase", "debit note"):
        party_raw = interp.get("seller_name") or interp.get("counterparty_name") or interp.get("buyer_name") or ""
    elif vtype_low_init in ("sales", "credit note"):
        party_raw = interp.get("buyer_name") or interp.get("counterparty_name") or interp.get("seller_name") or ""
    else:
        party_raw = (
            interp.get("counterparty_name")
            or interp.get("seller_name")
            or interp.get("buyer_name")
            or ""
        )
    party_gstin = "" if party_ledger_override else _extract_party_gstin(interp, vtype)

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
        compatible_by_role = get_compatible_ledgers_by_role(snapshot, vtype)
        v_low = vtype.strip().lower()
        bank_hints = _extract_bank_or_cash_hints(doc_for_acc, interp)

        def _row_from_map(
            mapping: dict[str, Any],
            fallback_name: str,
            dr: Decimal,
            cr: Decimal,
            is_party: bool = False,
            role_tag: str = "",
            descriptions: Optional[list[str]] = None,
        ) -> dict[str, Any]:
            if mapping.get("match_status") != "MATCHED":
                msg = mapping.get("reason") or f"Unresolved ledger ({mapping.get('match_status')})"
                if msg not in unresolved_warnings:
                    unresolved_warnings.append(msg)
            eff_role = role_tag or ("party" if is_party else "expense_or_purchase")
            proposed_master = None
            if (mapping.get("match_status") or "") == "UNMATCHED" and snapshot:
                cand_name = (fallback_name or mapping.get("extracted_name") or "").strip()
                if cand_name:
                    proposed_master = propose_missing_master(
                        extracted_name=cand_name,
                        voucher_type=vtype,
                        role=eff_role,
                        snapshot=snapshot,
                        gstin=party_gstin if is_party else "",
                    )
            row_out = {
                "ledger": mapping.get("matched_ledger") or fallback_name,
                "group": mapping.get("matched_parent_group") or "-",
                "debit": float(q2(dr)),
                "credit": float(q2(cr)),
                "mapping": mapping,
                "is_party_ledger": is_party,
                "role": role_tag,
                "role_tag": eff_role,
                "compatible_ledgers": list(compatible_by_role.get(eff_role, [])),
                "proposed_master": proposed_master,
            }
            if descriptions:
                row_out["descriptions"] = list(descriptions)
            return row_out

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

                if (
                    primary_map.get("match_status") == "UNMATCHED"
                    and primary_role == "party"
                    and not party_ledger_override
                    and snapshot
                ):
                    compat_pr = _compatible_ledgers(snapshot, vtype, "party")
                    expected_ctrl = (
                        {"sundry creditors", "creditors", "trade payables", "accounts payable"}
                        if v_low == "payment"
                        else {"sundry debtors", "debtors", "trade receivables", "accounts receivable"}
                    )
                    if len(compat_pr) == 1 and normalize_ledger_name(compat_pr[0].get("ledger_name", "")) in expected_ctrl:
                        ctrl = compat_pr[0]
                        primary_map = {
                            "extracted_name": party_raw or ctrl["ledger_name"],
                            "matched_ledger": ctrl["ledger_name"],
                            "matched_parent_group": ctrl["parent_group"],
                            "match_method": "standard_control_ledger",
                            "match_status": "MATCHED",
                            "confidence_score": 0.92,
                            "reason": f"Mapped to standard control ledger '{ctrl['ledger_name']}'; party '{party_raw}' preserved in Reference & Narration.",
                            "alternative_candidates": [],
                            "requires_human_approval": False,
                        }

                if v_low == "payment":
                    ledger_rows.append(_row_from_map(primary_map, party_raw, total_dec, Decimal("0.00"), is_party=True, role_tag=primary_role))
                    ledger_rows.append(_row_from_map(settlement_map, counter_ledger_override or "", Decimal("0.00"), total_dec, role_tag="settlement"))
                else:
                    ledger_rows.append(_row_from_map(settlement_map, counter_ledger_override or "", total_dec, Decimal("0.00"), role_tag="settlement"))
                    ledger_rows.append(_row_from_map(primary_map, party_raw, Decimal("0.00"), total_dec, is_party=True, role_tag=primary_role))

        elif v_low in ("purchase", "debit note", "sales", "credit note", "journal"):
            is_purchase_side = v_low in ("purchase", "debit note", "journal")
            counter_role = "expense_or_purchase" if is_purchase_side else "income_or_sales"

            party_map = map_ledger_name(
                extracted_name=party_raw,
                snapshot=snapshot,
                voucher_type=vtype,
                role="party",
                approved_mappings=approved_mappings,
                extracted_gstin=party_gstin,
            )
            if party_map.get("match_status") == "UNMATCHED" and not party_ledger_override and snapshot:
                compat_party = _compatible_ledgers(snapshot, vtype, "party")
                _CTRL_NAMES = {
                    "sundry creditors", "sundry debtors", "creditors", "debtors",
                    "trade payables", "trade receivables", "accounts payable", "accounts receivable",
                }
                if len(compat_party) == 1 and normalize_ledger_name(compat_party[0].get("ledger_name", "")) in _CTRL_NAMES:
                    ctrl = compat_party[0]
                    party_map = {
                        "extracted_name": party_raw or ctrl["ledger_name"],
                        "matched_ledger": ctrl["ledger_name"],
                        "matched_parent_group": ctrl["parent_group"],
                        "match_method": "standard_control_ledger",
                        "match_status": "MATCHED",
                        "confidence_score": 0.92,
                        "reason": f"Mapped to standard control ledger '{ctrl['ledger_name']}'; party '{party_raw}' preserved in Reference & Narration.",
                        "alternative_candidates": [],
                        "requires_human_approval": False,
                    }

            item_ov_map = item_ledger_overrides if isinstance(item_ledger_overrides, dict) else {}
            line_items_acc = interp.get("line_items") or []
            item_classifications: list[dict[str, Any]] = []
            if snapshot and line_items_acc and not counter_ledger_override:
                for idx_li, li in enumerate(line_items_acc, start=1):
                    if not isinstance(li, dict):
                        continue
                    li_amt = to_decimal(li.get("amount"))
                    cls_res = classify_and_map_line_item(
                        description=str(li.get("description") or "").strip(),
                        hsn=str(li.get("hsn_sac") or li.get("hsn") or "").strip(),
                        unit=str(li.get("unit") or "").strip(),
                        amount=li_amt,
                        voucher_type=vtype,
                        snapshot=snapshot,
                        approved_mappings=approved_mappings,
                        override_ledger=item_ov_map.get(str(idx_li)),
                    )
                    cls_res["line_no"] = idx_li
                    cls_res["amount"] = q2(li_amt) if li_amt is not None else Decimal("0.00")
                    cls_res["desc_line"] = _format_item_description_line(li)
                    item_classifications.append(cls_res)

            all_item_descs = [
                _format_item_description_line(li)
                for li in line_items_acc
                if isinstance(li, dict) and _format_item_description_line(li)
            ]

            counter_map = _pick_dynamic_ledger(
                snapshot=snapshot,
                voucher_type=vtype,
                role=counter_role,
                override_name=counter_ledger_override,
                approved_mappings=approved_mappings,
                hint_terms=[li.get("description", "") for li in line_items_acc],
            )
            selected_counter_ledger = counter_map.get("matched_ledger") or counter_ledger_override or ""

            if base_dec is not None and base_dec > Decimal("0.00"):
                # Group per-item CapEx/OpEx ledger allocations when all line items have positive amounts
                use_item_split = (
                    not counter_ledger_override
                    and len(item_classifications) >= 1
                    and all(ic["amount"] > Decimal("0.00") and ic.get("mapping") for ic in item_classifications)
                )
                grouped_item_buckets: list[tuple[dict[str, Any], Decimal, list[str]]] = []
                if use_item_split:
                    bucket_map: dict[tuple[str, str], dict[str, Any]] = {}
                    for ic in item_classifications:
                        lname = str(ic.get("ledger") or "").strip()
                        mstat = str(ic.get("match_status") or "UNMATCHED")
                        bkey = (lname, mstat) if lname else (f"__unmatched_{ic['line_no']}", mstat)
                        if bkey not in bucket_map:
                            bucket_map[bkey] = {"map": ic["mapping"], "amt": Decimal("0.00"), "descs": []}
                        bucket_map[bkey]["amt"] += ic["amount"]
                        if ic.get("desc_line"):
                            bucket_map[bkey]["descs"].append(ic["desc_line"])
                    grouped_item_buckets = [(v["map"], q2(v["amt"]), v["descs"]) for v in bucket_map.values()]
                    sum_grouped = q2(sum((amt for _, amt, _ in grouped_item_buckets), Decimal("0.00")))
                    # Only use multi-bucket split when item totals align with base_dec (within ₹1 rounding/discount tolerance)
                    if abs(base_dec - sum_grouped) <= Decimal("1.00") and len(grouped_item_buckets) >= 1:
                        delta = q2(base_dec - sum_grouped)
                        if delta != Decimal("0.00"):
                            max_i = max(range(len(grouped_item_buckets)), key=lambda i: grouped_item_buckets[i][1])
                            m_top, a_top, d_top = grouped_item_buckets[max_i]
                            grouped_item_buckets[max_i] = (m_top, q2(a_top + delta), d_top)
                    else:
                        grouped_item_buckets = []

                if len(grouped_item_buckets) >= 2:
                    selected_counter_ledger = grouped_item_buckets[0][0].get("matched_ledger") or selected_counter_ledger
                    for b_map, b_amt, b_descs in grouped_item_buckets:
                        if b_amt <= Decimal("0.00"):
                            continue
                        dr, cr = (b_amt, Decimal("0.00")) if is_purchase_side else (Decimal("0.00"), b_amt)
                        ledger_rows.append(_row_from_map(b_map, b_map.get("matched_ledger") or "", dr, cr, role_tag=counter_role, descriptions=b_descs))
                elif len(grouped_item_buckets) == 1 and grouped_item_buckets[0][0].get("match_status") == "MATCHED":
                    single_map, _, single_descs = grouped_item_buckets[0]
                    selected_counter_ledger = single_map.get("matched_ledger") or selected_counter_ledger
                    dr, cr = (base_dec, Decimal("0.00")) if is_purchase_side else (Decimal("0.00"), base_dec)
                    ledger_rows.append(_row_from_map(single_map, selected_counter_ledger, dr, cr, role_tag=counter_role, descriptions=single_descs or all_item_descs))
                else:
                    dr, cr = (base_dec, Decimal("0.00")) if is_purchase_side else (Decimal("0.00"), base_dec)
                    ledger_rows.append(_row_from_map(counter_map, counter_ledger_override or "", dr, cr, role_tag=counter_role, descriptions=all_item_descs))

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

        else:
            # Unknown or unsupported voucher type: do NOT guess income_or_sales or party Dr/Cr direction
            unresolved_warnings.append(
                "Transaction direction is Unknown: configure Client Company Name / GSTIN in Settings "
                "(or select a controlled Voucher Type override) before mapping accounting ledgers."
            )

    # Consolidate multi-HSN tax rows that resolve to the same Tally tax ledger & Dr/Cr side
    consolidated_rows: list[dict[str, Any]] = []
    tax_merge_idx: dict[tuple[str, str, str], int] = {}
    for row in ledger_rows:
        m = row.get("mapping") or {}
        lname = str(row.get("ledger") or "").strip()
        m_status = str(m.get("match_status") or "")
        side_key = "dr" if float(row.get("debit") or 0) > 0 else "cr"
        if row.get("role") == "tax" and lname and m_status == "MATCHED":
            tkey = (lname, side_key, m_status)
            if tkey in tax_merge_idx:
                prev = consolidated_rows[tax_merge_idx[tkey]]
                prev["debit"] = float(q2(Decimal(str(prev["debit"])) + Decimal(str(row["debit"]))))
                prev["credit"] = float(q2(Decimal(str(prev["credit"])) + Decimal(str(row["credit"]))))
                continue
            tax_merge_idx[tkey] = len(consolidated_rows)
        consolidated_rows.append(row)
    ledger_rows = consolidated_rows

    dr_dec = q2(sum((q2(to_decimal(r["debit"]) or Decimal("0.00")) for r in ledger_rows), Decimal("0.00")))
    cr_dec = q2(sum((q2(to_decimal(r["credit"]) or Decimal("0.00")) for r in ledger_rows), Decimal("0.00")))
    is_balanced = (not arithmetic_blocked) and dr_dec > Decimal("0.00") and abs(dr_dec - cr_dec) <= Decimal("0.01")

    proposed_date = str(interp.get("voucher_date") or "").replace("-", "")
    proposed_governing_date = proposed_date

    # Enrich date candidates with human-readable source document names
    primary_doc_label = (
        str((doc_for_acc or {}).get("document_type") or "").strip()
        or "Primary Invoice"
    ) if isinstance(doc_for_acc, dict) else "Primary Document"
    sup_docs = (doc_for_acc.get("supporting_documents") or []) if isinstance(doc_for_acc, dict) else []
    sup_doc_label = (
        str(sup_docs[0].get("document_type") or sup_docs[0].get("role") or "Supporting Document").strip()
        if sup_docs and isinstance(sup_docs[0], dict)
        else "Supporting Document"
    )
    enriched_date_candidates: list[dict[str, Any]] = []
    for dc in (interp.get("date_candidates") or []):
        item = dict(dc)
        if not item.get("source_document"):
            item["source_document"] = primary_doc_label if item.get("source_role") == "primary" else sup_doc_label
        enriched_date_candidates.append(item)

    date_conflict = bool(interp.get("date_conflict_requires_decision"))
    date_ok, norm_decision, date_err = _validate_date_decision(date_conflict, date_decision)

    if date_conflict:
        if date_ok and norm_decision:
            governing_date_confirmed = True
            date_decision_status = "confirmed"
            proposed_date = norm_decision["confirmed_date_yyyymmdd"]
            # Remove unresolved-date warning and replace with informational confirmation notice
            orig_warns = list(interp.get("validation_warnings") or [])
            filtered_warns = [
                w for w in orig_warns
                if not ("conflicting dates detected" in w.lower() and "confirm governing accounting date" in w.lower())
            ]
            distinct_iso_dates: list[str] = []
            for dc in enriched_date_candidates:
                d_iso = str(dc.get("date") or "").strip()
                if d_iso and d_iso not in distinct_iso_dates:
                    distinct_iso_dates.append(d_iso)
            info_msg = (
                f"Multiple dates detected ({', '.join(distinct_iso_dates)}); "
                f"accountant selected governing date {norm_decision['confirmed_date']}."
            )
            if info_msg not in filtered_warns:
                filtered_warns.append(info_msg)
            interp["validation_warnings"] = filtered_warns
        else:
            governing_date_confirmed = False
            date_decision_status = "pending"
    else:
        governing_date_confirmed = True
        date_decision_status = "not_required"
        if norm_decision:
            proposed_date = norm_decision["confirmed_date_yyyymmdd"]

    snap_validation = validate_tally_snapshot(snapshot, tally_cfg)
    gst_validation = validate_gst_treatment(
        interp=interp,
        company_gstin=comp_gstin,
        voucher_type=vtype,
        tax_lines=tax_lines,
    )

    for w in snap_validation.get("warnings") or []:
        if w not in unresolved_warnings:
            unresolved_warnings.append(w)
    for w in gst_validation.get("warnings") or []:
        if w not in unresolved_warnings:
            unresolved_warnings.append(w)

    blocking_errors: list[str] = list(interp.get("validation_errors") or [])
    for err in snap_validation.get("blocking_errors") or []:
        if err not in blocking_errors:
            blocking_errors.append(err)
    if not vtype or vtype.strip().lower() not in _SUPPORTED_VTYPES_BY_LOW:
        blocking_errors.append(
            f"Voucher type '{vtype}' is unsupported or Unknown: configure Client Company Name / GSTIN in Settings "
            "or choose a controlled Voucher Type override."
        )
    if not _is_valid_yyyymmdd(proposed_date):
        blocking_errors.append("Missing or invalid voucher date (YYYYMMDD required).")
    if date_conflict and not governing_date_confirmed and date_err:
        blocking_errors.append(date_err)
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
    if snapshot and not arithmetic_blocked and not is_balanced and vtype.strip().lower() in _SUPPORTED_VTYPES_BY_LOW:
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
    inv_ref = str(interp.get("voucher_number") or interp.get("reference_number") or "").strip()
    line_items_list = interp.get("line_items") or []
    party_gst_note = f" ({party_gstin})" if party_gstin and party_raw and party_raw.strip().lower() in ("sundry creditors", "sundry debtors") else (f" ({party_gstin})" if party_gstin else "")
    base_narr = f"{vtype} - {party_raw}{party_gst_note if ledger_rows and any((r.get('mapping') or {}).get('match_method') == 'standard_control_ledger' for r in ledger_rows) else ''}".strip() if party_raw else str(vtype or "").strip()
    extra_parts = [base_narr] if base_narr else []
    if inv_ref:
        extra_parts.append(f"Ref: {inv_ref}")
    items_narr = _summarize_items_for_narration(line_items_list)
    if items_narr:
        extra_parts.append(items_narr)
    fallback_narration = " | ".join(extra_parts)
    clean_narr_override = (narration_override or "").strip()
    proposed_narration = clean_narr_override or extracted_narration or fallback_narration
    tally_capabilities = get_tally_capabilities(snapshot, vtype, has_tax_lines=bool(tax_lines))
    stock_item_rows = _map_extracted_line_items(interp, snapshot, approved_mappings=approved_mappings)
    cls_by_line = {ic["line_no"]: ic for ic in locals().get("item_classifications", [])}
    for srow in stock_item_rows:
        ic = cls_by_line.get(srow.get("line_no"))
        if ic:
            srow["expenditure_type"] = ic.get("expenditure_type")
            srow["expenditure_reason"] = ic.get("expenditure_reason")
            srow["assigned_ledger"] = ic.get("ledger")
            srow["assigned_group"] = ic.get("parent_group")
            srow["ledger_match_status"] = ic.get("match_status")
            srow["ledger_reason"] = ic.get("reason")

    return {
        "batch_id": batch_id,
        "file_id": file_id,
        "has_tally_snapshot": snapshot is not None,
        "tally_company": (snapshot or {}).get("company_name") or "",
        "tally_company_gstin": comp_gstin or "",
        "snapshot_validation": snap_validation,
        "gst_validation": gst_validation,
        "tally_capabilities": tally_capabilities,
        "available_ledgers": [l["ledger_name"] for l in (snapshot or {}).get("ledgers", [])],
        "compatible_ledgers_by_role": get_compatible_ledgers_by_role(snapshot, vtype),
        "compatible_counter_ledgers": compatible_counter_ledgers,
        "selected_counter_ledger": selected_counter_ledger,
        "available_voucher_types": tally_capabilities["active_voucher_types"],
        "available_stock_items": [si["stock_item_name"] for si in (snapshot or {}).get("stock_items", [])],
        "available_units": [u["unit_name"] for u in (snapshot or {}).get("units", [])],
        "stock_item_rows": stock_item_rows,
        "accounting": interp,
        "proposed_voucher_type": vtype,
        "proposed_date": proposed_date,
        "proposed_governing_date": proposed_governing_date,
        "date_conflict_requires_decision": date_conflict,
        "date_decision_status": date_decision_status,
        "governing_date_confirmed": governing_date_confirmed,
        "date_decision": norm_decision,
        "date_candidates": enriched_date_candidates,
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
        "proposed_missing_masters": [
            r["proposed_master"] for r in ledger_rows if r.get("proposed_master")
        ],
    }


def get_tally_capabilities(
    snapshot: Optional[dict[str, Any]],
    voucher_type: str,
    *,
    has_tax_lines: bool = False,
) -> dict[str, Any]:
    """Derive Tally-driven capabilities and voucher-type-specific dynamic field metadata from synced masters."""
    vtypes_raw = (snapshot or {}).get("voucher_types") or []
    active_vtypes = [
        str(v.get("voucher_type_name") or "").strip()
        for v in vtypes_raw
        if v.get("is_active")
        and str(v.get("underlying_type") or v.get("voucher_type_name") or "").strip().lower() in _SUPPORTED_VTYPES_BY_LOW
    ]
    if not active_vtypes:
        active_vtypes = list(SUPPORTED_VOUCHER_TYPES)

    v_low = (voucher_type or "").strip().lower()
    v_meta = next(
        (v for v in vtypes_raw if str(v.get("voucher_type_name") or "").strip().lower() == v_low),
        None,
    )
    affects_stock = bool(v_meta.get("affects_stock")) if v_meta else (v_low in ("purchase", "sales", "debit note", "credit note"))
    stock_items = list((snapshot or {}).get("stock_items") or [])
    units = list((snapshot or {}).get("units") or [])
    ledgers = list((snapshot or {}).get("ledgers") or [])
    ancestors = (snapshot or {}).get("group_ancestors") or {}
    has_gst_ledgers = any(
        is_group_compatible(l.get("parent_group", ""), voucher_type or "Purchase", "tax", ancestors)
        for l in ledgers
    )
    has_inventory = len(stock_items) > 0
    gst_section_enabled = v_low in ("purchase", "sales", "debit note", "credit note") and (has_gst_ledgers or has_tax_lines)

    if v_low in ("purchase", "sales", "debit note", "credit note"):
        dynamic_fields = [
            {"key": "voucher_date", "label": "Invoice / Voucher Date (YYYYMMDD)", "required": True},
            {"key": "reference", "label": "Supplier Invoice / Bill No" if v_low in ("purchase", "debit note") else "Invoice / Reference No", "required": False},
            {"key": "party_ledger", "label": "Supplier Ledger" if v_low in ("purchase", "debit note") else "Customer / Party Ledger", "required": True},
            {"key": "counter_ledger", "label": "Purchase / Expense Ledger" if v_low in ("purchase", "debit note") else "Sales / Income Ledger", "required": True},
            {"key": "gst_section", "label": "GST / Tax Ledgers", "enabled": gst_section_enabled},
            {"key": "inventory_items", "label": "Stock Items & Units", "enabled": has_inventory and affects_stock},
        ]
    elif v_low in ("payment", "receipt"):
        dynamic_fields = [
            {"key": "voucher_date", "label": "Voucher Date (YYYYMMDD)", "required": True},
            {"key": "party_ledger", "label": "Paid To / Expense Ledger" if v_low == "payment" else "Received From / Income Ledger", "required": True},
            {"key": "counter_ledger", "label": "Bank / Cash Settlement Account", "required": True},
            {"key": "reference", "label": "Cheque / UTR / Instrument Ref", "required": False},
        ]
    elif v_low == "contra":
        dynamic_fields = [
            {"key": "voucher_date", "label": "Transfer Date (YYYYMMDD)", "required": True},
            {"key": "party_ledger", "label": "Source Bank / Cash Account", "required": True},
            {"key": "counter_ledger", "label": "Destination Bank / Cash Account", "required": True},
            {"key": "reference", "label": "Cheque / Transfer Ref", "required": False},
        ]
    else:
        dynamic_fields = [
            {"key": "voucher_date", "label": "Voucher Date (YYYYMMDD)", "required": True},
            {"key": "party_ledger", "label": "Primary / Debit Ledger", "required": True},
            {"key": "reference", "label": "Reference No", "required": False},
        ]

    return {
        "active_voucher_types": active_vtypes,
        "total_voucher_types_count": len(vtypes_raw),
        "has_inventory": has_inventory,
        "inventory_mode": "inventory" if (has_inventory and affects_stock) else "accounting_only",
        "has_gst_ledgers": has_gst_ledgers,
        "gst_enabled": gst_section_enabled,
        "voucher_affects_stock": affects_stock,
        "stock_items_count": len(stock_items),
        "units_count": len(units),
        "dynamic_fields": dynamic_fields,
    }


def _map_extracted_line_items(
    interp: dict[str, Any],
    snapshot: Optional[dict[str, Any]],
    approved_mappings: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Map OCR-extracted line items against synced Tally stock items and units without modifying OCR data."""
    rows: list[dict[str, Any]] = []
    for idx, li in enumerate(interp.get("line_items") or [], start=1):
        if not isinstance(li, dict):
            continue
        desc = str(li.get("description") or "").strip()
        hsn_val = str(li.get("hsn_sac") or li.get("hsn") or "").strip()
        qty = li.get("quantity")
        unit = str(li.get("unit") or "").strip()
        rate = li.get("rate")
        amount = li.get("amount")
        item_nature, nature_reason = classify_item_nature(desc, hsn_sac=hsn_val, unit=unit)
        if item_nature == "SERVICE":
            si_map = {
                "extracted_name": desc,
                "matched_stock_item": None,
                "matched_parent_group": None,
                "base_units": "",
                "match_method": "service_accounting_only",
                "match_status": "SERVICE_NO_STOCK",
                "confidence_score": 1.0,
                "reason": nature_reason,
                "alternative_candidates": [],
                "requires_human_approval": False,
            }
        else:
            si_map = map_stock_item_name(desc, snapshot, approved_mappings=approved_mappings)
        u_map = map_unit_name(unit, snapshot)
        rows.append(
            {
                "line_no": idx,
                "description": desc,
                "hsn": hsn_val,
                "hsn_sac": hsn_val,
                "item_nature": item_nature,
                "item_nature_reason": nature_reason,
                "quantity": qty,
                "unit": unit,
                "rate": rate,
                "amount": amount,
                "stock_item_mapping": si_map,
                "unit_mapping": u_map,
            }
        )
    return rows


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
            live_st = str(live_item.get("status") or "").strip().lower()
            sd_st = str(sd.get("status") or "").strip().lower()
            # If parent consolidated transaction + source_documents entry were both explicitly signed off as reviewed,
            # preserve reviewed status even if a multi-level nested manifest item remained at initial 'extracted'.
            if main_status in _REVIEWED_STATUSES and sd_st in _REVIEWED_STATUSES and live_st in ("", "extracted"):
                st = sd_st
            else:
                st = live_st or sd_st or "extracted"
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

    entry = save_approved_mapping(
        company_name=str(snapshot["company_name"]),
        extracted_name=clean_ext,
        target_ledger=chosen["ledger_name"],
        role=effective_save_role,
        approved_by=(actor or "reviewer").strip() or "reviewer",
        approved_path=approved_path,
    )
    _append_master_audit(
        operation="approve_mapping",
        company_name=str(snapshot["company_name"]),
        actor=(actor or "reviewer").strip() or "reviewer",
        details={
            "extracted_name": clean_ext,
            "target_ledger": chosen["ledger_name"],
            "role": effective_save_role,
            "voucher_type": clean_vtype,
            "previous_target_ledger": entry.get("previous_target_ledger"),
        },
    )
    return entry


def _append_master_audit(
    *,
    operation: str,
    company_name: str,
    actor: str,
    details: dict[str, Any],
    audit_path: Path = MASTER_AUDIT_FILE,
) -> None:
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        ev = {
            "event_id": f"mevt_{uuid.uuid4().hex[:12]}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operation": operation,
            "company_name": company_name,
            "actor": actor,
            "details": details,
        }
        with audit_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def compatible_parent_groups_for_role(
    snapshot: Optional[dict[str, Any]],
    voucher_type: str,
    role: str,
) -> list[str]:
    """Return synced Tally groups compatible with (voucher_type, role), preserving standard group priority."""
    if not snapshot:
        return []
    groups = snapshot.get("groups") or []
    ancestors = snapshot.get("group_ancestors") or {}
    v_low = str(voucher_type or "").strip().lower()
    r_low = str(role or "party").strip().lower()
    eff_role = "expense_or_purchase" if r_low == "round_off" else r_low
    preferred_roots = GROUP_COMPATIBILITY.get((v_low, eff_role), set())

    compat = [
        str(g.get("group_name") or "").strip()
        for g in groups
        if g.get("group_name") and is_group_compatible(str(g["group_name"]), voucher_type, eff_role, ancestors)
    ]
    # Sort preferred standard groups first, then alphabetical
    return sorted(set(compat), key=lambda name: (0 if name in preferred_roots else 1, name.lower()))


def propose_missing_master(
    *,
    extracted_name: str,
    voucher_type: str,
    role: str,
    snapshot: dict[str, Any],
    gstin: str = "",
) -> dict[str, Any]:
    """Prepare a validated proposed Tally ledger master for an UNMATCHED item (requires human approval)."""
    clean_name = re.sub(r"\s+", " ", str(extracted_name or "").strip())
    clean_gstin = re.sub(r"\s+", "", str(gstin or "").strip().upper())
    compat_groups = compatible_parent_groups_for_role(snapshot, voucher_type, role)

    # Choose default parent group dynamically from compatible groups
    v_low = str(voucher_type or "").strip().lower()
    r_low = str(role or "party").strip().lower()
    default_group = ""
    group_reason = ""
    if compat_groups:
        if r_low == "party" and v_low in ("purchase", "debit note") and "Sundry Creditors" in compat_groups:
            default_group = "Sundry Creditors"
            group_reason = f"Deterministic rule: {voucher_type} party maps to 'Sundry Creditors'."
        elif r_low == "party" and v_low in ("sales", "credit note") and "Sundry Debtors" in compat_groups:
            default_group = "Sundry Debtors"
            group_reason = f"Deterministic rule: {voucher_type} party maps to 'Sundry Debtors'."
        elif r_low == "expense_or_purchase" and "Purchase Accounts" in compat_groups and v_low in ("purchase", "debit note"):
            default_group = "Purchase Accounts"
            group_reason = f"Deterministic rule: {voucher_type} counter ledger maps to 'Purchase Accounts'."
        elif r_low == "income_or_sales" and "Sales Accounts" in compat_groups and v_low in ("sales", "credit note"):
            default_group = "Sales Accounts"
            group_reason = f"Deterministic rule: {voucher_type} counter ledger maps to 'Sales Accounts'."
        elif r_low == "tax" and "Duties & Taxes" in compat_groups:
            default_group = "Duties & Taxes"
            group_reason = "Deterministic rule: GST/tax ledger maps to 'Duties & Taxes'."
        else:
            default_group = compat_groups[0]
            group_reason = f"Selected first compatible group alphabetically ('{default_group}') from {len(compat_groups)} compatible group(s); verify before creation."

    state = ""
    gstin_valid = False
    if clean_gstin:
        gv = validate_gstin_structure(clean_gstin)
        gstin_valid = gv.is_structurally_valid
        if gstin_valid and gv.state_code:
            state = _STATE_CODE_MAP.get(gv.state_code, "")

    return {
        "ledger_name": clean_name,
        "role": r_low,
        "voucher_type": voucher_type,
        "recommended_parent_group": default_group,
        "parent_group_reason": group_reason,
        "compatible_parent_groups": compat_groups,
        "gstin": clean_gstin if gstin_valid else "",
        "raw_gstin": clean_gstin,
        "gstin_valid": gstin_valid,
        "state": state,
        "is_billwise_on": r_low == "party" and default_group in ("Sundry Creditors", "Sundry Debtors"),
        "requires_user_approval": True,
    }


def create_tally_ledger(
    *,
    snapshot: Optional[dict[str, Any]],
    tally_cfg: dict[str, Any],
    ledger_name: str,
    parent_group: str,
    voucher_type: str,
    role: str = "party",
    gstin: str = "",
    state: str = "",
    is_billwise_on: Optional[bool] = None,
    gst_duty_head: str = "",
    approved_by_user: bool = False,
    actor: str = "reviewer",
    snapshot_path: Path = DEFAULT_SNAPSHOT_PATH,
    audit_path: Path = MASTER_AUDIT_FILE,
    post_fn: Optional[Callable[[str], dict[str, Any]]] = None,
    sync_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    Validate, prevent duplicates, create a ledger master in TallyPrime after explicit user
    approval, re-sync Tally masters, and verify the new ledger exists in the refreshed snapshot.
    """
    if not approved_by_user:
        raise ValueError("Explicit user approval is required before creating a ledger in Tally.")

    with _MASTER_CREATE_LOCK:
        # Refresh snapshot from disk inside lock to prevent concurrent duplicate creations
        if snapshot_path.exists():
            disk_snap = load_snapshot(snapshot_path)
            if disk_snap and disk_snap.get("company_name"):
                snapshot = disk_snap

        snap_val = validate_tally_snapshot(snapshot, tally_cfg)
        if not snap_val["valid"] or not snapshot:
            raise ValueError(
                (snap_val.get("blocking_errors") or ["Valid synchronized Tally master snapshot is required."])[0]
            )

        company_name = str(snapshot["company_name"]).strip()
        clean_name = re.sub(r"\s+", " ", str(ledger_name or "").strip())
        clean_group = str(parent_group or "").strip()
        clean_vtype = _SUPPORTED_VTYPES_BY_LOW.get(str(voucher_type or "").strip().lower())
        clean_role = str(role or "party").strip().lower()
        clean_gstin = re.sub(r"\s+", "", str(gstin or "").strip().upper())
        clean_state = str(state or "").strip()

        if not clean_name:
            raise ValueError("Ledger name is required.")
        if not clean_group:
            raise ValueError("Parent group is required.")
        if not clean_vtype:
            raise ValueError(f"Unsupported or Unknown voucher type '{voucher_type}'.")

        groups = snapshot.get("groups") or []
        if not any(str(g.get("group_name") or "").strip() == clean_group for g in groups):
            raise ValueError(f"Parent group '{clean_group}' does not exist in synced Tally company '{company_name}'.")
        ancestors = snapshot.get("group_ancestors") or {}
        eff_role = "expense_or_purchase" if clean_role == "round_off" else clean_role
        if not is_group_compatible(clean_group, clean_vtype, eff_role, ancestors):
            raise ValueError(
                f"Parent group '{clean_group}' is not compatible with {clean_vtype} ({clean_role})."
            )

        if clean_gstin:
            gv = validate_gstin_structure(clean_gstin)
            if not gv.is_structurally_valid:
                raise ValueError(f"Invalid GSTIN '{clean_gstin}': {gv.reason}")
            if not clean_state and gv.state_code:
                clean_state = _STATE_CODE_MAP.get(gv.state_code, "")

        # Duplicate prevention (name globally; GSTIN within compatible group/role)
        norm_new = normalize_ledger_name(clean_name)
        gstin_warnings: list[str] = []
        for existing in snapshot.get("ledgers") or []:
            ex_name = str(existing.get("ledger_name") or "").strip()
            ex_group = str(existing.get("parent_group") or "").strip()
            ex_gstin = re.sub(r"\s+", "", str(existing.get("gstin") or "").strip().upper())
            if ex_name.lower() == clean_name.lower() or (norm_new and normalize_ledger_name(ex_name) == norm_new):
                raise ValueError(
                    f"Duplicate ledger prevented: '{ex_name}' already exists in Tally company '{company_name}'."
                )
            if clean_gstin and ex_gstin and ex_gstin == clean_gstin:
                if is_group_compatible(ex_group, clean_vtype, eff_role, ancestors):
                    raise ValueError(
                        f"Duplicate GSTIN prevented: '{ex_name}' ({ex_group}) already uses GSTIN '{clean_gstin}'."
                    )
                gstin_warnings.append(
                    f"Note: existing ledger '{ex_name}' ({ex_group}) also uses GSTIN '{clean_gstin}'."
                )

        billwise = (
            bool(is_billwise_on)
            if is_billwise_on is not None
            else (clean_role == "party" and clean_group in ("Sundry Creditors", "Sundry Debtors"))
        )
        xml_payload = build_ledger_create_xml(
            company_name=company_name,
            ledger_name=clean_name,
            parent_group=clean_group,
            gstin=clean_gstin,
            state=clean_state,
            is_billwise_on=billwise,
            gst_duty_head=gst_duty_head,
        )

        host = str(tally_cfg.get("host") or "localhost").strip()
        port = int(tally_cfg.get("port") or 9100)
        t_url = f"http://{host}:{port}"
        effective_post = post_fn or (lambda xp: post_tally_xml(xp, url=t_url))
        effective_sync = sync_fn or (
            lambda **kw: sync_masters(
                company_name=company_name,
                snapshot_path=snapshot_path,
                post_fn=effective_post,
            )
        )
        tally_res = effective_post(xml_payload)

        created_ok = bool(tally_res.get("ok"))
        root = tally_res.get("root")
        if created_ok and root is not None:
            cr_el = root.find(".//CREATED")
            if cr_el is not None and (cr_el.text or "").strip().isdigit():
                created_ok = int(cr_el.text.strip()) >= 1 or created_ok

        err_low = str(tally_res.get("error") or "").lower()
        is_timeout = not created_ok and ("timeout" in err_low or "timed out" in err_low)
        if is_timeout:
            # Timeout after potentially successful creation: sync & check if ledger was actually created
            sync_res_t = effective_sync(company_name=company_name, snapshot_path=snapshot_path, post_fn=effective_post)
            snap_t = sync_res_t.get("snapshot") if sync_res_t.get("ok") else snapshot
            found_after_timeout = bool(
                sync_res_t.get("ok")
                and snap_t
                and any(str(l.get("ledger_name") or "").strip().lower() == clean_name.lower() for l in (snap_t.get("ledgers") or []))
            )
            if found_after_timeout:
                _append_master_audit(
                    operation="create_ledger_recovered_after_timeout",
                    company_name=company_name,
                    actor=actor,
                    details={"ledger_name": clean_name, "parent_group": clean_group, "gstin": clean_gstin},
                    audit_path=audit_path,
                )
                return {
                    "ok": True,
                    "created": True,
                    "sync_ok": True,
                    "verified_in_snapshot": True,
                    "recovered_after_timeout": True,
                    "ledger_name": clean_name,
                    "parent_group": clean_group,
                    "gstin": clean_gstin,
                    "state": clean_state,
                    "warnings": gstin_warnings,
                    "error": None,
                    "snapshot": snap_t,
                }

        if not created_ok:
            err_msg = tally_res.get("error") or "TallyPrime rejected ledger creation."
            _append_master_audit(
                operation="create_ledger_failed",
                company_name=company_name,
                actor=actor,
                details={"ledger_name": clean_name, "parent_group": clean_group, "gstin": clean_gstin, "error": err_msg},
                audit_path=audit_path,
            )
            return {
                "ok": False,
                "created": False,
                "verified_in_snapshot": False,
                "ledger_name": clean_name,
                "parent_group": clean_group,
                "error": err_msg,
                "snapshot": snapshot,
            }

        sync_res = effective_sync(company_name=company_name, snapshot_path=snapshot_path, post_fn=effective_post)
        refreshed_snap = sync_res.get("snapshot") if sync_res.get("ok") else snapshot
        verified = bool(
            sync_res.get("ok")
            and refreshed_snap
            and any(
                str(l.get("ledger_name") or "").strip().lower() == clean_name.lower()
                for l in (refreshed_snap.get("ledgers") or [])
            )
        )

        _append_master_audit(
            operation="create_ledger",
            company_name=company_name,
            actor=actor,
            details={
                "ledger_name": clean_name,
                "parent_group": clean_group,
                "gstin": clean_gstin,
                "state": clean_state,
                "sync_ok": bool(sync_res.get("ok")),
                "verified_in_snapshot": verified,
            },
            audit_path=audit_path,
        )

        return {
            "ok": verified,
            "created": True,
            "sync_ok": bool(sync_res.get("ok")),
            "verified_in_snapshot": verified,
            "ledger_name": clean_name,
            "parent_group": clean_group,
            "gstin": clean_gstin,
            "state": clean_state,
            "warnings": gstin_warnings,
            "error": None if verified else (sync_res.get("error") or "Created in Tally but not yet verified in refreshed snapshot."),
            "snapshot": refreshed_snap,
        }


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


def validate_inventory_entries_submission(
    inventory_entries: Optional[list[dict[str, Any]]],
    *,
    snapshot: Optional[dict[str, Any]],
    voucher_type: str,
    ledger_entries: list[dict[str, Any]],
    require_synced_masters: bool = True,
) -> list[dict[str, Any]]:
    """
    Validate submitted inventory_entries against synced Tally masters, units, quantities/amounts,
    and corresponding accounting ledger allocations before confirmation or XML generation.
    """
    clean_entries = [
        ie for ie in (inventory_entries or [])
        if isinstance(ie, dict) and str(ie.get("stock_item_name") or "").strip()
    ]
    if not clean_entries:
        return []

    v_low = str(voucher_type or "").strip().lower()
    if v_low not in ("purchase", "sales", "debit note", "credit note"):
        raise ValueError(f"Inventory Stock Items are not supported on '{voucher_type}' vouchers.")

    is_purchase_side = v_low in ("purchase", "debit note")
    expected_deemed = "yes" if is_purchase_side else "no"
    ledger_totals_by_low: dict[str, Decimal] = {}
    for le in ledger_entries or []:
        if not isinstance(le, dict) or le.get("is_party_ledger"):
            continue
        if str(le.get("is_deemed_positive") or "").strip().lower() != expected_deemed:
            continue
        lname_l = str(le.get("ledger_name") or "").strip().lower()
        amt_d = q2(abs(to_decimal(le.get("amount")) or Decimal("0.00")))
        if lname_l and amt_d > Decimal("0.00"):
            ledger_totals_by_low[lname_l] = q2(ledger_totals_by_low.get(lname_l, Decimal("0.00")) + amt_d)

    snap_items = {
        str(si.get("stock_item_name") or "").strip().lower(): str(si.get("stock_item_name") or "").strip()
        for si in ((snapshot or {}).get("stock_items") or [])
        if si.get("stock_item_name")
    }
    snap_units = {
        str(u.get("unit_name") or "").strip().lower(): str(u.get("unit_name") or "").strip()
        for u in ((snapshot or {}).get("units") or [])
        if u.get("unit_name")
    }

    allocated_by_ledger: dict[str, Decimal] = {}
    normalized_out: list[dict[str, Any]] = []
    for idx, ie in enumerate(clean_entries, start=1):
        raw_sname = str(ie.get("stock_item_name") or "").strip()
        if require_synced_masters and snapshot and snap_items:
            if raw_sname.lower() not in snap_items:
                raise ValueError(f"Inventory item #{idx} '{raw_sname}' does not exist in synced Tally Stock Items.")
            canon_sname = snap_items[raw_sname.lower()]
        elif require_synced_masters and snapshot and not snap_items:
            raise ValueError(f"Inventory item #{idx} '{raw_sname}' cannot be posted because the synced Tally company has 0 Stock Items.")
        else:
            canon_sname = snap_items.get(raw_sname.lower(), raw_sname)

        raw_unit = str(ie.get("unit") or "").strip()
        if require_synced_masters and raw_unit and snapshot and snap_units:
            if raw_unit.lower() not in snap_units:
                raise ValueError(f"Inventory item '{canon_sname}' references unit '{raw_unit}' not found in synced Tally Units.")
            canon_unit = snap_units[raw_unit.lower()]
        else:
            canon_unit = snap_units.get(raw_unit.lower(), raw_unit)

        qty_d = to_decimal(ie.get("quantity"))
        amt_d = to_decimal(ie.get("amount"))
        rate_d = to_decimal(ie.get("rate")) if ie.get("rate") is not None else None
        if qty_d is None or not qty_d.is_finite() or qty_d <= Decimal("0"):
            raise ValueError(f"Inventory item '{canon_sname}' must have a positive numeric quantity.")
        if amt_d is None or not amt_d.is_finite() or amt_d <= Decimal("0"):
            raise ValueError(f"Inventory item '{canon_sname}' must have a positive numeric amount.")
        if rate_d is not None and (not rate_d.is_finite() or rate_d < Decimal("0")):
            raise ValueError(f"Inventory item '{canon_sname}' has invalid rate '{ie.get('rate')}'.")

        alloc_ledger = str(ie.get("ledger_name") or "").strip()
        if alloc_ledger:
            if alloc_ledger.lower() not in ledger_totals_by_low:
                raise ValueError(
                    f"Inventory item '{canon_sname}' ledger '{alloc_ledger}' does not match any submitted {voucher_type} accounting entry."
                )
            allocated_by_ledger[alloc_ledger.lower()] = q2(
                allocated_by_ledger.get(alloc_ledger.lower(), Decimal("0.00")) + q2(amt_d)
            )

        item_out = dict(ie)
        item_out["stock_item_name"] = canon_sname
        item_out["unit"] = canon_unit
        item_out["quantity"] = float(qty_d)
        item_out["amount"] = float(q2(amt_d))
        if rate_d is not None:
            item_out["rate"] = float(q2(rate_d))
        normalized_out.append(item_out)

    for lkey, alloc_amt in allocated_by_ledger.items():
        ledg_amt = ledger_totals_by_low.get(lkey, Decimal("0.00"))
        if alloc_amt - ledg_amt > Decimal("0.01"):
            raise ValueError(
                f"Inventory allocation sum ({float(alloc_amt):.2f}) for ledger '{lkey}' exceeds submitted ledger amount ({float(ledg_amt):.2f})."
            )
    return normalized_out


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
    approved_stock_aliases: Optional[list[dict[str, Any]]] = None,
    inventory_entries: Optional[list[dict[str, Any]]] = None,
    actor: str = "reviewer",
    date_decision: Optional[dict[str, Any]] = None,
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

    snap_validation = validate_tally_snapshot(snapshot, tally_cfg)
    if not snap_validation["valid"]:
        raise ValueError(snap_validation["blocking_errors"][0])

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

    normalized_inv = validate_inventory_entries_submission(
        inventory_entries,
        snapshot=snapshot,
        voucher_type=v_canon,
        ledger_entries=ledger_entries,
    )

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

    snap_stock_by_low = {
        str(si.get("stock_item_name") or "").strip().lower(): str(si.get("stock_item_name") or "").strip()
        for si in ((snapshot or {}).get("stock_items") or [])
        if si.get("stock_item_name")
    }
    comp_name_s = str((snapshot or {}).get("company_name") or "").strip()
    for sal in (approved_stock_aliases or []):
        if not isinstance(sal, dict):
            continue
        ext_s = str(sal.get("extracted_name") or "").strip()
        tgt_s = str(sal.get("target_stock_item") or "").strip()
        if not ext_s or not tgt_s or not comp_name_s:
            continue
        canon_tgt = snap_stock_by_low.get(tgt_s.lower())
        if canon_tgt:
            save_approved_stock_item_mapping(
                company_name=comp_name_s,
                extracted_name=ext_s,
                target_stock_item=canon_tgt,
                approved_by=(actor or "reviewer").strip() or "reviewer",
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
        date_decision=date_decision,
    )

    if baseline.get("date_conflict_requires_decision"):
        d_ok, _, d_err = _validate_date_decision(
            True,
            baseline.get("date_decision"),
            submitted_date=clean_date,
        )
        if not d_ok and d_err:
            raise ValueError(d_err)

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
        if bp_status in ("FUZZY_REVIEW", "GSTIN_REVIEW", "AMBIGUOUS", "UNMATCHED", "INCOMPATIBLE_GROUP") and bp_map.get("extracted_name"):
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
            if bm_ext and bm_status in ("FUZZY_REVIEW", "GSTIN_REVIEW") and bm.get("matched_ledger") == lname:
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
        "inventory_entries": normalized_inv,
        "date_decision": baseline.get("date_decision"),
        "original_date_candidates": baseline.get("date_candidates") or [],
    }


def check_tally_date_compatibility(
    voucher_date: str,
    tally_cfg: Optional[dict[str, Any]],
    snapshot: Optional[dict[str, Any]],
) -> Optional[str]:
    """
    Generic pre-import check for Tally company period (starting_from/books_from)
    and Tally Educational Mode day-of-month restriction (1st, 2nd, 31st).
    """
    clean_date = str(voucher_date or "").strip().replace("-", "")
    if not _is_valid_yyyymmdd(clean_date):
        return f"Invalid or missing voucher_date '{voucher_date}' (YYYYMMDD required)."
    start_raw = str((snapshot or {}).get("books_from") or (snapshot or {}).get("starting_from") or "").strip().replace("-", "")
    if _is_valid_yyyymmdd(start_raw) and clean_date < start_raw:
        comp = (snapshot or {}).get("company_name") or (tally_cfg or {}).get("company_name") or "Tally company"
        return (
            f"Voucher date {clean_date} is earlier than '{comp}' books/starting date ({start_raw}). "
            "TallyPrime will reject out-of-period dates; update the Tally company period or use a company covering this date."
        )
    mode_l = str((tally_cfg or {}).get("mode") or "").lower()
    if "educational" in mode_l:
        day_num = int(clean_date[6:8])
        if day_num not in (1, 2, 31):
            return (
                f"Tally Educational Mode restricts voucher dates to 1st, 2nd, or 31st of the month "
                f"(voucher date: {clean_date}). TallyPrime Educational Mode rejects other days with 'Voucher date is missing'. "
                "Use a licensed TallyPrime instance to import this original invoice date."
            )
    return None


def enrich_ledger_entries_with_descriptions(
    ledger_entries: list[dict[str, Any]],
    proposal_ledger_rows: Optional[list[dict[str, Any]]],
    *,
    inventory_entries: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """
    Fill missing `descriptions` on non-party ledger entries from `proposal['ledger_rows']`
    so Accounting Invoice mode still carries product/service lines even if the client omitted them
    (e.g., cached browser JS). Never overwrites explicit non-empty descriptions.
    """
    if not ledger_entries or not proposal_ledger_rows:
        return ledger_entries
    if inventory_entries:
        # Stock-item vouchers render ALLINVENTORYENTRIES.LIST directly.
        return ledger_entries

    by_ledger: dict[str, list[str]] = {}
    counter_descs: list[str] = []
    for row in proposal_ledger_rows:
        if row.get("is_party_ledger"):
            continue
        raw_d = row.get("descriptions") or row.get("user_descriptions") or []
        clean_d = [str(d).strip() for d in raw_d if str(d or "").strip()]
        if not clean_d:
            continue
        lname = str(row.get("ledger_name") or "").strip().lower()
        if lname:
            by_ledger.setdefault(lname, []).extend(clean_d)
        r_role = str(row.get("role") or "").strip().lower()
        if r_role in ("expense_or_purchase", "income_or_sales"):
            counter_descs.extend(clean_d)

    if not by_ledger and not counter_descs:
        return ledger_entries

    enriched: list[dict[str, Any]] = []
    fallback_assigned = False
    for entry in ledger_entries:
        e_copy = dict(entry)
        existing = [
            str(d).strip()
            for d in (e_copy.get("descriptions") or e_copy.get("user_descriptions") or [])
            if str(d or "").strip()
        ]
        if not e_copy.get("is_party_ledger") and not existing:
            lname = str(e_copy.get("ledger_name") or "").strip().lower()
            matched = by_ledger.get(lname)
            if matched:
                e_copy["descriptions"] = list(matched)
                fallback_assigned = True
        enriched.append(e_copy)

    # If the user overrode the counter ledger name so exact match didn't hit, attach to the
    # single primary purchase/sales/expense non-tax ledger line.
    if not fallback_assigned and counter_descs:
        non_party_non_tax = [
            i
            for i, e in enumerate(enriched)
            if not e.get("is_party_ledger")
            and not [str(d).strip() for d in (e.get("descriptions") or e.get("user_descriptions") or []) if str(d or "").strip()]
            and str(e.get("role") or "").strip().lower() not in ("tax", "gst", "round_off")
            and not any(tok in str(e.get("ledger_name") or "").strip().lower() for tok in ("cgst", "sgst", "igst", "cess", "round off", "rounding"))
        ]
        if non_party_non_tax:
            enriched[non_party_non_tax[0]]["descriptions"] = list(counter_descs)

    return enriched


def generate_voucher_xml_preview(
    *,
    company_name: str,
    source_doc_id: str,
    voucher_type: str,
    voucher_date: str,
    party_ledger: str,
    ledger_entries: list[dict[str, Any]],
    reference: str = "",
    narration: str = "",
    snapshot: Optional[dict[str, Any]] = None,
    tally_cfg: Optional[dict[str, Any]] = None,
    date_conflict_requires_decision: bool = False,
    date_decision: Optional[dict[str, Any]] = None,
    inventory_entries: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Generate a validated TallyPrime Import XML preview using existing UID & XML builder without posting."""
    clean_vtype = _SUPPORTED_VTYPES_BY_LOW.get((voucher_type or "").strip().lower())
    if not clean_vtype:
        raise ValueError(f"Unsupported or Unknown voucher type '{voucher_type}'. Select a valid accounting voucher type.")
    clean_date = str(voucher_date or "").strip()
    if not _is_valid_yyyymmdd(clean_date):
        raise ValueError(f"Invalid or missing voucher_date '{voucher_date}' (YYYYMMDD required).")
    if date_conflict_requires_decision:
        d_ok, _, d_err = _validate_date_decision(True, date_decision, submitted_date=clean_date)
        if not d_ok and d_err:
            raise ValueError(d_err)
    if not ledger_entries or len(ledger_entries) < 2:
        raise ValueError("At least 2 balanced ledger entries are required to generate Tally XML.")

    snap_ledgers = {
        str(l.get("ledger_name") or "").strip(): l
        for l in ((snapshot or {}).get("ledgers") or [])
        if l.get("ledger_name")
    }
    ancestors = (snapshot or {}).get("group_ancestors") or {}

    for idx, e in enumerate(ledger_entries, start=1):
        lname = str(e.get("ledger_name") or "").strip()
        if not lname:
            raise ValueError(f"Ledger entry #{idx} has a blank ledger name; resolve all ledgers before XML preview.")
        amt = abs(q2(to_decimal(e.get("amount")) or Decimal("0.00")))
        if amt <= Decimal("0.00"):
            raise ValueError(f"Ledger entry '{lname}' must have a non-zero amount.")
        if snapshot and snap_ledgers:
            if lname not in snap_ledgers:
                raise ValueError(f"Ledger '{lname}' does not exist in synced Tally company '{(snapshot or {}).get('company_name') or company_name}'.")
            side = "debit" if str(e.get("is_deemed_positive")).lower() == "yes" else "credit"
            allowed_roles = _allowed_roles_for_confirm_entry(clean_vtype, bool(e.get("is_party_ledger")), side)
            pgroup = str(snap_ledgers[lname].get("parent_group") or "")
            if not any(is_group_compatible(pgroup, clean_vtype, r, ancestors) for r in allowed_roles):
                raise ValueError(
                    f"Ledger '{lname}' (group '{pgroup}') is incompatible with {clean_vtype} ({side})."
                )

    dr_total = q2(sum((abs(q2(to_decimal(e.get("amount")) or Decimal("0.00"))) for e in ledger_entries if str(e.get("is_deemed_positive")).lower() == "yes"), Decimal("0.00")))
    cr_total = q2(sum((abs(q2(to_decimal(e.get("amount")) or Decimal("0.00"))) for e in ledger_entries if str(e.get("is_deemed_positive")).lower() != "yes"), Decimal("0.00")))
    if dr_total <= Decimal("0.00") or abs(dr_total - cr_total) > Decimal("0.01"):
        raise ValueError(f"Debit ({float(dr_total):.2f}) and Credit ({float(cr_total):.2f}) must balance before XML preview.")

    validated_inv = validate_inventory_entries_submission(
        inventory_entries,
        snapshot=snapshot,
        voucher_type=clean_vtype,
        ledger_entries=ledger_entries,
        require_synced_masters=False,
    )

    warnings: list[str] = []
    if validated_inv and snapshot is not None:
        snap_stock_low = {str(si.get("stock_item_name") or "").strip().lower() for si in (snapshot.get("stock_items") or [])}
        for vi in validated_inv:
            if vi["stock_item_name"].lower() not in snap_stock_low:
                warnings.append(
                    f"Stock Item '{vi['stock_item_name']}' is not yet created in '{(snapshot or {}).get('company_name') or company_name}'; create it before confirming."
                )
    date_compat_warn = check_tally_date_compatibility(clean_date, tally_cfg, snapshot)
    if date_compat_warn:
        warnings.append(date_compat_warn)

    uid = compute_voucher_uid(
        company_name=company_name,
        source_doc_id=source_doc_id,
        date=clean_date,
        voucher_type=clean_vtype,
        ledger_entries=ledger_entries,
        reference=reference,
    )
    eff_party_ledger = next(
        (str(e.get("ledger_name") or "").strip() for e in ledger_entries if e.get("is_party_ledger") and str(e.get("ledger_name") or "").strip()),
        "",
    ) or party_ledger
    objview = "Accounting Voucher View" if clean_vtype in ("Purchase", "Sales", "Debit Note", "Credit Note") else ""
    xml_text = build_voucher_xml_with_marker(
        company_name=company_name,
        date=clean_date,
        voucher_type=clean_vtype,
        party_ledger=eff_party_ledger,
        narration=narration,
        ledger_entries=ledger_entries,
        voucher_uid=uid,
        reference=reference,
        objview=objview,
        inventory_entries=validated_inv or None,
    )
    return {
        "voucher_uid": uid,
        "company_name": company_name,
        "voucher_type": clean_vtype,
        "voucher_date": clean_date,
        "debit_total": float(dr_total),
        "credit_total": float(cr_total),
        "warnings": warnings,
        "xml": xml_text,
    }


def create_tally_stock_item(
    *,
    snapshot: Optional[dict[str, Any]],
    tally_cfg: dict[str, Any],
    stock_item_name: str,
    base_units: str = "NOS",
    parent_group: str = "Primary",
    approved_by_user: bool = False,
    actor: str = "reviewer",
    snapshot_path: Path = DEFAULT_SNAPSHOT_PATH,
    audit_path: Path = MASTER_AUDIT_FILE,
    post_fn: Optional[Callable[[str], dict[str, Any]]] = None,
    sync_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Create a Tally Stock Item (and its Unit if missing) after explicit user approval, then re-sync masters."""
    from xml.sax.saxutils import escape as _xml_escape
    from tally_client import post_tally_xml

    if not approved_by_user:
        raise ValueError("Explicit user approval is required before creating a Stock Item in Tally.")
    clean_name = re.sub(r"\s+", " ", (stock_item_name or "").strip())
    if not clean_name:
        raise ValueError("Stock item name cannot be empty.")
    clean_unit = (base_units or "NOS").strip() or "NOS"

    with _MASTER_CREATE_LOCK:
        if snapshot_path.exists():
            disk_snap = load_snapshot(snapshot_path)
            if disk_snap and disk_snap.get("company_name"):
                snapshot = disk_snap
        if not snapshot or not snapshot.get("company_name"):
            raise ValueError("No synced Tally master snapshot found. Sync Tally masters first.")
        comp_name = str(snapshot["company_name"]).strip()
        existing_items = {str(si.get("stock_item_name") or "").strip().lower() for si in (snapshot.get("stock_items") or [])}
        if clean_name.lower() in existing_items:
            raise ValueError(f"Duplicate stock item prevented: '{clean_name}' already exists in '{comp_name}'.")

        host = str(tally_cfg.get("host") or "localhost").strip()
        port = int(tally_cfg.get("port") or 9100)
        url = f"http://{host}:{port}"
        sender = post_fn or (lambda xml_p: post_tally_xml(xml_p, url=url))

        existing_units = {str(u.get("unit_name") or "").strip().lower() for u in (snapshot.get("units") or [])}
        if clean_unit.lower() not in existing_units:
            unit_xml = f"""<ENVELOPE>
  <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC><REPORTNAME>All Masters</REPORTNAME><STATICVARIABLES><SVCURRENTCOMPANY>{_xml_escape(comp_name)}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <UNIT NAME="{_xml_escape(clean_unit)}" ACTION="Create"><NAME>{_xml_escape(clean_unit)}</NAME><ISSIMPLEUNIT>Yes</ISSIMPLEUNIT></UNIT>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""
            sender(unit_xml)

        clean_pg = (parent_group or "").strip()
        pg_xml = _xml_escape(clean_pg) if (clean_pg and clean_pg.lower() != "primary") else "&#4; Primary"
        pg_line = f"\n            <PARENT>{pg_xml}</PARENT>"
        item_xml = f"""<ENVELOPE>
  <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC><REPORTNAME>All Masters</REPORTNAME><STATICVARIABLES><SVCURRENTCOMPANY>{_xml_escape(comp_name)}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <STOCKITEM NAME="{_xml_escape(clean_name)}" ACTION="Create">
            <NAME.LIST><NAME>{_xml_escape(clean_name)}</NAME></NAME.LIST>{pg_line}
            <BASEUNITS>{_xml_escape(clean_unit)}</BASEUNITS>
          </STOCKITEM>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""
        post_res = sender(item_xml)
        if not post_res.get("ok"):
            return {"ok": False, "created": False, "error": post_res.get("error") or "Tally stock item creation failed."}

        sync_runner = sync_fn or (lambda: sync_masters(company_name=comp_name, post_fn=sender, snapshot_path=snapshot_path))
        sync_res = sync_runner()
        refreshed = (sync_res or {}).get("snapshot") or load_snapshot(snapshot_path) or {}
        _append_master_audit(
            operation="stock_item_created",
            company_name=comp_name,
            actor=actor,
            details={"stock_item_name": clean_name, "base_units": clean_unit, "parent_group": clean_pg or "Primary"},
            audit_path=audit_path,
        )
        return {"ok": True, "created": True, "stock_item_name": clean_name, "base_units": clean_unit, "snapshot": refreshed}
