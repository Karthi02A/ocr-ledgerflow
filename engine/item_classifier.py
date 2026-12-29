"""
Zero-cost, generic per-line-item CapEx vs. OpEx and Tally ledger classifier.

Uses:
1. Accountant-approved historical item/HSN mappings (highest priority, deterministic).
2. Indian GST HSN/SAC chapter semantics + generic CapEx/OpEx accounting rules.
3. Dynamic token-similarity scoring against the synced Tally Chart of Accounts
   (`Fixed Assets`, `Purchase Accounts`, `Direct Expenses`, `Indirect Expenses`, `Sales Accounts`, etc.).

Never hardcodes sample invoices or vendor names.
"""

from __future__ import annotations

import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from tally_integration_poc.ledger_mapper import (
    is_group_compatible,
    map_ledger_name,
    normalize_ledger_name,
)

# Generic OpEx / consumable / service indicators (never classified as CapEx Fixed Assets)
_OPEX_CONSUMABLE_TERMS = {
    "ink", "toner", "refill", "refilling", "cartridge", "ribbon", "paper", "stationery",
    "wire", "cable", "hose", "pipe", "cylinder", "gas", "argon", "oxygen", "nitrogen",
    "co2", "lpg", "resin", "adhesive", "glue", "araldite", "aradur", "chemical", "solvent",
    "oil", "lubricant", "grease", "shirting", "fabric", "cloth", "cotton", "thread",
    "washer", "nut", "bolt", "screw", "fastener", "gasket", "seal", "tape", "packing",
    "filter", "element", "valve", "bearing", "piston", "switch", "kit", "indicator", "beading", "spare", "part",
    "service", "amc", "maintenance", "repair", "charges", "charge", "fee", "fees",
    "subscription", "renewal", "rental", "rent", "bandwidth", "leasedline", "leased",
    "internet", "broadband", "courier", "freight", "transport", "labour", "jobwork",
    "cutting", "laser", "printing", "photocopy", "consumable", "consumables", "spares",
}

# Generic CapEx / durable fixed-asset indicators (Balance Sheet `Fixed Assets`)
_CAPEX_ASSET_TERMS = {
    "laptop", "computer", "desktop", "workstation", "server", "monitor", "printer",
    "scanner", "projector", "camera", "cctv", "dvr", "nvr", "ups", "inverter", "battery",
    "furniture", "chair", "table", "desk", "almirah", "cabinet", "cupboard", "rack",
    "shelf", "sofa", "machinery", "machine", "lathe", "compressor", "generator", "motor",
    "pump", "welding", "oscilloscope", "multimeter", "weighing", "scale", "hvac", "airconditioner",
    "conditioner", "refrigerator", "fridge", "vehicle", "car", "bike", "scooter", "truck",
    "equipment", "apparatus", "instrument", "tool", "toolkit", "pen", "stylus", "tablet",
}

# Generic category-to-ledger-token hints matched dynamically against Tally ledger names
_CATEGORY_LEDGER_HINTS: list[tuple[set[str], tuple[str, ...]]] = [
    ({"internet", "broadband", "bandwidth", "leasedline", "leased", "telecom", "fiber", "wifi"}, ("internet", "bandwidth", "telecom", "communication")),
    ({"amc", "maintenance", "repair", "repairs", "servicing", "service", "labour", "labor", "installation", "calibration", "overhaul", "checkup", "inspection"}, ("repairs", "maintenance", "amc")),
    ({"freight", "courier", "packing", "forwarding", "transport", "shipping", "cartage", "loading", "unloading"}, ("freight", "packing", "forwarding", "courier", "transport", "indirect expenses")),
    ({"audit", "legal", "consultancy", "consulting", "advisory", "professional", "software", "saas", "subscription", "cloud", "hosting"}, ("professional", "consultancy", "audit", "legal", "software", "indirect expenses")),
    ({"ink", "toner", "refill", "refilling", "cartridge", "paper", "stationery", "printing", "register", "notebook", "folder", "file", "ribbon"}, ("printing", "stationery")),
    ({"laptop", "computer", "desktop", "server", "monitor", "printer", "scanner", "ups", "keyboard", "mouse", "tablet"}, ("computers", "computer", "peripherals", "it")),
    ({"machinery", "machine", "lathe", "compressor", "generator", "motor", "pump", "drill", "welding", "tool", "toolkit"}, ("machinery", "tools", "plant")),
    ({"furniture", "chair", "table", "desk", "almirah", "cabinet", "cupboard", "rack", "equipment", "projector", "camera", "pen", "instrument"}, ("office equipment", "equipment", "furniture", "fixed assets")),
    ({"consumable", "consumables", "gas", "argon", "oxygen", "chemical", "adhesive", "resin", "oil", "grease", "tape", "washer", "wire", "cable", "pipe", "hose", "cylinder", "fabric", "shirting", "cloth", "nut", "bolt", "screw", "spares", "hardware"}, ("purchases", "purchase", "consumables")),
]

