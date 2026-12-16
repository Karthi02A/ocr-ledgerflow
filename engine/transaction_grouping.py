from __future__ import annotations

import copy
import re
from typing import Any, Optional

from engine.grouper import (
    GROUPING_AUDIT_FILE,
    UPLOAD_DIR,
    VOUCHER_GROUPS_DIR,
    get_voucher_group,
    merge_vouchers,
)
from engine.normalizer import normalize_amount_str, normalize_date_str, to_snake_case

# Canonical Page Roles
ROLE_PRIMARY_INVOICE = "PRIMARY_INVOICE"
ROLE_PAYMENT_VOUCHER = "PAYMENT_VOUCHER"
ROLE_RECEIPT_VOUCHER = "RECEIPT_VOUCHER"
ROLE_INWARD_CHECKLIST = "INWARD_CHECKLIST"
ROLE_DELIVERY_NOTE = "DELIVERY_NOTE"
ROLE_PURCHASE_ORDER = "PURCHASE_ORDER"
ROLE_CONTINUATION_PAGE = "CONTINUATION_PAGE"
ROLE_OTHER_SUPPORTING = "OTHER_SUPPORTING_DOCUMENT"
ROLE_UNKNOWN = "UNKNOWN"

PRIMARY_ACCOUNTING_ROLES = {
    ROLE_PRIMARY_INVOICE,
    ROLE_PAYMENT_VOUCHER,
    ROLE_RECEIPT_VOUCHER,
}
SUPPORTING_ROLES = {
    ROLE_INWARD_CHECKLIST,
    ROLE_DELIVERY_NOTE,
    ROLE_PURCHASE_ORDER,
    ROLE_OTHER_SUPPORTING,
}

_GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
_PAGE_SEQ_RE = re.compile(r"(?i)\bpage\s*(\d+)\s*(?:of|/)\s*(\d+)\b")


def _iter_fields(page_doc: dict[str, Any]) -> list[dict[str, Any]]:
    fields = list(page_doc.get("fields") or [])
    if not fields and isinstance(page_doc.get("sections"), list):
        for sec in page_doc["sections"]:
            fields.extend(sec.get("fields") or [])
    return fields


def _raw_text(page_doc: dict[str, Any]) -> str:
    return str((page_doc.get("raw_ocr") or {}).get("raw_text") or "")


