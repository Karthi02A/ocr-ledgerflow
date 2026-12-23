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
_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_PAGE_SEQ_RE = re.compile(r"(?i)\bpage\s*(\d+)\s*(?:of|/)\s*(\d+)\b")
_GRID_LABEL_HINTS = (
    "amount",
    "order no",
    "purchase entry",
    "commercial inv",
    "date",
    "verified by",
    "entered by",
    "cheque no",
    "material received",
    "deviations",
)


def _iter_fields(page_doc: dict[str, Any]) -> list[dict[str, Any]]:
    fields = list(page_doc.get("fields") or [])
    if not fields and isinstance(page_doc.get("sections"), list):
        for sec in page_doc["sections"]:
            fields.extend(sec.get("fields") or [])
    return fields


def _iter_grid_table_kv(page_doc: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract (label, value) pairs from key-value grid tables (e.g. inward checklists)."""
    pairs: list[tuple[str, str]] = []
    for tbl in page_doc.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        rows: list[list[Any]] = []
        hdrs = tbl.get("headers") or tbl.get("columns") or []
        if isinstance(hdrs, list) and hdrs:
            rows.append(hdrs)
        for r in tbl.get("rows") or []:
            if isinstance(r, list):
                rows.append(r)
        i = 0
        while i + 1 < len(rows):
            r_lbl = [str(c or "").strip() for c in rows[i]]
            r_val = [str(c or "").strip() for c in rows[i + 1]]
            lbl_hits = sum(1 for c in r_lbl if any(h in c.lower() for h in _GRID_LABEL_HINTS))
            if lbl_hits >= 2 and len(r_lbl) == len(r_val):
                for l_txt, v_txt in zip(r_lbl, r_val):
                    if l_txt and v_txt and v_txt != "-":
                        pairs.append((l_txt, v_txt))
                i += 2
                continue
            i += 1
    return pairs


def _extract_table_totals(page_doc: dict[str, Any]) -> list[float]:
    """Extract numeric total amounts from invoice summary/line-item tables."""
    totals: list[float] = []
    for tbl in page_doc.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        tname = str(tbl.get("table_name") or tbl.get("title") or "").lower()
        hdrs = [str(c or "").strip() for c in (tbl.get("headers") or tbl.get("columns") or [])]
        if "total" in tname:
            for c in hdrs:
                num, ok = normalize_amount_str(c)
                if ok and num is not None and num > 0:
                    totals.append(num)
        for r in tbl.get("rows") or []:
            if not isinstance(r, list) or not r:
                continue
            row_txt = " ".join(str(c or "").lower() for c in r)
            if any(k in row_txt for k in ("total", "grand total", "sub total", "subtotal", "taxable")):
                for c in reversed(r):
                    cleaned = re.sub(r"(?i)^(?:rupees|inr|rs\.?)\s*", "", str(c or "").strip())
                    num, ok = normalize_amount_str(cleaned)
                    if ok and num is not None and num > 0:
                        totals.append(num)
                        break
    return totals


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


_OCR_CONFUSABLE_TRANS = str.maketrans({
    "I": "1",
    "L": "1",
    "O": "0",
    "Q": "0",
    "S": "5",
    "B": "8",
    "Z": "2",
})


def _ocr_canonical_id(val: str) -> str:
    """Normalize visually confusable OCR characters (e.g. I/1/L, O/0) for secondary comparison."""
    return _norm_id_token(val).translate(_OCR_CONFUSABLE_TRANS)


def _is_ocr_confusable_inv_match(inv_a: str, inv_b: str) -> bool:
    """Return True only when two differing IDs are identical under visual OCR-confusion mapping and within edit distance 2."""
    if not inv_a or not inv_b or inv_a == inv_b:
        return False
    if _ocr_canonical_id(inv_a) != _ocr_canonical_id(inv_b):
        return False
    return _edit_distance_le(inv_a, inv_b, max_dist=2) <= 2


def _edit_distance_le(a: str, b: str, max_dist: int = 2) -> int:
    """Compute bounded Levenshtein distance between two short strings."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > max_dist:
        return max_dist + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _parties_overlap(na: str, nb: str) -> bool:
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    ta = {t for t in na.split() if len(t) > 2 and t not in ("pvt", "ltd", "private", "limited", "and", "chennai")}
    tb = {t for t in nb.split() if len(t) > 2 and t not in ("pvt", "ltd", "private", "limited", "and", "chennai")}
    if ta and tb:
        overlap = len(ta & tb) / min(len(ta), len(tb))
        return overlap >= 0.75
    return False


def classify_page_role(page_doc: dict[str, Any]) -> str:
    """Classify a single extracted page into a canonical document role."""
    dt = str(page_doc.get("document_type") or "").strip().lower()
    raw = _raw_text(page_doc).lower()
    fields = _iter_fields(page_doc)
    labels_joined = " ".join(str(f.get("original_label") or "").lower() for f in fields)
    table_names = " ".join(str((t or {}).get("table_name") or (t or {}).get("title") or "").lower() for t in (page_doc.get("tables") or []))
    combined = f"{dt} {labels_joined} {table_names} {raw}"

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
    if (
        ("delivery note" in dt or "delivery challan" in dt or "delivery challan" in raw or "delivery note" in raw)
        and "invoice" not in dt
    ):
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
    Separates seller vs buyer identities, keeps reference IDs distinct, and
    extracts a multi-scalar financial profile (taxable_subtotal, gross_total, candidate_amounts).
    """
    resolved_role = role or classify_page_role(page_doc)
    fields = _iter_fields(page_doc)
    raw = _raw_text(page_doc)

    party_name = ""
    fallback_company_name = ""
    signatory_company_name = ""
    buyer_name = ""
    party_gstin = ""
    buyer_gstin = ""
    party_pan = ""
    invoice_number = ""
    purchase_order_number = ""
    delivery_note_number = ""
    other_reference = ""
    doc_date = ""
    prev_date_lbl = ""
    all_dates: list[str] = []
    taxable_subtotal: Optional[float] = None
    gross_total: Optional[float] = None
    total_amount: Optional[float] = None
    candidate_amounts: list[float] = []
    bank_account = ""

    def _add_amount(num: float) -> None:
        if num > 0 and all(abs(num - ex) > 0.01 for ex in candidate_amounts):
            candidate_amounts.append(num)

    # Combine structured fields + grid-table key-value pairs
    all_items: list[tuple[str, str, str, str]] = []
    for fld in fields:
        lbl = str(fld.get("original_label") or "").strip().lower()
        key = to_snake_case(str(fld.get("generated_key") or lbl))
        sec = str(fld.get("section") or "").strip().lower()
        val = str(fld.get("raw_value") if fld.get("raw_value") not in (None, "") else fld.get("normalized_value") or "").strip()
        if val:
            all_items.append((lbl, key, sec, val))
    for g_lbl, g_val in _iter_grid_table_kv(page_doc):
        lbl_l = g_lbl.strip().lower()
        all_items.append((lbl_l, to_snake_case(lbl_l), "checklist_grid", g_val))

    for lbl, key, sec, val in all_items:
        is_buyer_ctx = any(b in sec for b in ("buyer", "billed to", "shipped to", "consignee", "recipient", "billing")) or any(
            b in lbl for b in ("buyer", "billed to", "shipped to", "consignee")
        )

        gm = _GSTIN_RE.search(val.upper())
        if gm:
            gval = gm.group(0)
            if is_buyer_ctx:
                if not buyer_gstin:
                    buyer_gstin = gval
            elif not party_gstin:
                party_gstin = gval

        if not party_pan and "pan" in lbl and not is_buyer_ctx:
            pm = _PAN_RE.search(val.upper())
            if pm:
                party_pan = pm.group(0)

        if is_buyer_ctx:
            if not buyer_name and any(w in lbl for w in ("name", "buyer", "consignee", "to")) and "gstin" not in lbl and "address" not in lbl:
                buyer_name = val
        else:
            if not party_name and any(w in lbl for w in ("supplier", "vendor", "seller", "party", "paid to", "received from")):
                if not any(ex in lbl for ex in ("gstin", "address", "phone", "mobile", "email", "ref", "contact", "person")):
                    party_name = val
            if not fallback_company_name and key in ("company_name", "issuer_name", "organization_name"):
                fallback_company_name = val

        if not signatory_company_name and ("signatory" in lbl or key == "for" or key.startswith("for_")):
            cleaned_sig = re.sub(r"\[[^\]]*\]", "", val).strip()
            m_for = re.match(r"^for\s+(.+)$", cleaned_sig, re.I)
            cand_sig = m_for.group(1).strip() if m_for else (cleaned_sig if (key == "for" or key.startswith("for_")) else "")
            if cand_sig and cand_sig.lower() not in ("signature", "stamp", "authorised signatory", "authorized signatory"):
                signatory_company_name = cand_sig

        # Strict separation of identifier types
        is_inv_lbl = any(w in lbl for w in ("invoice no", "invoice number", "inv no", "commercial inv", "bill no")) or (
            lbl == "#" and any(w in sec for w in ("invoice", "header", "metadata"))
        )
        if not invoice_number and is_inv_lbl:
            cleaned_inv = re.sub(
                r"(?i)\b(received|not received|not rec|rec|original|duplicate|triplicate|quadruplicate|extra|copy|nil|yes|no)\b",
                "",
                val,
            ).strip(" /.-")
            if cleaned_inv:
                invoice_number = _norm_id_token(cleaned_inv.split()[0] if " " in cleaned_inv and "/" not in cleaned_inv else cleaned_inv)
        elif not purchase_order_number and any(w in lbl for w in ("order no", "po no", "p.o. no", "p.o no", "purchase order", "cust po")):
            po_tok = _norm_id_token(val.split("/")[0] if re.search(r"/\s*\d{2}\.\d{2}\.\d{2,4}", val) else val)
            if po_tok and po_tok != "NIL":
                purchase_order_number = po_tok
        elif not delivery_note_number and any(w in lbl for w in ("delivery note", "challan no")):
            dn_tok = _norm_id_token(val)
            if dn_tok and dn_tok != "NIL":
                delivery_note_number = dn_tok
        elif not other_reference and any(w in lbl for w in ("reference", "ref no", "utr", "cheque no")):
            ref_tok = _norm_id_token(val)
            if ref_tok and ref_tok != "NIL":
                other_reference = ref_tok

        if any(w in lbl for w in ("date", "dated")) and "due" not in lbl:
            # Handle composite values like '04/08/25' or '01/09/25' embedded in text
            d_cand = val
            if not re.match(r"^\d", d_cand):
                dm = re.search(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b", d_cand)
                if dm:
                    d_cand = dm.group(0)
            iso, ok = normalize_date_str(d_cand)
            if ok and iso:
                all_dates.append(iso)
                is_ack = "ack" in lbl
                is_pref = lbl in ("dated", "date", "invoice date", "date of invoice")
                if not doc_date or (is_pref and doc_date and "ack" in prev_date_lbl):
                    doc_date = iso
                    prev_date_lbl = lbl

        # Financial profile extraction
        is_gross_lbl = (
            any(w in key for w in ("grand_total", "invoice_amount", "total_gross_amount", "total_amount", "net_amount", "invoice_total", "bill_amount", "bill_total", "net_payable", "total_invoice_value"))
            or lbl in ("total", "grand total", "invoice amount", "total gross amount", "total amount", "bill total", "net payable")
        )
        is_sub_lbl = any(w in lbl for w in ("sub total", "sub-total", "subtotal", "taxable value", "taxable amount", "before tax"))
        is_amt_lbl = lbl == "amount" or key == "amount"
        if is_gross_lbl or is_sub_lbl or is_amt_lbl:
            num, ok = normalize_amount_str(val)
            if ok and num is not None and num > 0:
                _add_amount(num)
                if is_gross_lbl and (gross_total is None or "grand" in lbl or "invoice" in lbl or "bill total" in lbl):
                    gross_total = num
                elif is_sub_lbl and taxable_subtotal is None:
                    taxable_subtotal = num

        if not bank_account and any(w in lbl for w in ("a/c", "account", "ac no", "bank")):
            m_acct = re.search(r"\b\d{9,18}\b", val)
            if m_acct:
                bank_account = m_acct.group(0)

    # Also inspect raw_ocr dates on signature/entry notes & table totals
    for tbl_tot in _extract_table_totals(page_doc):
        _add_amount(tbl_tot)
        if resolved_role == ROLE_PRIMARY_INVOICE and gross_total is None and tbl_tot >= max(candidate_amounts, default=0):
            gross_total = tbl_tot

    if not party_name:
        if resolved_role in (ROLE_INWARD_CHECKLIST, ROLE_DELIVERY_NOTE, ROLE_OTHER_SUPPORTING):
            party_name = signatory_company_name
        else:
            party_name = fallback_company_name or signatory_company_name

    # Avoid picking buyer_gstin from raw text if seller GSTIN is absent
    if not party_gstin and raw:
        for gm in _GSTIN_RE.finditer(raw.upper()):
            g_cand = gm.group(0)
            if g_cand != buyer_gstin:
                party_gstin = g_cand
                break
    if not party_pan and party_gstin and len(party_gstin) >= 12:
        party_pan = party_gstin[2:12]

    if total_amount is None:
        if gross_total is not None:
            total_amount = gross_total
        elif taxable_subtotal is not None:
            total_amount = taxable_subtotal
        elif candidate_amounts:
            total_amount = max(candidate_amounts) if resolved_role == ROLE_PRIMARY_INVOICE else candidate_amounts[0]

    seq_m = _PAGE_SEQ_RE.search(raw) or _PAGE_SEQ_RE.search(str(page_doc.get("document_type") or ""))
    page_seq = (int(seq_m.group(1)), int(seq_m.group(2))) if seq_m else None

    return {
        "role": resolved_role,
        "document_type": str(page_doc.get("document_type") or "Unknown"),
        "party_name": party_name,
        "party_name_norm": _norm_party(party_name),
        "party_gstin": party_gstin,
        "party_pan": party_pan,
        "buyer_name": buyer_name,
        "buyer_gstin": buyer_gstin,
        "invoice_number": invoice_number,
        "purchase_order_number": purchase_order_number,
        "delivery_note_number": delivery_note_number,
        "other_reference": other_reference,
        "date": doc_date,
        "all_dates": sorted(set(all_dates)),
        "total_amount": total_amount,
        "taxable_subtotal": taxable_subtotal,
        "gross_total": gross_total,
        "candidate_amounts": candidate_amounts,
        "bank_account": bank_account,
        "page_sequence": page_seq,
    }


def _parties_conflict(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> bool:
    na, nb = sig_a.get("party_name_norm", ""), sig_b.get("party_name_norm", "")
    names_match = _parties_overlap(na, nb)
    ga, gb = sig_a.get("party_gstin", ""), sig_b.get("party_gstin", "")
    if ga and gb and ga != gb:
        # Allow minor 1-2 char OCR typo in GSTIN when seller name agrees or one page lacks seller name
        if (names_match or not na or not nb) and _edit_distance_le(ga, gb, max_dist=2) <= 2:
            return False
        return True
    if na and nb:
        return not names_match
    return False


def _amounts_match(sig_a: dict[str, Any], sig_b: dict[str, Any], tol: float = 1.0) -> bool:
    cands_a = list(sig_a.get("candidate_amounts") or [])
    cands_b = list(sig_b.get("candidate_amounts") or [])
    for k in ("total_amount", "taxable_subtotal", "gross_total"):
        if sig_a.get(k) is not None:
            cands_a.append(float(sig_a[k]))
        if sig_b.get(k) is not None:
            cands_b.append(float(sig_b[k]))
    if not cands_a or not cands_b:
        return False
    return any(abs(float(x) - float(y)) <= tol for x in cands_a for y in cands_b)


def evaluate_page_pair(
    sig_a: dict[str, Any],
    sig_b: dict[str, Any],
    *,
    is_adjacent: bool = False,
) -> dict[str, Any]:
    """
    Evaluate whether two pages belong to the same accounting transaction.
    Returns {decision: 'auto_group' | 'suggested_group' | 'keep_separate', confidence, reasons, score}.
    """
    ra, rb = sig_a["role"], sig_b["role"]
    inv_a, inv_b = sig_a.get("invoice_number", ""), sig_b.get("invoice_number", "")
    same_party = bool(
        (sig_a.get("party_gstin") and sig_b.get("party_gstin") and (
            sig_a["party_gstin"] == sig_b["party_gstin"]
            or ((not sig_a.get("party_name_norm") or not sig_b.get("party_name_norm")
                 or _parties_overlap(sig_a.get("party_name_norm", ""), sig_b.get("party_name_norm", "")))
                and _edit_distance_le(sig_a["party_gstin"], sig_b["party_gstin"], max_dist=2) <= 2)
        ))
        or (sig_a.get("party_pan") and sig_a["party_pan"] == sig_b.get("party_pan"))
        or _parties_overlap(sig_a.get("party_name_norm", ""), sig_b.get("party_name_norm", ""))
    )

    if _parties_conflict(sig_a, sig_b):
        return {
            "decision": "keep_separate",
            "confidence": "none",
            "score": -100,
            "reasons": ["Conflicting supplier/party name or GSTIN."],
        }

    # Safeguard: Never merge two distinct PRIMARY_INVOICE documents; ONLY merge same-invoice continuation pages
    if ra == ROLE_PRIMARY_INVOICE and rb == ROLE_PRIMARY_INVOICE:
        one_lacks_gross = (sig_a.get("gross_total") is None) != (sig_b.get("gross_total") is None)
        if inv_a and inv_b and inv_a == inv_b and same_party and (one_lacks_gross or is_adjacent):
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": 95,
                "reasons": [f"Multi-page invoice continuation sharing invoice_number ({inv_a}) and seller."],
            }
        return {
            "decision": "keep_separate",
            "confidence": "none",
            "score": -100,
            "reasons": ["Two PRIMARY_INVOICE pages are never automatically merged."],
        }

    # Check PO / DN / Amt before invoice conflict check so 1-char OCR typo with strong corroboration can suggest
    amt_ok = _amounts_match(sig_a, sig_b)
    po_match = bool(
        sig_a.get("purchase_order_number")
        and sig_b.get("purchase_order_number")
        and sig_a["purchase_order_number"] == sig_b["purchase_order_number"]
    )
    dn_match = bool(
        sig_a.get("delivery_note_number")
        and sig_b.get("delivery_note_number")
        and sig_a["delivery_note_number"] == sig_b["delivery_note_number"]
    )
    bank_match = bool(
        sig_a.get("bank_account")
        and sig_b.get("bank_account")
        and sig_a["bank_account"] == sig_b["bank_account"]
    )
    date_overlap = bool(
        set(sig_a.get("all_dates") or ([sig_a["date"]] if sig_a.get("date") else []))
        & set(sig_b.get("all_dates") or ([sig_b["date"]] if sig_b.get("date") else []))
    )

    if inv_a and inv_b and inv_a != inv_b:
        if _is_ocr_confusable_inv_match(inv_a, inv_b) and amt_ok and (date_overlap or same_party or po_match or dn_match or bank_match):
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": 72 + (4 if same_party else 0) + (4 if date_overlap else 0) + (4 if bank_match else 0),
                "reasons": [
                    f"Invoice number matches under OCR lookalike tolerance ({inv_a} ~ {inv_b}) with matching amount and corroborating date/party/reference; confirmation required."
                ],
            }
        if (po_match or dn_match) and same_party and amt_ok and _edit_distance_le(inv_a, inv_b, max_dist=1) <= 1:
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": 65,
                "reasons": [
                    f"Invoice number differs by 1 character ({inv_a} vs {inv_b}) while PO/DN, party, and amount match; confirmation required."
                ],
            }
        return {
            "decision": "keep_separate",
            "confidence": "none",
            "score": -100,
            "reasons": [f"Conflicting invoice numbers ({inv_a} != {inv_b})."],
        }

    # Case 1: Explicit continuation page
    if rb == ROLE_CONTINUATION_PAGE and ra in PRIMARY_ACCOUNTING_ROLES:
        seq_b = sig_b.get("page_sequence")
        if (inv_a and inv_b and inv_a == inv_b) or (seq_b and seq_b[0] > 1 and is_adjacent):
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": 90,
                "reasons": ["Multi-page continuation of primary document."],
            }

    # Case 2: Primary document + Supporting document
    is_primary_plus_support = (ra in PRIMARY_ACCOUNTING_ROLES and rb in SUPPORTING_ROLES) or (
        rb in PRIMARY_ACCOUNTING_ROLES and ra in SUPPORTING_ROLES
    )
    if is_primary_plus_support:
        prim, supp = (sig_a, sig_b) if ra in PRIMARY_ACCOUNTING_ROLES else (sig_b, sig_a)
        inv_match = bool(inv_a and inv_b and inv_a == inv_b)

        # Date sanity: checklist shouldn't predate invoice unless corroborated by another date on checklist
        date_ok = True
        if prim.get("date") and supp.get("date") and supp["role"] == ROLE_INWARD_CHECKLIST:
            supp_dates = supp.get("all_dates") or [supp["date"]]
            date_ok = any(sd >= prim["date"] for sd in supp_dates)

        # Strong evidence: matching invoice_number + (amount or party or adjacent)
        if inv_match and (amt_ok or same_party) and date_ok:
            score = 90 + (5 if amt_ok else 0) + (5 if same_party else 0) + (2 if is_adjacent else 0)
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": score,
                "reasons": [f"Matching invoice_number ({inv_a}) + {'amount' if amt_ok else 'party'} for primary & supporting doc."],
            }
        # Strong invoice_number + amount match with date discrepancy -> suggest for human confirmation
        if inv_match and amt_ok and not date_ok:
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": 60,
                "reasons": [f"Matching invoice_number ({inv_a}) and amount, but checklist date ({supp.get('date')}) precedes invoice date ({prim.get('date')}); confirmation required."],
            }
        if inv_match and date_ok and (date_overlap or is_adjacent):
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": 65 + (4 if date_overlap else 0) + (3 if is_adjacent else 0),
                "reasons": [
                    f"Matching invoice_number ({inv_a}) with corroborating {'date' if date_overlap else 'adjacency'} for primary & supporting doc (amount/party missing on one page); confirmation required."
                ],
            }
        if (po_match or dn_match) and amt_ok and (same_party or bank_match or date_overlap) and date_ok:
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": 85 + (2 if is_adjacent else 0),
                "reasons": ["Matching PO/Delivery Note number, amount, and corroborating party/date."],
            }
        if (po_match or dn_match) and amt_ok and (same_party or bank_match) and not date_ok:
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": 65 + (4 if same_party else 0) + (4 if bank_match else 0),
                "reasons": [
                    f"Matching PO/Delivery Note, amount, and corroborating party/bank, but checklist date ({supp.get('date')}) precedes invoice date ({prim.get('date')}); confirmation required."
                ],
            }

        # Medium evidence: supporting doc with matching amount + date sanity (+ same party / bank / date overlap / adjacent), missing invoice_no -> suggest only
        if amt_ok and date_ok and (same_party or bank_match or date_overlap or is_adjacent) and not (inv_a and inv_b):
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": 55 + (5 if same_party else 0) + (5 if date_overlap else 0) + (4 if bank_match else 0) + (2 if is_adjacent else 0),
                "reasons": ["Supporting document matches amount/date/corroborating signals but lacks matching invoice_number; confirmation required."],
            }

    return {
        "decision": "keep_separate",
        "confidence": "low",
        "score": 0,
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
    idx_by_vid = {a["voucher_id"]: a["idx"] for a in analyzed}

    # Pass 1: Build inverted candidate indices for O(N) average scaling on 600-1,200 page batches
    # without excluding non-adjacent pages or supporting docs with missing references.
    by_ocr_inv: dict[str, list[int]] = {}
    by_po: dict[str, list[int]] = {}
    by_dn: dict[str, list[int]] = {}
    by_amt_bucket: dict[int, list[int]] = {}

    for idx, a in enumerate(analyzed):
        sig = a["signal"]
        if sig.get("invoice_number"):
            by_ocr_inv.setdefault(_ocr_canonical_id(sig["invoice_number"]), []).append(idx)
        if sig.get("purchase_order_number"):
            by_po.setdefault(sig["purchase_order_number"], []).append(idx)
        if sig.get("delivery_note_number"):
            by_dn.setdefault(sig["delivery_note_number"], []).append(idx)
        seen_buckets: set[int] = set()
        for amt_key in ("total_amount", "taxable_subtotal", "gross_total"):
            v = sig.get(amt_key)
            if v is not None:
                b_center = int(round(float(v)))
                seen_buckets.update((b_center - 1, b_center, b_center + 1))
        for v in sig.get("candidate_amounts") or []:
            b_center = int(round(float(v)))
            seen_buckets.update((b_center - 1, b_center, b_center + 1))
        for b_id in seen_buckets:
            by_amt_bucket.setdefault(b_id, []).append(idx)

    # Score candidate (primary, candidate) pairs globally
    n_docs = len(analyzed)
    candidate_edges: list[tuple[int, int, int, int, int, dict[str, Any]]] = []
    for i, base in enumerate(analyzed):
        sig_i = base["signal"]
        if sig_i["role"] not in PRIMARY_ACCOUNTING_ROLES:
            continue

        cand_indices: set[int] = set()
        if sig_i.get("invoice_number"):
            cand_indices.update(by_ocr_inv.get(_ocr_canonical_id(sig_i["invoice_number"]), []))
        if sig_i.get("purchase_order_number"):
            cand_indices.update(by_po.get(sig_i["purchase_order_number"], []))
        if sig_i.get("delivery_note_number"):
            cand_indices.update(by_dn.get(sig_i["delivery_note_number"], []))
        for amt_key in ("total_amount", "taxable_subtotal", "gross_total"):
            v = sig_i.get(amt_key)
            if v is not None:
                cand_indices.update(by_amt_bucket.get(int(round(float(v))), []))
        for v in sig_i.get("candidate_amounts") or []:
            cand_indices.update(by_amt_bucket.get(int(round(float(v))), []))
        # Always include ±3 adjacency window (covers continuation pages & adjacent supporting docs)
        for adj_j in range(max(0, i - 3), min(n_docs, i + 4)):
            cand_indices.add(adj_j)

        for j in sorted(cand_indices):
            if j == i:
                continue
            cand = analyzed[j]
            if j < i and cand["signal"]["role"] in PRIMARY_ACCOUNTING_ROLES:
                continue
            ev = evaluate_page_pair(sig_i, cand["signal"], is_adjacent=(abs(j - i) == 1))
            if ev["decision"] in ("auto_group", "suggested_group"):
                dec_rank = 2 if ev["decision"] == "auto_group" else 1
                score = int(ev.get("score") or 0)
                prox = -abs(j - i)
                candidate_edges.append((dec_rank, score, prox, i, j, ev))

    # Sort highest evidence & closest proximity first
    candidate_edges.sort(key=lambda e: (e[0], e[1], e[2]), reverse=True)

    # Pass 2: One-to-one optimal assignment using union-find for auto-grouped chains
    parent_map: dict[int, int] = {idx: idx for idx in range(len(analyzed))}

    def _find_root(node: int) -> int:
        while parent_map[node] != node:
            parent_map[node] = parent_map[parent_map[node]]
            node = parent_map[node]
        return node

    assigned_support: set[int] = set()
    suggested_support: set[int] = set()
    group_reasons: dict[int, list[str]] = {}
    suggested_groups: list[dict[str, Any]] = []

    for dec_rank, _score, _prox, i, j, ev in candidate_edges:
        base = analyzed[i]
        cand = analyzed[j]
        cand_is_primary = cand["signal"]["role"] in PRIMARY_ACCOUNTING_ROLES

        if dec_rank == 2:
            if cand_is_primary:
                ri, rj = _find_root(i), _find_root(j)
                if ri != rj:
                    parent_map[rj] = ri
                    group_reasons.setdefault(ri, []).extend(ev["reasons"])
            else:
                if j in assigned_support:
                    continue
                ri = _find_root(i)
                parent_map[j] = ri
                assigned_support.add(j)
                group_reasons.setdefault(ri, []).extend(ev["reasons"])
        else:
            # Never suggest a page that is already auto-grouped or already suggested to another invoice
            if j in assigned_support or j in suggested_support or i in assigned_support:
                continue
            suggested_support.add(j)
            base_vid = base["voucher_id"]
            cand_vid = cand["voucher_id"]
            base_keys = _page_keys_for_group(base["group"] or {"pages": []})
            cand_keys = _page_keys_for_group(cand["group"] or {"pages": []})
            ordered_pair = sorted([base_vid, cand_vid], key=lambda vid: idx_by_vid[vid])
            suggested_groups.append({
                "primary_voucher_id": base_vid,
                "supporting_voucher_id": cand_vid,
                "voucher_ids": ordered_pair,
                "expected_page_keys": {base_vid: base_keys, cand_vid: cand_keys},
                "confidence": ev["confidence"],
                "reasons": ev["reasons"],
                "requires_confirmation": True,
            })

    # Pass 3: Collect multi-page groups in exact original scan order
    clusters: dict[int, list[int]] = {}
    for idx in range(len(analyzed)):
        clusters.setdefault(_find_root(idx), []).append(idx)

    auto_merged: list[dict[str, Any]] = []
    consumed: set[str] = set()
    for root_idx in sorted(clusters.keys()):
        member_indices = sorted(clusters[root_idx])
        if len(member_indices) < 2:
            continue
        all_ids = [analyzed[m]["voucher_id"] for m in member_indices]
        consumed.update(all_ids)
        prim_member = next(
            (analyzed[m] for m in member_indices if analyzed[m]["signal"]["role"] in PRIMARY_ACCOUNTING_ROLES),
            analyzed[root_idx],
        )
        reasons = group_reasons.get(root_idx, [])
        if auto_merge:
            merged_grp = merge_vouchers(
                all_ids,
                actor=actor,
                label=f"Auto-grouped ({prim_member['signal']['document_type']})",
                groups_dir=groups_dir,
                upload_dir=upload_dir,
                audit_path=audit_path,
            )
            auto_merged.append({
                "merged_voucher_id": merged_grp["voucher_id"],
                "source_voucher_ids": all_ids,
                "reasons": reasons,
                "page_count": merged_grp["page_count"],
            })
        else:
            auto_merged.append({"source_voucher_ids": all_ids, "reasons": reasons})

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
    continuations = [
        c
        for c in classified
        if c is not primary_entry
        and (
            c["role"] == ROLE_CONTINUATION_PAGE
            or (c["role"] in PRIMARY_ACCOUNTING_ROLES and c["role"] == primary_entry["role"])
        )
    ]
    supporting = [c for c in classified if c is not primary_entry and c not in continuations]

    primary_doc = primary_entry["doc"]
    consolidated_fields = list(copy.deepcopy(primary_doc.get("fields") or []))
    if not consolidated_fields and primary_doc.get("sections"):
        for s in primary_doc["sections"]:
            consolidated_fields.extend(copy.deepcopy(s.get("fields") or []))
    consolidated_tables = list(copy.deepcopy(primary_doc.get("tables") or []))

    # Track whether the first primary page already carries an explicit final total.
    # On multi-page invoices, page 1 often omits Sub-Total/Taxes/Grand Total while the final page has them.
    primary_has_total = any(
        to_snake_case(str(f.get("original_label") or f.get("generated_key") or "")) in {"total_amount", "grand_total"}
        for f in consolidated_fields
    )

    # Append continuation page line items/tables without overwriting primary header
    for cont in continuations:
        consolidated_tables.extend(copy.deepcopy(cont["doc"].get("tables") or []))
        for f in _iter_fields(cont["doc"]):
            fkey = to_snake_case(str(f.get("original_label") or f.get("generated_key") or ""))
            if fkey in {"total_amount", "grand_total"}:
                if primary_has_total:
                    continue
                primary_has_total = True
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