# Standard Indian GST HSN / SAC chapter prefixes -> generic Tally ledger keyword hints
_HSN_SAC_LEDGER_HINTS: dict[str, tuple[str, ...]] = {
    "9987": ("repairs", "maintenance", "amc", "repair"),
    "9984": ("internet", "bandwidth", "telecom", "communication"),
    "9965": ("freight", "packing", "forwarding", "courier", "transport", "indirect expenses"),
    "9967": ("freight", "packing", "forwarding", "courier", "transport", "indirect expenses"),
    "9968": ("courier", "freight", "postal", "indirect expenses"),
    "9981": ("professional", "consultancy", "research", "indirect expenses"),
    "9982": ("professional", "consultancy", "audit", "legal", "indirect expenses"),
    "9983": ("professional", "consultancy", "software", "it", "indirect expenses"),
    "9972": ("rent", "rental", "lease", "indirect expenses"),
    "9973": ("rent", "rental", "lease", "indirect expenses"),
    "9988": ("jobwork", "labour", "indirect expenses"),
    "9989": ("printing", "jobwork", "indirect expenses"),
    "9612": ("printing", "stationery", "consumables", "purchases"),
    "4802": ("printing", "stationery"),
    "4820": ("printing", "stationery"),
}


_SERVICE_NATURE_TERMS = {
    "service", "services", "amc", "maintenance", "repair", "repairs", "servicing",
    "installation", "commissioning", "calibration", "overhaul", "inspection",
    "consulting", "consultancy", "advisory", "software", "saas", "subscription",
    "license", "licence", "renewal", "bandwidth", "leasedline", "leased",
    "internet", "broadband", "telecom", "courier", "freight", "transport",
    "labour", "labor", "jobwork", "cleaning", "audit", "legal",
    "professional", "fee", "fees", "training", "hosting", "cloud", "rental", "rent",
}

_SERVICE_UNITS = {
    "hr", "hrs", "hour", "hours", "day", "days", "wk", "week", "weeks",
    "mth", "mo", "mon", "month", "months", "yr", "year", "years",
    "job", "jobs", "ls", "lumpsum", "visit", "visits", "service",
}

# Compound spare-part modifiers: when paired with equipment nouns (pump/motor/valve/etc.), classify as OPEX spares rather than whole-machine CAPEX
_SPARE_MODIFIER_TERMS = {
    "spare", "spares", "replacement", "repair", "subassembly", "part", "parts",
    "fuel", "water", "oil", "wiper", "starter", "blower", "clutch", "brake",
    "engine", "gearbox", "hydraulic", "coolant", "injector", "alternator",
    "radiator", "spark", "plug", "belt", "chain", "sprocket", "bush", "bushing",
    "pulley", "sensor", "thermostat", "pad", "liner", "shoe", "disc",
}


def _capex_min_threshold() -> Optional[Decimal]:
    raw = (os.getenv("CAPEX_MIN_AMOUNT") or "").strip()
    if not raw:
        return None
    try:
        val = Decimal(raw)
        return val if val > Decimal("0") else None
    except (InvalidOperation, ValueError):
        return None