def _norm_party(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"^(?:m\s*/\s*s\.?|messrs\.?)\s+", "", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_id_token(val: str) -> str:
    s = (val or "").strip().upper()
    s = re.sub(r"\b(RECEIVED|NOT RECEIVED|ORIGINAL|COPY)\b", "", s)
    s = re.sub(r"[^A-Z0-9/-]", "", s).strip("-/")
    return s


def classify_page_role(page_doc: dict[str, Any]) -> str:
    """Classify a single extracted page into a canonical document role."""
    dt = str(page_doc.get("document_type") or "").strip().lower()
    raw = _raw_text(page_doc).lower()
    fields = _iter_fields(page_doc)
    labels_joined = " ".join(str(f.get("original_label") or "").lower() for f in fields)
    combined = f"{dt} {labels_joined} {raw}"

    # Check explicit continuation page cues (e.g. Page 2 of 2 without its own invoice header)
    m = _PAGE_SEQ_RE.search(raw) or _PAGE_SEQ_RE.search(dt)
    if m and int(m.group(1)) > 1:
        has_own_header = any(k in dt for k in ("inward", "delivery note", "purchase order", "payment", "receipt"))
        if not has_own_header:
            return ROLE_CONTINUATION_PAGE
    if "continuation" in dt or "contd" in dt or "continued from page" in raw:
        return ROLE_CONTINUATION_PAGE

    if "material inward" in combined or "inward check" in combined or "purchase entry date" in labels_joined:
        return ROLE_INWARD_CHECKLIST
    if "delivery note" in dt or "delivery challan" in combined or "challan no" in labels_joined:
        return ROLE_DELIVERY_NOTE
    if "purchase order" in dt or ("purchase order" in raw and "tax invoice" not in dt and "invoice" not in dt):
        return ROLE_PURCHASE_ORDER
    if "payment voucher" in dt or ("payment" in dt and "voucher" in dt) or "paid to" in labels_joined:
        return ROLE_PAYMENT_VOUCHER
    if "receipt voucher" in dt or ("receipt" in dt and "voucher" in dt) or "received from" in labels_joined:
        return ROLE_RECEIPT_VOUCHER
    if "invoice" in dt or "tax invoice" in raw or "invoice no" in labels_joined:
        return ROLE_PRIMARY_INVOICE
    if any(w in combined for w in ("supporting", "declaration", "annexure", "certificate", "eway", "e-way")):
        return ROLE_OTHER_SUPPORTING
    return ROLE_UNKNOWN


def extract_linking_signals(page_doc: dict[str, Any], role: Optional[str] = None) -> dict[str, Any]:
    """
    Extract normalized linking signals from an already-extracted page.
    Keeps invoice_number, purchase_order_number, and other_reference strictly separate.
    """
    resolved_role = role or classify_page_role(page_doc)
    fields = _iter_fields(page_doc)
    raw = _raw_text(page_doc)

    party_name = ""
    fallback_company_name = ""
    signatory_company_name = ""
    party_gstin = ""
    invoice_number = ""
    purchase_order_number = ""
    delivery_note_number = ""
    other_reference = ""
    doc_date = ""
    total_amount: Optional[float] = None

    for fld in fields:
        lbl = str(fld.get("original_label") or "").strip().lower()
        key = to_snake_case(str(fld.get("generated_key") or lbl))
        val = str(fld.get("raw_value") if fld.get("raw_value") not in (None, "") else fld.get("normalized_value") or "").strip()
        if not val:
            continue

        if not party_gstin:
            gm = _GSTIN_RE.search(val.upper())
            if gm:
                party_gstin = gm.group(0)

        if not party_name and any(w in lbl for w in ("supplier", "vendor", "seller", "party", "paid to", "received from")):
            if "gstin" not in lbl and "address" not in lbl and "phone" not in lbl and "ref" not in lbl:
                party_name = val

        if not fallback_company_name and key in ("company_name", "issuer_name", "organization_name"):
            if "buyer" not in str(fld.get("section") or "").lower():
                fallback_company_name = val

        if not signatory_company_name and ("signatory" in lbl or key.startswith("for_")):
            cleaned_sig = re.sub(r"\[[^\]]*\]", "", val).strip()
            m_for = re.match(r"^for\s+(.+)$", cleaned_sig, re.I)
            cand_sig = m_for.group(1).strip() if m_for else (cleaned_sig if key.startswith("for_") else "")
            if cand_sig and cand_sig.lower() not in ("signature", "stamp", "authorised signatory", "authorized signatory"):
                signatory_company_name = cand_sig

        # Strict separation of identifier types
        if not invoice_number and any(w in lbl for w in ("invoice no", "invoice number", "inv no", "commercial inv", "bill no")):
            invoice_number = _norm_id_token(val.split("/")[0] if "received" in val.lower() else val)
        elif not purchase_order_number and any(w in lbl for w in ("order no", "po no", "p.o. no", "purchase order")):
            purchase_order_number = _norm_id_token(val)
        elif not delivery_note_number and any(w in lbl for w in ("delivery note", "challan no")):
            delivery_note_number = _norm_id_token(val)
        elif not other_reference and any(w in lbl for w in ("reference", "ref no", "utr", "cheque no")):
            other_reference = _norm_id_token(val)

        if not doc_date and any(w in lbl for w in ("date", "dated")) and "due" not in lbl:
            iso, ok = normalize_date_str(val)
            if ok and iso:
                doc_date = iso

        if any(w in key for w in ("total_amount", "grand_total", "net_amount", "invoice_total")) or lbl in ("total", "amount", "total amount"):
            num, ok = normalize_amount_str(val)
            if ok and num is not None:
                if total_amount is None or "total" in lbl:
                    total_amount = num

    if not party_name:
        if resolved_role in (ROLE_INWARD_CHECKLIST, ROLE_DELIVERY_NOTE, ROLE_OTHER_SUPPORTING):
            party_name = signatory_company_name
        else:
            party_name = fallback_company_name or signatory_company_name

    if not party_gstin:
        gm = _GSTIN_RE.search(raw.upper())
        if gm:
            party_gstin = gm.group(0)

    seq_m = _PAGE_SEQ_RE.search(raw) or _PAGE_SEQ_RE.search(str(page_doc.get("document_type") or ""))
    page_seq = (int(seq_m.group(1)), int(seq_m.group(2))) if seq_m else None

    return {
        "role": resolved_role,
        "document_type": str(page_doc.get("document_type") or "Unknown"),
        "party_name": party_name,
        "party_name_norm": _norm_party(party_name),
        "party_gstin": party_gstin,
        "invoice_number": invoice_number,
        "purchase_order_number": purchase_order_number,
        "delivery_note_number": delivery_note_number,
        "other_reference": other_reference,
        "date": doc_date,
        "total_amount": total_amount,
        "page_sequence": page_seq,
    }


def _parties_conflict(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> bool:
    ga, gb = sig_a.get("party_gstin", ""), sig_b.get("party_gstin", "")
    if ga and gb and ga != gb:
        return True
    na, nb = sig_a.get("party_name_norm", ""), sig_b.get("party_name_norm", "")
    if na and nb:
        if na == nb or na in nb or nb in na:
            return False
        # Distinct non-overlapping supplier names -> conflict
        return True
    return False


def _amounts_match(sig_a: dict[str, Any], sig_b: dict[str, Any], tol: float = 0.01) -> bool:
    aa, ab = sig_a.get("total_amount"), sig_b.get("total_amount")
    if aa is None or ab is None:
        return False
    return abs(float(aa) - float(ab)) <= tol


def evaluate_page_pair(
    sig_a: dict[str, Any],
    sig_b: dict[str, Any],
    *,
    is_adjacent: bool = False,
) -> dict[str, Any]:
    """
    Evaluate whether two pages belong to the same accounting transaction.
    Returns {decision: 'auto_group' | 'suggested_group' | 'keep_separate', confidence, reasons}.
    """
    ra, rb = sig_a["role"], sig_b["role"]

    # Safeguard: Never auto-merge two PRIMARY_INVOICE documents
    if ra == ROLE_PRIMARY_INVOICE and rb == ROLE_PRIMARY_INVOICE:
        return {
            "decision": "keep_separate",
            "confidence": "none",
            "reasons": ["Two PRIMARY_INVOICE pages are never automatically merged."],
        }

    if _parties_conflict(sig_a, sig_b):
        return {
            "decision": "keep_separate",
            "confidence": "none",
            "reasons": ["Conflicting supplier/party name or GSTIN."],
        }

    # Conflicting invoice numbers (when both present) must never merge
    inv_a, inv_b = sig_a.get("invoice_number", ""), sig_b.get("invoice_number", "")
    if inv_a and inv_b and inv_a != inv_b:
        return {
            "decision": "keep_separate",
            "confidence": "none",
            "reasons": [f"Conflicting invoice numbers ({inv_a} != {inv_b})."],
        }

    # Case 1: Explicit continuation page
    if rb == ROLE_CONTINUATION_PAGE and ra in PRIMARY_ACCOUNTING_ROLES:
        seq_b = sig_b.get("page_sequence")
        if (inv_a and inv_b and inv_a == inv_b) or (seq_b and seq_b[0] > 1 and is_adjacent):
            return {
                "decision": "auto_group",
                "confidence": "high",
                "reasons": ["Multi-page continuation of primary document."],
            }

    # Case 2: Primary document + Supporting document
    is_primary_plus_support = (ra in PRIMARY_ACCOUNTING_ROLES and rb in SUPPORTING_ROLES) or (
        rb in PRIMARY_ACCOUNTING_ROLES and ra in SUPPORTING_ROLES
    )
    if is_primary_plus_support:
        prim, supp = (sig_a, sig_b) if ra in PRIMARY_ACCOUNTING_ROLES else (sig_b, sig_a)
        amt_ok = _amounts_match(prim, supp)
        inv_match = bool(inv_a and inv_b and inv_a == inv_b)
        po_match = bool(
            prim.get("purchase_order_number")
            and supp.get("purchase_order_number")
            and prim["purchase_order_number"] == supp["purchase_order_number"]
        )
        dn_match = bool(
            prim.get("delivery_note_number")
            and supp.get("delivery_note_number")
            and prim["delivery_note_number"] == supp["delivery_note_number"]
        )
        same_party = bool(
            (prim.get("party_gstin") and prim["party_gstin"] == supp.get("party_gstin"))
            or (prim.get("party_name_norm") and prim["party_name_norm"] == supp.get("party_name_norm"))
        )

        # Date sanity: inward/delivery supporting doc shouldn't predate invoice by >1 day unless PO
        date_ok = True
        if prim.get("date") and supp.get("date") and supp["role"] == ROLE_INWARD_CHECKLIST:
            date_ok = supp["date"] >= prim["date"]

        # Strong evidence: matching invoice_number + (amount or party) OR (PO/DN match + amount + party)
        if inv_match and (amt_ok or same_party) and date_ok:
            return {
                "decision": "auto_group",
                "confidence": "high",
                "reasons": [f"Matching invoice_number ({inv_a}) + {'amount' if amt_ok else 'party'} for primary & supporting doc."],
            }
        if (po_match or dn_match) and amt_ok and same_party and date_ok:
            return {
                "decision": "auto_group",
                "confidence": "high",
                "reasons": ["Matching PO/Delivery Note number, party, and amount."],
            }

        # Medium evidence: supporting doc with matching amount + date sanity (+ same party or adjacent), missing invoice_no -> suggest only
        if amt_ok and date_ok and (same_party or is_adjacent) and not (inv_a and inv_b):
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "reasons": ["Supporting document matches amount/date/adjacency but lacks matching invoice_number; confirmation required."],
            }

    return {
        "decision": "keep_separate",
        "confidence": "low",
        "reasons": ["Insufficient multi-signal evidence (amount-only or adjacency-only never auto-merges)."],
    }


def _page_keys_for_group(group: dict[str, Any]) -> list[tuple[str, int]]:
    return [(str(p["file_id"]), int(p["page_idx"])) for p in group.get("pages") or []]


def analyze_and_group_vouchers(
    voucher_records: list[dict[str, Any]],
    *,
    auto_merge: bool = True,
    actor: str = "auto_grouper",
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """
    Analyze existing extracted voucher_groups (ordered by sequence) using cached OCR results.
    - Strong evidence -> auto-merges via grouper.merge_vouchers (reversible & audited).
    - Medium evidence -> returns suggested_groups requiring explicit human confirmation.
    - Weak/conflicting -> kept separate.
    """
    analyzed = []
    for idx, rec in enumerate(voucher_records):
        vid = rec["voucher_id"]
        ext = rec.get("extracted") or {}
        role = classify_page_role(ext)
        sig = extract_linking_signals(ext, role=role)
        analyzed.append({"idx": idx, "voucher_id": vid, "group": rec.get("group"), "extracted": ext, "signal": sig})

    auto_merged: list[dict[str, Any]] = []
    suggested_groups: list[dict[str, Any]] = []
    consumed: set[str] = set()

    for i, base in enumerate(analyzed):
        base_vid = base["voucher_id"]
        if base_vid in consumed:
            continue
        if base["signal"]["role"] not in PRIMARY_ACCOUNTING_ROLES:
            continue

        merge_targets: list[str] = []
        merge_reasons: list[str] = []
        for j, cand in enumerate(analyzed):
            cand_vid = cand["voucher_id"]
            if j == i or cand_vid in consumed:
                continue
            # Avoid symmetric duplicate evaluation of earlier primary roles already checked at i=j
            if j < i and cand["signal"]["role"] in PRIMARY_ACCOUNTING_ROLES:
                continue
            ev = evaluate_page_pair(base["signal"], cand["signal"], is_adjacent=(abs(j - i) == 1))
            if ev["decision"] == "auto_group":
                merge_targets.append(cand_vid)
                merge_reasons.extend(ev["reasons"])
                consumed.add(cand_vid)
            elif ev["decision"] == "suggested_group":
                base_keys = _page_keys_for_group(base["group"] or {"pages": []})
                cand_keys = _page_keys_for_group(cand["group"] or {"pages": []})
                suggested_groups.append({
                    "primary_voucher_id": base_vid,
                    "supporting_voucher_id": cand_vid,
                    "voucher_ids": [base_vid, cand_vid],
                    "expected_page_keys": {base_vid: base_keys, cand_vid: cand_keys},
                    "confidence": ev["confidence"],
                    "reasons": ev["reasons"],
                    "requires_confirmation": True,
                })

        if merge_targets:
            consumed.add(base_vid)
            all_ids = [base_vid] + merge_targets
            if auto_merge:
                merged_grp = merge_vouchers(
                    all_ids,
                    actor=actor,
                    label=f"Auto-grouped ({base['signal']['document_type']})",
                    groups_dir=groups_dir,
                    upload_dir=upload_dir,
                    audit_path=audit_path,
                )
                auto_merged.append({
                    "merged_voucher_id": merged_grp["voucher_id"],
                    "source_voucher_ids": all_ids,
                    "reasons": merge_reasons,
                    "page_count": merged_grp["page_count"],
                })
            else:
                auto_merged.append({"source_voucher_ids": all_ids, "reasons": merge_reasons})

    # Compute distinct counts
    total_pages = sum(len((r.get("group") or {}).get("pages") or [1]) for r in voucher_records)
    doc_count = sum(1 for a in analyzed if a["signal"]["role"] != ROLE_CONTINUATION_PAGE)
    remaining_unmerged = sum(1 for a in analyzed if a["voucher_id"] not in consumed)
    accounting_tx_count = len(auto_merged) + remaining_unmerged

    return {
        "auto_merged": auto_merged,
        "suggested_groups": suggested_groups,
        "counts": {
            "page_count": total_pages,
            "document_count": doc_count,
            "accounting_transaction_count": accounting_tx_count,
        },
    }


def confirm_suggested_group(
    *,
    voucher_ids: list[str],
    expected_page_keys: dict[str, list[list[Any]]],
    actor: str = "reviewer",
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Validate suggested group against latest persisted state before merging."""
    if len(voucher_ids) < 2:
        raise ValueError("At least 2 voucher_ids are required to confirm a suggested group.")

    for vid in voucher_ids:
        grp = get_voucher_group(vid, groups_dir=groups_dir)
        if not grp or grp.get("status") == "archived":
            raise ValueError(f"Stale suggestion: voucher '{vid}' no longer exists or is already merged/archived.")
        actual_keys = [list(k) for k in _page_keys_for_group(grp)]
        exp_keys = [list(k) for k in (expected_page_keys.get(vid) or [])]
        if exp_keys and actual_keys != exp_keys:
            raise ValueError(f"Stale suggestion: pages in '{vid}' changed since suggestion was generated.")

    merged = merge_vouchers(
        voucher_ids,
        actor=actor,
        groups_dir=groups_dir,
        upload_dir=upload_dir,
        audit_path=audit_path,
    )
    return {"status": "confirmed_and_merged", "voucher": merged}


def consolidate_transaction_pages(
    page_docs: list[dict[str, Any]],
    *,
    document_id: str,
) -> dict[str, Any]:
    """
    Role-aware consolidation of multiple extracted pages belonging to one transaction.
    Preserves primary invoice accounting data, keeps supporting docs separate,
    avoids duplicate amounts, and preserves all raw_ocr and source_page metadata.
    Idempotent: calling again on already-consolidated output will never duplicate
    supporting_documents or mutate original page OCR dictionaries.
    """
    if not page_docs:
        return {"document_id": document_id, "document_type": "Unknown", "pages": [], "fields": [], "tables": []}

    # Unpack already-consolidated docs cleanly so repeated consolidation stays idempotent
    flat_pages: list[dict[str, Any]] = []
    for p in page_docs:
        if (
            isinstance(p, dict)
            and "primary_role" in p
            and "supporting_documents" in p
            and isinstance(p.get("pages"), list)
            and p["pages"]
        ):
            flat_pages.extend(copy.deepcopy(sub) for sub in p["pages"] if isinstance(sub, dict))
        elif isinstance(p, dict):
            flat_pages.append(copy.deepcopy(p))

    if not flat_pages:
        return {"document_id": document_id, "document_type": "Unknown", "pages": [], "fields": [], "tables": []}

    classified = []
    for idx, p in enumerate(flat_pages):
        role = classify_page_role(p)
        sig = extract_linking_signals(p, role=role)
        classified.append({"page_index": idx + 1, "role": role, "signals": sig, "doc": p})

    primaries = [c for c in classified if c["role"] in PRIMARY_ACCOUNTING_ROLES]
    primary_entry = primaries[0] if primaries else classified[0]
    continuations = [c for c in classified if c["role"] == ROLE_CONTINUATION_PAGE]
    supporting = [c for c in classified if c is not primary_entry and c["role"] != ROLE_CONTINUATION_PAGE]

    primary_doc = primary_entry["doc"]
    consolidated_fields = list(copy.deepcopy(primary_doc.get("fields") or []))
    if not consolidated_fields and primary_doc.get("sections"):
        for s in primary_doc["sections"]:
            consolidated_fields.extend(copy.deepcopy(s.get("fields") or []))
    consolidated_tables = list(copy.deepcopy(primary_doc.get("tables") or []))

    # Append continuation page line items/tables without overwriting primary header
    for cont in continuations:
        consolidated_tables.extend(copy.deepcopy(cont["doc"].get("tables") or []))
        for f in _iter_fields(cont["doc"]):
            if to_snake_case(str(f.get("original_label") or "")) not in {"total_amount", "grand_total"}:
                consolidated_fields.append(copy.deepcopy(f))

    supporting_docs_summary = [
        {
            "source_page": s["page_index"],
            "role": s["role"],
            "document_type": s["signals"]["document_type"],
            "signals": s["signals"],
            "fields": copy.deepcopy(_iter_fields(s["doc"])),
        }
        for s in supporting
    ]

    page_count = len(flat_pages)
    doc_count = sum(1 for c in classified if c["role"] != ROLE_CONTINUATION_PAGE)

    return {
        "document_id": document_id,
        "document_type": primary_doc.get("document_type") or "Unknown",
        "primary_role": primary_entry["role"],
        "page_count": page_count,
        "document_count": doc_count,
        "accounting_transaction_count": 1,
        "fields": consolidated_fields,
        "tables": consolidated_tables,
        "supporting_documents": supporting_docs_summary,
        "pages": flat_pages,  # Preserves all original per-page OCR & images
        "review_required": any(p.get("review_required") for p in flat_pages),
    }
