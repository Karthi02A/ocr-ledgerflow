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
) -> dict[str, Any]:
    """Explicitly record a human-approved alias mapping."""
    data = load_approved_mappings(approved_path)
    key = f"{company_name.strip().lower()}||{role.strip().lower()}||{normalize_ledger_name(extracted_name)}"
    entry = {
        "company_name": company_name.strip(),
        "role": role.strip().lower(),
        "extracted_name": extracted_name.strip(),
        "normalized_extracted_name": normalize_ledger_name(extracted_name),
        "target_ledger": target_ledger.strip(),
        "approved_by": approved_by,
    }
    data["mappings"][key] = entry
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
) -> dict[str, Any]:
    """
    5-tier dynamic ledger mapping against a MasterSnapshot:
      1. Exact name match
      2. Normalized name match
      3. Approved historical mapping
      4. Controlled fuzzy matching (always requires human approval)
      5. Unmatched / Ambiguous / Incompatible Group (requires human approval)
    """
    raw = (extracted_name or "").strip()
    if not raw:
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

    # Tier 5: Unmatched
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