def classify_item_nature(
    description: str,
    hsn_sac: str = "",
    unit: str = "",
) -> tuple[str, str]:
    """
    Classify a line item generically as ('SERVICE' | 'PHYSICAL_GOOD', reason).
    Services map directly to accounting ledgers and must never create tally Stock Items.
    """
    clean_hsn = re.sub(r"\s+", "", hsn_sac or "")
    if clean_hsn.startswith("99"):
        return "SERVICE", f"SAC {clean_hsn} classifies this line item as a service."

    u_clean = re.sub(r"[^a-z]", "", (unit or "").lower())
    if u_clean and u_clean in _SERVICE_UNITS:
        return "SERVICE", f"Service/time-based unit '{unit.strip()}' indicates a service transaction."

    desc_l = (description or "").lower()
    tokens = _tokenize(description)
    if "job work" in desc_l or "annual maintenance" in desc_l:
        return "SERVICE", "Service contract/job-work keywords detected."

    has_service_cue = bool(tokens & _SERVICE_NATURE_TERMS)
    # Physical goods accessories that still need stock tracking unless explicitly phrased as repair/maintenance/amc/installation
    explicit_service_act = bool(
        tokens & {"amc", "maintenance", "repair", "repairs", "servicing", "installation", "commissioning", "consulting", "consultancy", "audit", "subscription", "bandwidth", "internet", "broadband", "freight", "courier", "labour", "labor", "jobwork", "fee", "fees", "training", "hosting", "rental", "rent"}
    )
    if explicit_service_act:
        return "SERVICE", "Service/expense activity keywords detected (accounting-only; no Stock Item)."

    physical_sku_nouns = (_CAPEX_ASSET_TERMS | _OPEX_CONSUMABLE_TERMS | _SPARE_MODIFIER_TERMS) - _SERVICE_NATURE_TERMS
    if has_service_cue and not (tokens & physical_sku_nouns):
        return "SERVICE", "Service keywords detected without physical SKU nouns."

    return "PHYSICAL_GOOD", "Physical product or spare part eligible for inventory tracking."


def _tokenize(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 2}


def _has_fixed_asset_group(ledger: dict[str, Any], ancestors: dict[str, list[str]]) -> bool:
    pg = str(ledger.get("parent_group") or "")
    chain = ancestors.get(pg) or [pg]
    return "Fixed Assets" in chain


def _is_non_adjustment_ledger(name: str) -> bool:
    low = (name or "").lower()
    return not any(w in low for w in ("round off", "rounding", "discount"))


def classify_line_item_expenditure(
    description: str,
    hsn: str = "",
    amount: Optional[Decimal] = None,
    unit: str = "",
) -> tuple[str, str]:
    """
    Determine generic ('CAPEX' | 'OPEX', reason) from item description, HSN/SAC, unit, and amount.
    SAC 99xx, services, replacement spares, and items below configured CAPEX_MIN_AMOUNT are OpEx.
    """
    clean_hsn = re.sub(r"\s+", "", hsn or "")
    tokens = _tokenize(description)

    nature, nat_reason = classify_item_nature(description, hsn_sac=clean_hsn, unit=unit)
    if clean_hsn.startswith("99"):
        return "OPEX", f"SAC {clean_hsn} indicates a service (OpEx)."
    if nature == "SERVICE":
        return "OPEX", nat_reason

    has_opex_cue = bool(tokens & _OPEX_CONSUMABLE_TERMS)
    has_capex_cue = bool(tokens & _CAPEX_ASSET_TERMS)
    has_spare_mod = bool(tokens & _SPARE_MODIFIER_TERMS)

    if has_capex_cue and has_spare_mod and not (tokens & {"machine", "machinery", "laptop", "server", "desktop", "printer", "generator", "compressor"}):
        return "OPEX", "Replacement/automotive spare component classified as OpEx."

    threshold = _capex_min_threshold()
    below_threshold = bool(threshold is not None and amount is not None and amount > Decimal("0") and amount < threshold)

    if has_opex_cue and not has_capex_cue:
        return "OPEX", "Consumable/service/material item classified as OpEx."
    if has_capex_cue and not has_opex_cue:
        if below_threshold:
            return "OPEX", f"Amount ({amount}) is below CAPEX_MIN_AMOUNT threshold ({threshold}); classified as OpEx."
        return "CAPEX", "Durable asset/equipment item classified as CapEx (Fixed Assets)."
    if has_capex_cue and has_opex_cue:
        # e.g. "Printer Ink Cartridge" -> "ink"/"cartridge" makes it a consumable OpEx
        if tokens & {"ink", "toner", "cartridge", "refill", "refilling", "paper", "cable", "wire", "oil", "service", "repair", "amc"}:
            return "OPEX", "Consumable/service accessory for equipment classified as OpEx."
        if below_threshold:
            return "OPEX", f"Amount ({amount}) is below CAPEX_MIN_AMOUNT threshold ({threshold}); classified as OpEx."
        return "CAPEX", "Asset/equipment item classified as CapEx (Fixed Assets)."

    return "OPEX", "Standard purchase/expense item classified as OpEx."


