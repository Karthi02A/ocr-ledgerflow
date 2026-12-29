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
    "prepared by",
    "approved by",
    "cheque no",
    "bank details",
    "material received",
    "deviations",
    "payment due",
    "excise inv",
    "signature",
)


def _split_stacked_cell_kv(cell_text: str) -> Optional[tuple[str, str]]:
    """Split cells containing vertically stacked `Label\\nValue` pairs (common on scanned checklists)."""
    if "\n" not in cell_text:
        return None
    lines = [ln.strip() for ln in cell_text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    first_l = lines[0].lower()
    if any(h in first_l for h in _GRID_LABEL_HINTS):
        return lines[0], " ".join(lines[1:])
    return None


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

        # Pass 1: Extract stacked `Label\nValue` inside individual grid cells first
        stacked_indices: set[int] = set()
        for r_idx, row in enumerate(rows):
            row_has_stacked = False
            for cell in row:
                kv = _split_stacked_cell_kv(str(cell or "").strip())
                if kv:
                    row_has_stacked = True
                    v_clean = kv[1].strip()
                    if v_clean and v_clean != "-":
                        pairs.append((kv[0], v_clean))
            if row_has_stacked:
                stacked_indices.add(r_idx)

        # Pass 2: Pair adjacent horizontal label/value rows (avoiding stacked rows & sibling-label cells)
        i = 0
        while i + 1 < len(rows):
            if i in stacked_indices or (i + 1) in stacked_indices:
                i += 1
                continue
            r_lbl = [str(c or "").strip() for c in rows[i]]
            r_val = [str(c or "").strip() for c in rows[i + 1]]
            lbl_hits = sum(1 for c in r_lbl if any(h in c.lower() for h in _GRID_LABEL_HINTS))
            if lbl_hits >= 2 and len(r_lbl) == len(r_val):
                for l_txt, v_txt in zip(r_lbl, r_val):
                    if not l_txt or not v_txt or v_txt == "-":
                        continue
                    if any(v_txt.lower().startswith(h) for h in _GRID_LABEL_HINTS):
                        continue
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
    return str(
        (page_doc.get("raw_ocr") or {}).get("raw_text")
        or page_doc.get("raw_ocr_text")
        or page_doc.get("raw_text")
        or ""
    )


def _doc_type_text(page_doc: dict[str, Any]) -> str:
    dc = page_doc.get("document_classification")
    dc_type = dc.get("document_type") if isinstance(dc, dict) else ""
    return str(page_doc.get("document_type") or dc_type or "").strip()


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

_OCR_VISUAL_SETS: tuple[frozenset[str], ...] = (
    frozenset({"I", "1", "L", "7"}),
    frozenset({"O", "0", "Q", "D"}),
    frozenset({"S", "5", "8"}),
    frozenset({"B", "8", "3"}),
    frozenset({"Z", "2"}),
    frozenset({"G", "6"}),
)

_OCR_SKELETON_TRANS = str.maketrans({
    "I": "1",
    "L": "1",
    "7": "1",
    "O": "0",
    "Q": "0",
    "D": "0",
    "S": "8",
    "5": "8",
    "B": "8",
    "Z": "2",
    "G": "6",
})


def _ocr_canonical_id(val: str) -> str:
    """Normalize visually confusable OCR characters (e.g. I/1/L, O/0) for secondary comparison."""
    return _norm_id_token(val).translate(_OCR_CONFUSABLE_TRANS)


def _ocr_skeleton_id(val: str) -> str:
    """Normalize wider OCR lookalike classes (e.g. 8/S/B/5, 7/1/I/L) for bucket lookup."""
    return _norm_id_token(val).translate(_OCR_SKELETON_TRANS)


def _chars_ocr_confusable(ca: str, cb: str) -> bool:
    if ca == cb:
        return True
    return any(ca in grp and cb in grp for grp in _OCR_VISUAL_SETS)


def _is_ocr_confusable_inv_match(inv_a: str, inv_b: str) -> bool:
    """
    Return True when two differing IDs represent the same document identifier under visual OCR confusion:
    - Exact match under `_ocr_canonical_id` within edit distance <= 2, OR
    - Equal-length visual substitution (e.g. 8 <-> S in `GRE8/02332/2526` vs `GRES/02332/2526`, or 7 <-> 1)
      with length >= 5 and at most 2 confusable character substitutions (never matching distinct 3-digit numbers).
    """
    if not inv_a or not inv_b or inv_a == inv_b:
        return False
    if _ocr_canonical_id(inv_a) == _ocr_canonical_id(inv_b) and _edit_distance_le(inv_a, inv_b, max_dist=2) <= 2:
        return True
    if len(inv_a) >= 5 and len(inv_a) == len(inv_b):
        diffs = [(ca, cb) for ca, cb in zip(inv_a, inv_b) if ca != cb]
        if 1 <= len(diffs) <= 2 and all(_chars_ocr_confusable(ca, cb) for ca, cb in diffs):
            return True
    return False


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
    dt = _doc_type_text(page_doc).lower()
    dc = page_doc.get("document_classification")
    cls_role = str(dc.get("page_role") or "").strip().upper() if isinstance(dc, dict) else ""
    raw = _raw_text(page_doc).lower()
    fields = _iter_fields(page_doc)
    labels_joined = " ".join(str(f.get("original_label") or "").lower() for f in fields)
    type_vals_joined = " ".join(
        str(f.get("raw_value") or f.get("normalized_value") or "").lower()
        for f in fields
        if any(k in str(f.get("generated_key") or f.get("original_label") or "").lower() for k in ("type", "title", "document"))
    )
    table_names = " ".join(str((t or {}).get("table_name") or (t or {}).get("title") or "").lower() for t in (page_doc.get("tables") or []))
    combined = f"{dt} {labels_joined} {type_vals_joined} {table_names} {raw}"

    # Check explicit continuation page cues (e.g. Page 2 of 2 without its own invoice header)
    m = _PAGE_SEQ_RE.search(raw) or _PAGE_SEQ_RE.search(dt)
    if m and int(m.group(1)) > 1:
        has_own_header = any(k in dt for k in ("inward", "delivery note", "purchase order", "payment", "receipt"))
        if not has_own_header:
            return ROLE_CONTINUATION_PAGE
    if "continuation" in dt or "contd" in dt or "continued from page" in raw:
        return ROLE_CONTINUATION_PAGE

    if "material inward" in combined or "inward check" in combined or "purchase entry date" in labels_joined or cls_role == ROLE_INWARD_CHECKLIST:
        return ROLE_INWARD_CHECKLIST
    if (
        ("delivery note" in dt or "delivery challan" in dt or "delivery challan" in raw or "delivery note" in raw)
        and "invoice" not in dt
        and "tax invoice" not in type_vals_joined
    ):
        return ROLE_DELIVERY_NOTE
    if "purchase order" in dt or ("purchase order" in raw and "tax invoice" not in dt and "invoice" not in dt):
        return ROLE_PURCHASE_ORDER
    if "payment voucher" in dt or ("payment" in dt and "voucher" in dt) or "paid to" in labels_joined:
        return ROLE_PAYMENT_VOUCHER
    if "receipt voucher" in dt or ("receipt" in dt and "voucher" in dt) or "received from" in labels_joined:
        return ROLE_RECEIPT_VOUCHER
    if (
        "invoice" in dt
        or "tax invoice" in raw
        or "tax invoice" in type_vals_joined
        or "bill of supply" in combined
        or any(w in labels_joined for w in ("invoice no", "inv no", "inv #", "invoice date", "invoice type"))
        or cls_role == ROLE_PRIMARY_INVOICE
    ):
        return ROLE_PRIMARY_INVOICE
    if any(w in combined for w in ("supporting", "declaration", "annexure", "certificate", "eway", "e-way")):
        return ROLE_OTHER_SUPPORTING
    return ROLE_UNKNOWN


_STAMP_PARTY_RE = re.compile(r"\[(?:rubber\s*)?stamp\s*:\s*([^\]]+)\]", re.I)
_PAYMENT_INSTRUMENT_RE = re.compile(
    r"(?i)(?:cheque|chq|utr|rtgs|neft|imps)\s*(?:no\.?|number|#|:|-)?\s*([A-Z0-9]{4,22})"
)


def _looks_like_invoice_id_token(val: str) -> bool:
    """Return True when a string (e.g. misplaced inside Purchase Entry Date) has an invoice-reference shape."""
    s = (val or "").strip()
    if not s or len(s) < 3 or len(s) > 36:
        return False
    if normalize_date_str(s)[1]:
        return False
    cleaned = re.sub(
        r"(?i)\b(received|not received|not rec|rec|original|duplicate|triplicate|quadruplicate|extra|copy|nil|yes|no|credit|cash)\b",
        "",
        s,
    ).strip(" /.-")
    if not cleaned or not any(ch.isdigit() for ch in cleaned):
        return False
    if ("/" in cleaned or "-" in cleaned) and any(ch.isalpha() for ch in cleaned):
        return True
    tok = _norm_id_token(cleaned)
    return len(tok) >= 5 and any(ch.isalpha() for ch in tok) and any(ch.isdigit() for ch in tok)


def _extract_po_core_tokens(po_raw: str) -> list[str]:
    """Extract numeric/alphanumeric core tokens (e.g. `064` from `INST-064` or `064/Maint Connection`) ignoring dates."""
    if not po_raw:
        return []
    base = re.sub(r"/\s*\d{1,2}[./-]\d{1,2}[./-]\d{2,4}.*$", "", po_raw).strip()
    tokens: list[str] = []
    for part in re.split(r"[/\-\s,]+", base.upper()):
        part = re.sub(r"[^A-Z0-9]", "", part)
        if len(part) >= 3 and any(c.isdigit() for c in part) and part not in ("2024", "2025", "2026", "2027"):
            tokens.append(part)
    return list(dict.fromkeys(tokens))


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
    candidate_invoice_ids: list[str] = []
    purchase_order_number = ""
    po_core_tokens: list[str] = []
    delivery_note_number = ""
    other_reference = ""
    payment_refs: list[str] = []
    doc_date = ""
    prev_date_lbl = ""
    all_dates: list[str] = []
    po_dates: list[str] = []
    taxable_subtotal: Optional[float] = None
    gross_total: Optional[float] = None
    total_amount: Optional[float] = None
    candidate_amounts: list[float] = []
    bank_account = ""

    def _add_amount(num: float) -> None:
        if num > 0 and all(abs(num - ex) > 0.01 for ex in candidate_amounts):
            candidate_amounts.append(num)

    def _add_candidate_inv(tok: str) -> None:
        t = _norm_id_token(tok)
        if t and t not in ("NIL", "NONE", "NA") and t not in candidate_invoice_ids:
            candidate_invoice_ids.append(t)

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
        is_buyer_ctx = (
            any(b in sec for b in ("buyer", "billed to", "shipped to", "consignee", "recipient", "billing"))
            or any(b in lbl for b in ("buyer", "billed to", "shipped to", "consignee"))
            or (
                any(b in lbl for b in ("receiver", "customer"))
                and any(w in lbl for w in ("signature", "seal", "stamp"))
            )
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

        if not signatory_company_name and ("signatory" in lbl or "signature" in lbl or key == "for" or key.startswith("for_")):
            stamp_m = _STAMP_PARTY_RE.search(val)
            cand_sig = ""
            if not is_buyer_ctx and stamp_m:
                stamp_txt = stamp_m.group(1).strip()
                stamp_head = stamp_txt.split(",")[0].strip()
                if stamp_head and stamp_head.lower() not in ("present", "stamp present", "rubber stamp present"):
                    cand_sig = stamp_head
            if not cand_sig and not is_buyer_ctx:
                cleaned_sig = re.sub(r"\[[^\]]*\]", "", val).strip()
                m_for = re.match(r"^for\s+(.+)$", cleaned_sig, re.I)
                cand_sig = m_for.group(1).strip() if m_for else (cleaned_sig if (key == "for" or key.startswith("for_")) else "")
            if cand_sig and cand_sig.lower() not in ("signature", "stamp", "authorised signatory", "authorized signatory", "present"):
                if not (buyer_name and _parties_overlap(_norm_party(cand_sig), _norm_party(buyer_name))):
                    signatory_company_name = cand_sig

        # Strict separation of identifier types
        is_inv_lbl = (
            any(w in lbl for w in ("invoice no", "invoice number", "inv no", "commercial inv", "bill no"))
            or (lbl in ("#", "no", "no.") and any(w in sec for w in ("invoice", "bill", "header", "metadata")))
        )
        is_po_lbl = any(w in lbl for w in ("order no", "po no", "p.o. no", "p.o no", "purchase order", "cust po"))
        is_dn_lbl = any(w in lbl for w in ("delivery note", "challan no"))
        is_ref_lbl = any(w in lbl for w in ("reference", "ref no", "utr", "cheque no", "payment"))
        if is_inv_lbl:
            cleaned_inv = re.sub(
                r"(?i)\b(received|not received|not rec|rec|original|duplicate|triplicate|quadruplicate|extra|copy|nil|yes|no)\b",
                "",
                val,
            ).strip(" /.-")
            if cleaned_inv:
                inv_tok = _norm_id_token(cleaned_inv.split()[0] if " " in cleaned_inv and "/" not in cleaned_inv else cleaned_inv)
                if inv_tok and inv_tok not in ("NIL", "NONE", "NA"):
                    _add_candidate_inv(inv_tok)
                    if not invoice_number:
                        invoice_number = inv_tok
        elif is_po_lbl:
            po_tok = _norm_id_token(val.split("/")[0] if re.search(r"/\s*\d{2}\.\d{2}\.\d{2,4}", val) else val)
            if po_tok and po_tok != "NIL":
                if not purchase_order_number:
                    purchase_order_number = po_tok
                for pt in _extract_po_core_tokens(val):
                    if pt not in po_core_tokens:
                        po_core_tokens.append(pt)
            dm_po = re.search(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b", val)
            if dm_po:
                iso_po, ok_po = normalize_date_str(dm_po.group(0))
                if ok_po and iso_po:
                    po_dates.append(iso_po)
                    all_dates.append(iso_po)
        elif not delivery_note_number and is_dn_lbl:
            dn_tok = _norm_id_token(val)
            if dn_tok and dn_tok != "NIL":
                delivery_note_number = dn_tok
        elif is_ref_lbl:
            for pm in _PAYMENT_INSTRUMENT_RE.finditer(val):
                ptok = _norm_id_token(pm.group(1))
                if len(ptok) >= 4 and ptok not in payment_refs:
                    payment_refs.append(ptok)
            if not other_reference and any(w in lbl for w in ("reference", "ref no", "utr", "cheque no")):
                ref_tok = _norm_id_token(val)
                if ref_tok and ref_tok not in ("NIL", "CREDIT", "CASH"):
                    other_reference = ref_tok
                    if any(ch.isdigit() for ch in ref_tok) and len(ref_tok) >= 4 and ref_tok not in payment_refs:
                        payment_refs.append(ref_tok)

        if any(w in lbl for w in ("date", "dated")) and "due" not in lbl:
            # Handle composite values like '04/08/25' or mis-filled invoice numbers in Purchase Entry Date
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
                elif not doc_date and not is_ack:
                    doc_date = iso
                    prev_date_lbl = lbl
            elif not (is_inv_lbl or is_po_lbl or is_dn_lbl or is_ref_lbl) and resolved_role in SUPPORTING_ROLES and _looks_like_invoice_id_token(val):
                cleaned_mis = re.sub(
                    r"(?i)\b(received|not received|not rec|rec|original|duplicate|triplicate|nil)\b",
                    "",
                    val,
                ).strip(" /.-")
                if cleaned_mis:
                    _add_candidate_inv(cleaned_mis)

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

    # Promote misplaced invoice candidate on checklist only if primary invoice slot stayed blank
    if not invoice_number and candidate_invoice_ids:
        invoice_number = candidate_invoice_ids[0]

    # Also inspect table totals & multi-scalar amount inference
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

    # Infer taxable_subtotal & gross_total cleanly when supporting checklist lists multiple `Amount` boxes
    if taxable_subtotal is None and len(candidate_amounts) >= 2:
        hi = max(candidate_amounts)
        lo_cands = [x for x in candidate_amounts if 0.5 * hi <= x < hi - 1.0]
        if gross_total is None:
            gross_total = hi
        if lo_cands and taxable_subtotal is None:
            taxable_subtotal = max(lo_cands)

    seq_m = _PAGE_SEQ_RE.search(raw) or _PAGE_SEQ_RE.search(_doc_type_text(page_doc))
    page_seq = (int(seq_m.group(1)), int(seq_m.group(2))) if seq_m else None

    return {
        "role": resolved_role,
        "document_type": _doc_type_text(page_doc) or "Unknown",
        "party_name": party_name,
        "party_name_norm": _norm_party(party_name),
        "party_gstin": party_gstin,
        "party_pan": party_pan,
        "buyer_name": buyer_name,
        "buyer_gstin": buyer_gstin,
        "invoice_number": invoice_number,
        "candidate_invoice_ids": candidate_invoice_ids,
        "purchase_order_number": purchase_order_number,
        "po_core_tokens": po_core_tokens,
        "delivery_note_number": delivery_note_number,
        "other_reference": other_reference,
        "payment_refs": payment_refs,
        "date": doc_date,
        "all_dates": sorted(set(all_dates)),
        "po_dates": sorted(set(po_dates)),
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
    taxable_and_gross_match = bool(
        sig_a.get("taxable_subtotal") is not None
        and sig_b.get("taxable_subtotal") is not None
        and sig_a.get("gross_total") is not None
        and sig_b.get("gross_total") is not None
        and abs(float(sig_a["taxable_subtotal"]) - float(sig_b["taxable_subtotal"])) <= 1.0
        and abs(float(sig_a["gross_total"]) - float(sig_b["gross_total"])) <= 1.0
    )
    po_match = bool(
        sig_a.get("purchase_order_number")
        and sig_b.get("purchase_order_number")
        and sig_a["purchase_order_number"] == sig_b["purchase_order_number"]
    )
    po_core_match = bool(
        set(sig_a.get("po_core_tokens") or []) & set(sig_b.get("po_core_tokens") or [])
    )
    dn_match = bool(
        sig_a.get("delivery_note_number")
        and sig_b.get("delivery_note_number")
        and sig_a["delivery_note_number"] == sig_b["delivery_note_number"]
    )
    payment_ref_match = bool(
        set(sig_a.get("payment_refs") or []) & set(sig_b.get("payment_refs") or [])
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
    po_date_overlap = bool(
        set(sig_a.get("po_dates") or []) & set(sig_b.get("all_dates") or [])
    ) or bool(
        set(sig_b.get("po_dates") or []) & set(sig_a.get("all_dates") or [])
    )

    if inv_a and inv_b and inv_a != inv_b:
        if _is_ocr_confusable_inv_match(inv_a, inv_b) and amt_ok and (
            date_overlap or same_party or po_match or dn_match or bank_match or payment_ref_match
        ):
            # High-confidence visual OCR lookalike on long IDs (e.g. GRES/02332/2526 ~ GRE8/02332/2526)
            # corroborated by multiple independent anchors (`po_match + bank_match`) auto-groups safely.
            supp_date_ok = True
            if ra in PRIMARY_ACCOUNTING_ROLES and rb == ROLE_INWARD_CHECKLIST and sig_a.get("date") and sig_b.get("date"):
                supp_date_ok = any(sd >= sig_a["date"] for sd in (sig_b.get("all_dates") or [sig_b["date"]]))
            elif rb in PRIMARY_ACCOUNTING_ROLES and ra == ROLE_INWARD_CHECKLIST and sig_b.get("date") and sig_a.get("date"):
                supp_date_ok = any(sd >= sig_b["date"] for sd in (sig_a.get("all_dates") or [sig_a["date"]]))

            if (
                len(inv_a) >= 10
                and (po_match or dn_match or payment_ref_match)
                and bank_match
                and (supp_date_ok or po_date_overlap)
            ):
                return {
                    "decision": "auto_group",
                    "confidence": "high",
                    "score": 90 + (4 if same_party else 0) + (2 if is_adjacent else 0),
                    "reasons": [
                        f"Invoice number matches under visual OCR lookalike ({inv_a} ~ {inv_b}) corroborated by PO/DN, Bank Account, and Amount."
                    ],
                }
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

        # Strong evidence: matching invoice_number + (amount or party or payment_ref)
        if inv_match and (amt_ok or same_party or payment_ref_match) and date_ok:
            score = 90 + (5 if amt_ok else 0) + (5 if same_party else 0) + (3 if payment_ref_match else 0) + (2 if is_adjacent else 0)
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
        if (po_match or dn_match or payment_ref_match) and amt_ok and (same_party or bank_match or date_overlap) and date_ok:
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": 85 + (3 if taxable_and_gross_match else 0) + (2 if is_adjacent else 0),
                "reasons": ["Matching PO/Delivery Note/Payment reference, amount, and corroborating party/bank/date."],
            }
        if same_party and bank_match and amt_ok and date_ok and is_adjacent and not (inv_a and inv_b):
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": 83 + (4 if taxable_and_gross_match else 0) + (3 if po_core_match else 0),
                "reasons": ["Matching supplier identity, bank account, amount profile, date order, and scan adjacency."],
            }
        if same_party and taxable_and_gross_match and date_ok and is_adjacent and not (inv_a and inv_b):
            return {
                "decision": "auto_group",
                "confidence": "high",
                "score": 78 + (4 if bank_match else 0) + (3 if po_core_match else 0),
                "requires_margin_check": True,
                "reasons": ["Matching supplier identity, taxable subtotal + gross total, date order, and scan adjacency."],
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
        if amt_ok and date_ok and (same_party or bank_match or payment_ref_match or po_core_match or date_overlap or is_adjacent) and not (inv_a and inv_b):
            return {
                "decision": "suggested_group",
                "confidence": "medium",
                "score": (
                    55
                    + (8 if taxable_and_gross_match else 0)
                    + (5 if same_party else 0)
                    + (5 if date_overlap else 0)
                    + (4 if bank_match else 0)
                    + (4 if payment_ref_match else 0)
                    + (3 if po_core_match else 0)
                    + (2 if is_adjacent else 0)
                ),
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
    by_skel_inv: dict[str, list[int]] = {}
    by_po: dict[str, list[int]] = {}
    by_po_core: dict[str, list[int]] = {}
    by_dn: dict[str, list[int]] = {}
    by_pay_ref: dict[str, list[int]] = {}
    by_bank: dict[str, list[int]] = {}
    by_amt_bucket: dict[int, list[int]] = {}

    for idx, a in enumerate(analyzed):
        sig = a["signal"]
        if sig.get("invoice_number"):
            inv_val = sig["invoice_number"]
            by_ocr_inv.setdefault(_ocr_canonical_id(inv_val), []).append(idx)
            if len(inv_val) >= 5:
                by_skel_inv.setdefault(_ocr_skeleton_id(inv_val), []).append(idx)
        if sig.get("purchase_order_number"):
            by_po.setdefault(sig["purchase_order_number"], []).append(idx)
        for pt in sig.get("po_core_tokens") or []:
            by_po_core.setdefault(pt, []).append(idx)
        if sig.get("delivery_note_number"):
            by_dn.setdefault(sig["delivery_note_number"], []).append(idx)
        for pr in sig.get("payment_refs") or []:
            by_pay_ref.setdefault(pr, []).append(idx)
        if sig.get("bank_account"):
            by_bank.setdefault(sig["bank_account"], []).append(idx)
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
            inv_val = sig_i["invoice_number"]
            cand_indices.update(by_ocr_inv.get(_ocr_canonical_id(inv_val), []))
            if len(inv_val) >= 5:
                cand_indices.update(by_skel_inv.get(_ocr_skeleton_id(inv_val), []))
        if sig_i.get("purchase_order_number"):
            cand_indices.update(by_po.get(sig_i["purchase_order_number"], []))
        for pt in sig_i.get("po_core_tokens") or []:
            c_po = by_po_core.get(pt, [])
            if len(c_po) <= 25:
                cand_indices.update(c_po)
        if sig_i.get("delivery_note_number"):
            cand_indices.update(by_dn.get(sig_i["delivery_note_number"], []))
        for pr in sig_i.get("payment_refs") or []:
            cand_indices.update(by_pay_ref.get(pr, []))
        if sig_i.get("bank_account"):
            cand_indices.update(by_bank.get(sig_i["bank_account"], []))
        for amt_key in ("total_amount", "taxable_subtotal", "gross_total"):
            v = sig_i.get(amt_key)
            if v is not None:
                c_amt = by_amt_bucket.get(int(round(float(v))), [])
                if len(c_amt) <= 25:
                    cand_indices.update(c_amt)
        for v in sig_i.get("candidate_amounts") or []:
            c_amt = by_amt_bucket.get(int(round(float(v))), [])
            if len(c_amt) <= 25:
                cand_indices.update(c_amt)
        # Always include ±5 adjacency window (covers continuation pages & adjacent supporting docs even in dense recurring batches)
        for adj_j in range(max(0, i - 5), min(n_docs, i + 6)):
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

    # Ambiguity / Margin Gate (>= 15-point margin over runner-up required when pairing lacks explicit ID)
    best_by_support: dict[int, list[tuple[int, int, int]]] = {}
    best_by_primary: dict[int, list[tuple[int, int, int]]] = {}
    for dec_rank, score, prox, i, j, ev in candidate_edges:
        if analyzed[j]["signal"]["role"] not in PRIMARY_ACCOUNTING_ROLES:
            best_by_support.setdefault(j, []).append((score, prox, i))
            best_by_primary.setdefault(i, []).append((score, prox, j))

    filtered_edges: list[tuple[int, int, int, int, int, dict[str, Any]]] = []
    for dec_rank, score, prox, i, j, ev in candidate_edges:
        if dec_rank == 2 and ev.get("requires_margin_check"):
            comp_supp = sorted([s for s, _p, pi in best_by_support.get(j, []) if pi != i], reverse=True)
            comp_prim = sorted([s for s, _p, pj in best_by_primary.get(i, []) if pj != j], reverse=True)
            top_comp = max(comp_supp[0] if comp_supp else -100, comp_prim[0] if comp_prim else -100)
            if top_comp >= score - 14:
                dec_rank = 1
                ev = {
                    **ev,
                    "decision": "suggested_group",
                    "confidence": "medium",
                    "reasons": list(ev.get("reasons") or []) + [
                        "Competes closely with another same-supplier recurring invoice in batch; confirmation required."
                    ],
                }
        filtered_edges.append((dec_rank, score, prox, i, j, ev))

    # Sort highest evidence & closest proximity first
    candidate_edges = sorted(filtered_edges, key=lambda e: (e[0], e[1], e[2]), reverse=True)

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
    non_supporting = [c for c in classified if c["role"] not in SUPPORTING_ROLES]
    primary_entry = primaries[0] if primaries else (non_supporting[0] if non_supporting else classified[0])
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
        "document_type": _doc_type_text(primary_doc) or "Unknown",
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
