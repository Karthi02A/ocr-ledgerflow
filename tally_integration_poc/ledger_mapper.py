from __future__ import annotations

import difflib
import json
from pathlib import Path
import re
from typing import Any

DEFAULT_APPROVED_PATH = Path(__file__).resolve().parent / "output" / "approved_mappings.json"

# Compatible root/standard groups per (voucher_type_lower, role_lower)
GROUP_COMPATIBILITY: dict[tuple[str, str], set[str]] = {
    ("payment", "party"): {"Sundry Creditors", "Current Liabilities"},
    ("payment", "settlement"): {"Cash-in-Hand", "Bank Accounts", "Bank OD A/c"},
    ("payment", "expense_or_purchase"): {"Direct Expenses", "Indirect Expenses", "Fixed Assets", "Purchase Accounts"},
    ("payment", "tax"): {"Duties & Taxes"},
    ("receipt", "party"): {"Sundry Debtors", "Current Assets"},
    ("receipt", "settlement"): {"Cash-in-Hand", "Bank Accounts", "Bank OD A/c"},
    ("receipt", "income_or_sales"): {"Direct Incomes", "Indirect Incomes", "Sales Accounts"},
    ("receipt", "tax"): {"Duties & Taxes"},
    ("contra", "settlement"): {"Cash-in-Hand", "Bank Accounts", "Bank OD A/c"},
    ("contra", "party"): {"Cash-in-Hand", "Bank Accounts", "Bank OD A/c"},
    ("purchase", "party"): {"Sundry Creditors"},
    ("purchase", "expense_or_purchase"): {"Purchase Accounts", "Direct Expenses", "Indirect Expenses", "Fixed Assets"},
    ("purchase", "tax"): {"Duties & Taxes"},
    ("debit note", "party"): {"Sundry Creditors"},
    ("debit note", "expense_or_purchase"): {"Purchase Accounts", "Direct Expenses", "Indirect Expenses"},
    ("debit note", "tax"): {"Duties & Taxes"},
    ("sales", "party"): {"Sundry Debtors"},
    ("sales", "income_or_sales"): {"Sales Accounts", "Direct Incomes", "Indirect Incomes"},
    ("sales", "tax"): {"Duties & Taxes"},
    ("credit note", "party"): {"Sundry Debtors"},
    ("credit note", "income_or_sales"): {"Sales Accounts", "Direct Incomes", "Indirect Incomes"},
    ("credit note", "tax"): {"Duties & Taxes"},
    ("journal", "party"): {"Sundry Creditors", "Sundry Debtors", "Current Liabilities", "Current Assets"},
    ("journal", "expense_or_purchase"): {"Direct Expenses", "Indirect Expenses", "Purchase Accounts", "Fixed Assets"},
    ("journal", "income_or_sales"): {"Direct Incomes", "Indirect Incomes", "Sales Accounts"},
    ("journal", "tax"): {"Duties & Taxes"},
}


_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def normalize_gstin(gstin: str) -> str:
    """Normalize a GSTIN string by stripping whitespace and uppercasing."""
    return re.sub(r"\s+", "", (gstin or "").strip().upper())


def is_valid_gstin_format(gstin: str) -> bool:
    """Return True if gstin matches the 15-character Indian GSTIN structure."""
    return bool(_GSTIN_RE.match(normalize_gstin(gstin)))