def classify_and_map_line_item(
    *,
    description: str,
    hsn: str = "",
    unit: str = "",
    amount: Optional[Decimal] = None,
    voucher_type: str,
    snapshot: Optional[dict[str, Any]],
    approved_mappings: Optional[dict[str, Any]] = None,
    override_ledger: Optional[str] = None,
) -> dict[str, Any]:
    """
    Classify a single line item (CapEx vs OpEx & Service vs Physical Good) and map it
    dynamically to a compatible Tally ledger in `snapshot`. Zero external API calls.
    """
    v_low = (voucher_type or "").strip().lower()
    is_purchase_side = v_low in ("purchase", "debit note", "payment", "journal")
    role = "expense_or_purchase" if is_purchase_side else "income_or_sales"

    item_nature, nature_reason = classify_item_nature(description, hsn_sac=hsn, unit=unit)
    exp_type, exp_reason = classify_line_item_expenditure(description, hsn=hsn, amount=amount, unit=unit)
    if not is_purchase_side:
        exp_type = "INCOME"
        exp_reason = "Sales/income line item."

    if not snapshot:
        return {
            "item_nature": item_nature,
            "item_nature_reason": nature_reason,
            "expenditure_type": exp_type,
            "expenditure_reason": exp_reason,
            "ledger": override_ledger or None,
            "parent_group": None,
            "match_status": "UNMATCHED",
            "confidence_score": 0.0,
            "reason": "No Tally snapshot synced.",
            "mapping": None,
        }

    ancestors = snapshot.get("group_ancestors") or {}
    ledgers = snapshot.get("ledgers") or []
    compatible = [
        l for l in ledgers
        if is_group_compatible(l.get("parent_group", ""), voucher_type, role, ancestors)
        and _is_non_adjustment_ledger(l.get("ledger_name", ""))
    ]
    if not compatible:
        compatible = [
            l for l in ledgers
            if is_group_compatible(l.get("parent_group", ""), voucher_type, role, ancestors)
        ]

    # 1. Explicit accountant override for this line item
    if override_ledger and override_ledger.strip():
        ov = override_ledger.strip()
        for l in compatible:
            if l.get("ledger_name", "").strip().lower() == ov.lower():
                ov_exp = "CAPEX" if _has_fixed_asset_group(l, ancestors) else exp_type
                return {
                    "item_nature": item_nature,
                    "item_nature_reason": nature_reason,
                    "expenditure_type": ov_exp,
                    "expenditure_reason": "Selected by accountant.",
                    "ledger": l["ledger_name"],
                    "parent_group": l.get("parent_group"),
                    "match_status": "MATCHED",
                    "confidence_score": 1.0,
                    "reason": f"Accountant selected '{l['ledger_name']}' ({l.get('parent_group')}).",
                    "mapping": {
                        "extracted_name": description or ov,
                        "matched_ledger": l["ledger_name"],
                        "matched_parent_group": l.get("parent_group"),
                        "match_method": "item_override",
                        "match_status": "MATCHED",
                        "confidence_score": 1.0,
                        "reason": f"Accountant selected '{l['ledger_name']}'.",
                        "alternative_candidates": [],
                        "requires_human_approval": False,
                    },
                }

    # 2. Approved historical mapping for this item description (or HSN)
    for lookup_key in [k for k in (description, f"HSN:{hsn}" if hsn else "") if k]:
        hist = map_ledger_name(
            extracted_name=lookup_key,
            snapshot=snapshot,
            voucher_type=voucher_type,
            role=role,
            approved_mappings=approved_mappings,
        )
        if hist["match_status"] == "MATCHED" and hist.get("matched_ledger"):
            matched_l = next((x for x in compatible if x["ledger_name"] == hist["matched_ledger"]), None)
            hist_exp = "CAPEX" if (matched_l and _has_fixed_asset_group(matched_l, ancestors)) else exp_type
            return {
                "item_nature": item_nature,
                "item_nature_reason": nature_reason,
                "expenditure_type": hist_exp,
                "expenditure_reason": exp_reason,
                "ledger": hist["matched_ledger"],
                "parent_group": hist.get("matched_parent_group"),
                "match_status": "MATCHED",
                "confidence_score": hist.get("confidence_score", 0.98),
                "reason": hist.get("reason", "Matched via approved mapping."),
                "mapping": hist,
            }

    # 3. Filter pool by CapEx (Fixed Assets) vs OpEx Service (Expenses) vs OpEx Physical Goods
    if is_purchase_side:
        asset_pool = [l for l in compatible if _has_fixed_asset_group(l, ancestors)]
        opex_pool = [l for l in compatible if not _has_fixed_asset_group(l, ancestors)]
        if exp_type == "CAPEX" and asset_pool:
            target_pool = asset_pool
        elif item_nature == "SERVICE":
            service_expense_pool = [
                l for l in opex_pool
                if str(l.get("parent_group") or "") != "Purchase Accounts"
            ]
            target_pool = service_expense_pool or opex_pool or compatible
        else:
            target_pool = opex_pool or compatible
    else:
        target_pool = compatible

    desc_tokens = _tokenize(description)
    best_ledger: Optional[dict[str, Any]] = None
    best_score = -1.0

    # Score target_pool ledgers by HSN/SAC chapter hints + category hints + direct name token overlap
    hint_targets: set[str] = set()
    clean_hsn = re.sub(r"\s+", "", hsn or "")
    for prefix, hsn_kws in _HSN_SAC_LEDGER_HINTS.items():
        if clean_hsn.startswith(prefix):
            hint_targets.update(hsn_kws)
    for trigger_words, ledger_kws in _CATEGORY_LEDGER_HINTS:
        if desc_tokens & trigger_words:
            # Services must never pull physical-goods 'purchases' hints just from words like 'spares'
            if item_nature == "SERVICE" and "purchases" in ledger_kws:
                continue
            hint_targets.update(ledger_kws)

    for l in target_pool:
        lname = l.get("ledger_name", "")
        lnorm = normalize_ledger_name(lname)
        ltoks = _tokenize(lname)
        score = 0.0
        # Direct token overlap between item description and Tally ledger name
        overlap = desc_tokens & ltoks
        if overlap:
            score += 0.65 + 0.1 * min(len(overlap), 3)
        # Category / HSN-SAC hint match
        for hk in hint_targets:
            if hk in lnorm:
                score += 0.55
        # Slight preference for Purchase Accounts on generic physical goods; Expense catch-all on services
        pg = str(l.get("parent_group") or "")
        if pg == "Purchase Accounts" and exp_type == "OPEX" and item_nature != "SERVICE":
            score += 0.25 if len([x for x in target_pool if x.get("parent_group") == "Purchase Accounts"]) > 1 else 0.50
        elif item_nature == "SERVICE" and lnorm in ("indirect expenses", "direct expenses", "operating expenses", "other expenses", "service expenses"):
            score += 0.50
        elif pg == "Fixed Assets" and exp_type == "CAPEX":
            score += 0.25 if len([x for x in target_pool if x.get("parent_group") == "Fixed Assets"]) > 1 else 0.50
        elif pg == "Sales Accounts" and not is_purchase_side:
            score += 0.25 if len([x for x in target_pool if x.get("parent_group") == "Sales Accounts"]) > 1 else 0.50

        if score > best_score:
            best_score = score
            best_ledger = l

    if best_ledger:
        is_confident = best_score >= 0.50 or len(target_pool) == 1
        status = "MATCHED" if is_confident else "AMBIGUOUS"
        return {
            "item_nature": item_nature,
            "item_nature_reason": nature_reason,
            "expenditure_type": "CAPEX" if _has_fixed_asset_group(best_ledger, ancestors) else exp_type,
            "expenditure_reason": exp_reason,
            "ledger": best_ledger["ledger_name"] if status == "MATCHED" else None,
            "parent_group": best_ledger.get("parent_group") if status == "MATCHED" else None,
            "match_status": status,
            "confidence_score": round(min(best_score, 0.96), 2) if status == "MATCHED" else 0.0,
            "reason": (
                f"{exp_reason} Matched '{best_ledger['ledger_name']}' ({best_ledger.get('parent_group')})."
                if status == "MATCHED"
                else f"{exp_reason} Multiple compatible ledgers found; select the exact ledger."
            ),
            "mapping": {
                "extracted_name": description,
                "matched_ledger": best_ledger["ledger_name"] if status == "MATCHED" else None,
                "matched_parent_group": best_ledger.get("parent_group") if status == "MATCHED" else None,
                "match_method": "item_capex_opex_classifier",
                "match_status": status,
                "confidence_score": round(min(best_score, 0.96), 2) if status == "MATCHED" else 0.0,
                "reason": exp_reason,
                "alternative_candidates": [
                    {"ledger_name": c["ledger_name"], "parent_group": c.get("parent_group"), "score": 0.75}
                    for c in target_pool[:8]
                ],
                "requires_human_approval": status != "MATCHED",
            },
        }

    return {
        "item_nature": item_nature,
        "item_nature_reason": nature_reason,
        "expenditure_type": exp_type,
        "expenditure_reason": exp_reason,
        "ledger": None,
        "parent_group": None,
        "match_status": "UNMATCHED",
        "confidence_score": 0.0,
        "reason": f"No compatible ledger found for {exp_type} item.",
        "mapping": None,
    }