def normalize_ledger_name(name: str) -> str:
    """Normalize case, whitespace, punctuation, '&' -> 'and', and leading 'M/s' / 'Messrs'."""
    s = (name or "").strip().lower()
    s = re.sub(r"^(?:m\s*/\s*s\.?|messrs\.?)\s+", "", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def is_group_compatible(
    parent_group: str,
    voucher_type: str,
    role: str,
    group_ancestors: dict[str, list[str]],
) -> bool:
    """Check if parent_group (or any of its ancestors) is compatible with (voucher_type, role)."""
    r_key = (role or "any").strip().lower()
    v_key = (voucher_type or "").strip().lower()
    if r_key == "any":
        return True
    allowed = GROUP_COMPATIBILITY.get((v_key, r_key))
    if not allowed:
        return True
    chain = group_ancestors.get(parent_group) or [parent_group]
    return any(anc in allowed for anc in chain)


def load_approved_mappings(approved_path: Path = DEFAULT_APPROVED_PATH) -> dict[str, Any]:
    if not approved_path.exists():
        return {"mappings": {}}
    text = approved_path.read_text(encoding="utf-8").strip()
    return json.loads(text) if text else {"mappings": {}}


def save_approved_mapping(
    *,
    company_name: str,
    extracted_name: str,
    target_ledger: str,
    role: str = "any",
    approved_by: str = "human_reviewer",
    approved_path: Path = DEFAULT_APPROVED_PATH,
    allow_overwrite: bool = True,
) -> dict[str, Any]:
    """Explicitly record a human-approved alias mapping without silently replacing existing mappings."""
    data = load_approved_mappings(approved_path)
    key = f"{company_name.strip().lower()}||{role.strip().lower()}||{normalize_ledger_name(extracted_name)}"
    existing = data["mappings"].get(key)
    clean_target = target_ledger.strip()
    if existing and existing.get("target_ledger") and existing["target_ledger"] != clean_target and not allow_overwrite:
        raise ValueError(
            f"Approved mapping already exists for '{extracted_name}' -> '{existing['target_ledger']}'. "
            "Explicit overwrite approval is required to replace it."
        )
    entry = {
        "company_name": company_name.strip(),
        "role": role.strip().lower(),
        "extracted_name": extracted_name.strip(),
        "normalized_extracted_name": normalize_ledger_name(extracted_name),
        "target_ledger": clean_target,
        "approved_by": approved_by,
    }
    if existing and existing.get("target_ledger") and existing["target_ledger"] != clean_target:
        entry["previous_target_ledger"] = existing["target_ledger"]
    data["mappings"][key] = entry
    approved_path.parent.mkdir(parents=True, exist_ok=True)
    approved_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return entry


def save_approved_stock_item_mapping(
    *,
    company_name: str,
    extracted_name: str,
    target_stock_item: str,
    approved_by: str = "human_reviewer",
    approved_path: Path = DEFAULT_APPROVED_PATH,
) -> dict[str, Any]:
    """Persist a human-approved OCR product description -> Tally Stock Item alias mapping."""
    data = load_approved_mappings(approved_path)
    stock_maps = data.setdefault("stock_item_mappings", {})
    key = f"{company_name.strip().lower()}||{normalize_ledger_name(extracted_name)}"
    clean_target = target_stock_item.strip()
    existing = stock_maps.get(key)
    entry = {
        "company_name": company_name.strip(),
        "extracted_name": extracted_name.strip(),
        "normalized_extracted_name": normalize_ledger_name(extracted_name),
        "target_stock_item": clean_target,
        "approved_by": approved_by,
    }
    if existing and existing.get("target_stock_item") and existing["target_stock_item"] != clean_target:
        entry["previous_target_stock_item"] = existing["target_stock_item"]
    stock_maps[key] = entry
    approved_path.parent.mkdir(parents=True, exist_ok=True)
    approved_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return entry


def _similarity_score(a: str, b: str) -> float:
    na, nb = normalize_ledger_name(a), normalize_ledger_name(b)
    if not na or not nb:
        return 0.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    tok_a = " ".join(sorted(na.split()))
    tok_b = " ".join(sorted(nb.split()))
    tok_seq = difflib.SequenceMatcher(None, tok_a, tok_b).ratio()
    return round(max(seq, tok_seq), 4)


def map_ledger_name(
    *,
    extracted_name: str,
    snapshot: dict[str, Any],
    voucher_type: str = "",
    role: str = "any",
    approved_mappings: dict[str, Any] | None = None,
    fuzzy_threshold: float = 0.78,
    ambiguity_margin: float = 0.08,
    extracted_gstin: str = "",
) -> dict[str, Any]:
    """
    Dynamic ledger mapping against a MasterSnapshot:
      - Approved historical mapping (always revalidated against current compatible masters)
      - GSTIN-assisted party matching (when role='party' and extracted_gstin is valid)
      - 5-tier name matching:
        1. Exact name match
        2. Normalized name match
        3. Approved historical mapping
        4. Controlled fuzzy matching (always requires human approval)
        5. Unmatched / Ambiguous / Incompatible Group (requires human approval)
    """
    raw = (extracted_name or "").strip()
    norm_gstin = normalize_gstin(extracted_gstin)
    valid_gstin = norm_gstin if is_valid_gstin_format(norm_gstin) else ""

    if not raw and not valid_gstin:
        return {
            "extracted_name": extracted_name,
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "none",
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": "Extracted ledger name is blank.",
            "alternative_candidates": [],
            "requires_human_approval": True,
        }

    ledgers = snapshot.get("ledgers") or []
    ancestors = snapshot.get("group_ancestors") or {}
    company_name = snapshot.get("company_name") or ""

    compatible = [l for l in ledgers if is_group_compatible(l.get("parent_group", ""), voucher_type, role, ancestors)]
    incompatible = [l for l in ledgers if l not in compatible]
    norm_raw = normalize_ledger_name(raw)

    # Check explicit approved historical mapping first when valid name is present (revalidated against compatible masters)
    if norm_raw and approved_mappings and approved_mappings.get("mappings"):
        maps = approved_mappings["mappings"]
        lookup_keys = [
            f"{company_name.strip().lower()}||{role.strip().lower()}||{norm_raw}",
            f"{company_name.strip().lower()}||any||{norm_raw}",
        ]
        for lk in lookup_keys:
            if lk in maps:
                target_name = maps[lk]["target_ledger"]
                found = [l for l in compatible if l["ledger_name"] == target_name]
                if found:
                    m = found[0]
                    return {
                        "extracted_name": raw,
                        "matched_ledger": m["ledger_name"],
                        "matched_parent_group": m["parent_group"],
                        "match_method": "approved_mapping",
                        "match_status": "MATCHED",
                        "confidence_score": 0.98,
                        "reason": f"Matched via human-approved historical mapping ({maps[lk].get('approved_by', 'reviewer')}).",
                        "alternative_candidates": [],
                        "requires_human_approval": False,
                    }

    # GSTIN-assisted party matching (only for party role, compatible groups, and structurally valid GSTIN)
    gstin_incomp: list[dict[str, Any]] = []
    if (role or "").strip().lower() == "party" and valid_gstin:
        gstin_comp = [l for l in compatible if normalize_gstin(str(l.get("gstin") or "")) == valid_gstin]
        gstin_incomp = [l for l in incompatible if normalize_gstin(str(l.get("gstin") or "")) == valid_gstin]
        if len(gstin_comp) > 1:
            return {
                "extracted_name": raw or valid_gstin,
                "matched_ledger": None,
                "matched_parent_group": None,
                "match_method": "gstin_match",
                "match_status": "AMBIGUOUS",
                "confidence_score": 0.95,
                "reason": f"Multiple compatible ledgers share GSTIN '{valid_gstin}'.",
                "alternative_candidates": [
                    {"ledger_name": x["ledger_name"], "parent_group": x["parent_group"], "score": 0.95}
                    for x in gstin_comp
                ],
                "requires_human_approval": True,
            }
        if len(gstin_comp) == 1:
            m = gstin_comp[0]
            if norm_raw and normalize_ledger_name(m["ledger_name"]) == norm_raw:
                return {
                    "extracted_name": raw,
                    "matched_ledger": m["ledger_name"],
                    "matched_parent_group": m["parent_group"],
                    "match_method": "gstin_exact",
                    "match_status": "MATCHED",
                    "confidence_score": 1.0,
                    "reason": f"Exact GSTIN '{valid_gstin}' and ledger name match under '{m['parent_group']}'.",
                    "alternative_candidates": [],
                    "requires_human_approval": False,
                }
            return {
                "extracted_name": raw or valid_gstin,
                "matched_ledger": m["ledger_name"],
                "matched_parent_group": m["parent_group"],
                "match_method": "gstin_name_differs",
                "match_status": "GSTIN_REVIEW",
                "confidence_score": 0.95,
                "reason": (
                    f"Exact GSTIN '{valid_gstin}' matched compatible ledger '{m['ledger_name']}', "
                    f"but name differs from '{raw or valid_gstin}'; human approval required."
                ),
                "alternative_candidates": [
                    {"ledger_name": m["ledger_name"], "parent_group": m["parent_group"], "score": 0.95}
                ],
                "requires_human_approval": True,
            }

    if not raw:
        if gstin_incomp:
            m = gstin_incomp[0]
            return {
                "extracted_name": valid_gstin,
                "matched_ledger": None,
                "matched_parent_group": m["parent_group"],
                "match_method": "gstin_incompatible",
                "match_status": "INCOMPATIBLE_GROUP",
                "confidence_score": 0.95,
                "reason": f"Ledger '{m['ledger_name']}' matched GSTIN '{valid_gstin}' under incompatible group '{m['parent_group']}' for {voucher_type} ({role}).",
                "alternative_candidates": [{"ledger_name": m["ledger_name"], "parent_group": m["parent_group"], "score": 0.95}],
                "requires_human_approval": True,
            }
        return {
            "extracted_name": extracted_name,
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "none",
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": "Extracted ledger name is blank.",
            "alternative_candidates": [],
            "requires_human_approval": True,
        }

    # Tier 1: Exact name match
    exact_comp = [l for l in compatible if l["ledger_name"] == raw]
    if len(exact_comp) == 1:
        m = exact_comp[0]
        return {
            "extracted_name": raw,
            "matched_ledger": m["ledger_name"],
            "matched_parent_group": m["parent_group"],
            "match_method": "exact_name",
            "match_status": "MATCHED",
            "confidence_score": 1.0,
            "reason": f"Exact ledger name match under compatible group '{m['parent_group']}'.",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }

    exact_incomp = [l for l in incompatible if l["ledger_name"] == raw]
    if exact_incomp:
        m = exact_incomp[0]
        return {
            "extracted_name": raw,
            "matched_ledger": None,
            "matched_parent_group": m["parent_group"],
            "match_method": "exact_name_incompatible",
            "match_status": "INCOMPATIBLE_GROUP",
            "confidence_score": 1.0,
            "reason": f"Ledger '{m['ledger_name']}' exists under '{m['parent_group']}', which is incompatible with {voucher_type} ({role}).",
            "alternative_candidates": [{"ledger_name": m["ledger_name"], "parent_group": m["parent_group"], "score": 1.0}],
            "requires_human_approval": True,
        }

    # Tier 2: Normalized name match
    norm_raw = normalize_ledger_name(raw)
    norm_comp = [l for l in compatible if normalize_ledger_name(l["ledger_name"]) == norm_raw]
    if len(norm_comp) == 1:
        m = norm_comp[0]
        return {
            "extracted_name": raw,
            "matched_ledger": m["ledger_name"],
            "matched_parent_group": m["parent_group"],
            "match_method": "normalized_name",
            "match_status": "MATCHED",
            "confidence_score": 0.99,
            "reason": f"Normalized name match to '{m['ledger_name']}' under '{m['parent_group']}'.",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }
    if len(norm_comp) > 1:
        return {
            "extracted_name": raw,
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "normalized_name",
            "match_status": "AMBIGUOUS",
            "confidence_score": 0.99,
            "reason": "Multiple compatible ledgers share the same normalized name.",
            "alternative_candidates": [{"ledger_name": x["ledger_name"], "parent_group": x["parent_group"], "score": 0.99} for x in norm_comp],
            "requires_human_approval": True,
        }

    norm_incomp = [l for l in incompatible if normalize_ledger_name(l["ledger_name"]) == norm_raw]
    if norm_incomp:
        m = norm_incomp[0]
        return {
            "extracted_name": raw,
            "matched_ledger": None,
            "matched_parent_group": m["parent_group"],
            "match_method": "normalized_name_incompatible",
            "match_status": "INCOMPATIBLE_GROUP",
            "confidence_score": 0.99,
            "reason": f"Normalized match '{m['ledger_name']}' belongs to incompatible group '{m['parent_group']}' for {voucher_type} ({role}).",
            "alternative_candidates": [{"ledger_name": m["ledger_name"], "parent_group": m["parent_group"], "score": 0.99}],
            "requires_human_approval": True,
        }

    # Tier 3: Approved historical mapping
    if approved_mappings and approved_mappings.get("mappings"):
        maps = approved_mappings["mappings"]
        lookup_keys = [
            f"{company_name.strip().lower()}||{role.strip().lower()}||{norm_raw}",
            f"{company_name.strip().lower()}||any||{norm_raw}",
        ]
        for lk in lookup_keys:
            if lk in maps:
                target_name = maps[lk]["target_ledger"]
                found = [l for l in compatible if l["ledger_name"] == target_name]
                if found:
                    m = found[0]
                    return {
                        "extracted_name": raw,
                        "matched_ledger": m["ledger_name"],
                        "matched_parent_group": m["parent_group"],
                        "match_method": "approved_mapping",
                        "match_status": "MATCHED",
                        "confidence_score": 0.98,
                        "reason": f"Matched via human-approved historical mapping ({maps[lk].get('approved_by', 'reviewer')}).",
                        "alternative_candidates": [],
                        "requires_human_approval": False,
                    }

    # Tier 4: Controlled fuzzy matching over compatible ledgers
    scored = []
    for l in compatible:
        sc = _similarity_score(raw, l["ledger_name"])
        scored.append({"ledger_name": l["ledger_name"], "parent_group": l["parent_group"], "score": sc})
    scored.sort(key=lambda x: -x["score"])

    above = [c for c in scored if c["score"] >= fuzzy_threshold]
    if len(above) == 1 or (len(above) > 1 and (above[0]["score"] - above[1]["score"]) >= ambiguity_margin):
        top = above[0]
        return {
            "extracted_name": raw,
            "matched_ledger": top["ledger_name"],
            "matched_parent_group": top["parent_group"],
            "match_method": "fuzzy_match",
            "match_status": "FUZZY_REVIEW",
            "confidence_score": top["score"],
            "reason": f"Controlled fuzzy match (score={top['score']}); human approval required before posting.",
            "alternative_candidates": above[1:4],
            "requires_human_approval": True,
        }

    if len(above) > 1:
        return {
            "extracted_name": raw,
            "matched_ledger": None,
            "matched_parent_group": None,
            "match_method": "fuzzy_match",
            "match_status": "AMBIGUOUS",
            "confidence_score": above[0]["score"],
            "reason": f"Multiple similar compatible ledgers within ambiguity margin ({ambiguity_margin}).",
            "alternative_candidates": above[:5],
            "requires_human_approval": True,
        }

    # Tier 5: Unmatched (or incompatible GSTIN-only match)
    if gstin_incomp:
        m = gstin_incomp[0]
        return {
            "extracted_name": raw,
            "matched_ledger": None,
            "matched_parent_group": m["parent_group"],
            "match_method": "gstin_incompatible",
            "match_status": "INCOMPATIBLE_GROUP",
            "confidence_score": 0.95,
            "reason": f"Ledger '{m['ledger_name']}' matched GSTIN '{valid_gstin}' under incompatible group '{m['parent_group']}' for {voucher_type} ({role}).",
            "alternative_candidates": [{"ledger_name": m["ledger_name"], "parent_group": m["parent_group"], "score": 0.95}],
            "requires_human_approval": True,
        }

    return {
        "extracted_name": raw,
        "matched_ledger": None,
        "matched_parent_group": None,
        "match_method": "none",
        "match_status": "UNMATCHED",
        "confidence_score": scored[0]["score"] if scored else 0.0,
        "reason": f"No compatible ledger met fuzzy threshold ({fuzzy_threshold}).",
        "alternative_candidates": scored[:3],
        "requires_human_approval": True,
    }


def map_unit_name(
    extracted_unit: str,
    snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """Match an extracted UOM/unit string against synced Tally units without inventing missing units."""
    raw = (extracted_unit or "").strip()
    units = list((snapshot or {}).get("units") or [])
    if not raw or not units:
        return {
            "extracted_unit": raw,
            "matched_unit": None,
            "match_status": "UNMATCHED" if raw else "NONE",
            "confidence_score": 0.0,
            "reason": "No synced Tally units available." if not units else "Extracted unit is blank.",
        }

    exact = [u for u in units if (u.get("unit_name") or "").strip() == raw]
    if len(exact) == 1:
        return {"extracted_unit": raw, "matched_unit": exact[0]["unit_name"], "match_status": "MATCHED", "confidence_score": 1.0, "reason": "Exact Tally unit match."}

    norm_raw = normalize_ledger_name(raw)
    norm_matches = [
        u for u in units
        if normalize_ledger_name(u.get("unit_name") or "") == norm_raw
        or normalize_ledger_name(u.get("formal_name") or "") == norm_raw
    ]
    if len(norm_matches) == 1:
        return {"extracted_unit": raw, "matched_unit": norm_matches[0]["unit_name"], "match_status": "MATCHED", "confidence_score": 0.99, "reason": "Normalized Tally unit/formal name match."}

    return {"extracted_unit": raw, "matched_unit": None, "match_status": "UNMATCHED", "confidence_score": 0.0, "reason": f"Unit '{raw}' not found in synced Tally units."}


_STOCK_METADATA_LINE_RE = re.compile(
    r"^(?:batch(?:\s*no)?|lot(?:\s*no)?|hsn(?:\s*/\s*sac)?|sac|serial(?:\s*no)?|sl\.?\s*no|s/n|part\s*no|mfg(?:\s*date)?|exp(?:\s*date)?|make|model|mrp|rate|qty)\b\s*[:\-]",
    re.IGNORECASE,
)


def _stock_item_candidate_names(raw: str) -> list[str]:
    """Build ordered fallback item-name candidates without secondary OCR metadata lines."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if len(lines) <= 1:
        return []
    candidates: list[str] = []
    non_meta = [ln for ln in lines if not _STOCK_METADATA_LINE_RE.match(ln)]
    if non_meta and len(non_meta) < len(lines):
        joined = " ".join(non_meta).strip()
        if joined and joined != raw:
            candidates.append(joined)
    first_line = lines[0].strip()
    if first_line and first_line != raw and first_line not in candidates:
        candidates.append(first_line)
    return candidates


def map_stock_item_name(
    extracted_name: str,
    snapshot: dict[str, Any] | None,
    *,
    approved_mappings: dict[str, Any] | None = None,
    fuzzy_threshold: float = 0.84,
    ambiguity_margin: float = 0.05,
) -> dict[str, Any]:
    """
    Confidence-based matching of an OCR product/line-item description against synced Tally stock items.
    Checks exact match, approved historical Stock Item aliases, normalized match, and primary-line fallback
    (stripping secondary OCR lines like `Batch : ...`). Never invents missing stock items.
    """
    raw = (extracted_name or "").strip()
    items = list((snapshot or {}).get("stock_items") or [])
    company_name = str((snapshot or {}).get("company_name") or "").strip().lower()
    if not items:
        return {
            "extracted_name": raw,
            "matched_stock_item": None,
            "matched_parent_group": None,
            "base_units": "",
            "match_method": "no_inventory_masters",
            "match_status": "NO_STOCK_MASTERS",
            "confidence_score": 0.0,
            "reason": "Connected Tally company has 0 synced stock items (accounting-only mode).",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }
    if not raw:
        return {
            "extracted_name": raw,
            "matched_stock_item": None,
            "matched_parent_group": None,
            "base_units": "",
            "match_method": "none",
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": "Extracted item description is blank.",
            "alternative_candidates": [],
            "requires_human_approval": True,
        }

    exact = [si for si in items if (si.get("stock_item_name") or "").strip() == raw]
    if len(exact) == 1:
        m = exact[0]
        return {
            "extracted_name": raw,
            "matched_stock_item": m["stock_item_name"],
            "matched_parent_group": m.get("parent_group") or "",
            "base_units": m.get("base_units") or "",
            "match_method": "exact_name",
            "match_status": "MATCHED",
            "confidence_score": 1.0,
            "reason": "Exact Tally stock item match.",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }

    norm_raw = normalize_ledger_name(raw)
    norm_matches = [si for si in items if normalize_ledger_name(si.get("stock_item_name") or "") == norm_raw]
    if len(norm_matches) == 1:
        m = norm_matches[0]
        return {
            "extracted_name": raw,
            "matched_stock_item": m["stock_item_name"],
            "matched_parent_group": m.get("parent_group") or "",
            "base_units": m.get("base_units") or "",
            "match_method": "normalized_name",
            "match_status": "MATCHED",
            "confidence_score": 0.99,
            "reason": f"Normalized stock item match to '{m['stock_item_name']}'.",
            "alternative_candidates": [],
            "requires_human_approval": False,
        }

    line_candidates = _stock_item_candidate_names(raw)
    stock_alias_map = (approved_mappings or {}).get("stock_item_mappings") or {}
    if stock_alias_map and company_name:
        for cand in [raw, *line_candidates]:
            nc = normalize_ledger_name(cand)
            if not nc:
                continue
            hit = stock_alias_map.get(f"{company_name}||{nc}")
            if hit and hit.get("target_stock_item"):
                found_si = [si for si in items if (si.get("stock_item_name") or "").strip() == hit["target_stock_item"]]
                if len(found_si) == 1:
                    m = found_si[0]
                    return {
                        "extracted_name": raw,
                        "matched_stock_item": m["stock_item_name"],
                        "matched_parent_group": m.get("parent_group") or "",
                        "base_units": m.get("base_units") or "",
                        "match_method": "approved_stock_mapping",
                        "match_status": "MATCHED",
                        "confidence_score": 0.98,
                        "reason": f"Matched via approved Stock Item alias to '{m['stock_item_name']}'.",
                        "alternative_candidates": [],
                        "requires_human_approval": False,
                    }

    for cand in line_candidates:
        c_exact = [si for si in items if (si.get("stock_item_name") or "").strip() == cand]
        if len(c_exact) == 1:
            m = c_exact[0]
            return {
                "extracted_name": raw,
                "matched_stock_item": m["stock_item_name"],
                "matched_parent_group": m.get("parent_group") or "",
                "base_units": m.get("base_units") or "",
                "match_method": "primary_line_exact",
                "match_status": "MATCHED",
                "confidence_score": 0.98,
                "reason": f"Matched primary item line '{cand}' to Tally stock item '{m['stock_item_name']}'.",
                "alternative_candidates": [],
                "requires_human_approval": False,
            }
        norm_cand = normalize_ledger_name(cand)
        if norm_cand:
            c_norm = [si for si in items if normalize_ledger_name(si.get("stock_item_name") or "") == norm_cand]
            if len(c_norm) == 1:
                m = c_norm[0]
                return {
                    "extracted_name": raw,
                    "matched_stock_item": m["stock_item_name"],
                    "matched_parent_group": m.get("parent_group") or "",
                    "base_units": m.get("base_units") or "",
                    "match_method": "primary_line_normalized",
                    "match_status": "MATCHED",
                    "confidence_score": 0.97,
                    "reason": f"Normalized primary item line '{cand}' to Tally stock item '{m['stock_item_name']}'.",
                    "alternative_candidates": [],
                    "requires_human_approval": False,
                }

    score_target = line_candidates[0] if line_candidates else raw
    scored = []
    for si in items:
        sc = _similarity_score(score_target, si.get("stock_item_name") or "")
        scored.append({
            "stock_item_name": si["stock_item_name"],
            "parent_group": si.get("parent_group") or "",
            "base_units": si.get("base_units") or "",
            "score": sc,
        })
    scored.sort(key=lambda x: -x["score"])
    above = [c for c in scored if c["score"] >= fuzzy_threshold]
    if len(above) == 1 or (len(above) > 1 and (above[0]["score"] - above[1]["score"]) >= ambiguity_margin):
        top = above[0]
        return {
            "extracted_name": raw,
            "matched_stock_item": top["stock_item_name"],
            "matched_parent_group": top["parent_group"],
            "base_units": top["base_units"],
            "match_method": "fuzzy_match",
            "match_status": "FUZZY_REVIEW",
            "confidence_score": top["score"],
            "reason": f"Fuzzy stock item match (score={top['score']}); human approval required.",
            "alternative_candidates": above[1:4],
            "requires_human_approval": True,
        }
    if len(above) > 1:
        return {
            "extracted_name": raw,
            "matched_stock_item": None,
            "matched_parent_group": None,
            "base_units": "",
            "match_method": "fuzzy_match",
            "match_status": "AMBIGUOUS",
            "confidence_score": above[0]["score"],
            "reason": "Multiple similar Tally stock items found; human selection required.",
            "alternative_candidates": above[:4],
            "requires_human_approval": True,
        }

    return {
        "extracted_name": raw,
        "matched_stock_item": None,
        "matched_parent_group": None,
        "base_units": "",
        "match_method": "none",
        "match_status": "UNMATCHED",
        "confidence_score": scored[0]["score"] if scored else 0.0,
        "reason": f"No Tally stock item met fuzzy threshold ({fuzzy_threshold}).",
        "alternative_candidates": scored[:3],
        "requires_human_approval": True,
    }
