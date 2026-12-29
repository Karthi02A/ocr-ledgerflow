"""
Stage 4: Duplicate Protection and Idempotency for TallyPrime 7.1 POC.

NOTE: This JSON file-backed store with file locking is suitable ONLY for a
single-machine POC. Distributed production workers must use a transactional
database (e.g., PostgreSQL or SQLite WAL with row-level/advisory locks).
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from html import escape
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator
import xml.etree.ElementTree as ET

from tally_client import element_to_dict, post_tally_xml

DEFAULT_STORE_PATH = Path(__file__).resolve().parent / "output" / "idempotency_store.json"
_THREAD_LOCK = threading.Lock()

# Valid lifecycle states
STATE_PENDING = "PENDING"
STATE_COMMITTED = "COMMITTED"
STATE_UNCERTAIN_TIMEOUT = "UNCERTAIN_TIMEOUT"
STATE_FAILED = "FAILED"
STATE_AMBIGUOUS = "AMBIGUOUS"


def _normalize_entries(ledger_entries: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Return sorted canonical tuples: (ledger_name_lower, is_deemed_positive, amount_2dp)."""
    norm = []
    for e in ledger_entries:
        name = str(e.get("ledger_name", "")).strip()
        deemed = "Yes" if str(e.get("is_deemed_positive", "Yes")).strip().lower() == "yes" else "No"
        amt = f"{float(e.get('amount', 0.0)):.2f}"
        norm.append((name.lower(), deemed, amt))
    norm.sort()
    return norm


def compute_voucher_uid(
    company_name: str,
    source_doc_id: str,
    date: str,
    voucher_type: str,
    ledger_entries: list[dict[str, Any]],
    reference: str = "",
) -> str:
    """Generate deterministic VOCR-<12hex> idempotency key."""
    canonical = {
        "company": company_name.strip().lower(),
        "source_doc_id": source_doc_id.strip(),
        "date": date.replace("-", "").strip(),
        "voucher_type": voucher_type.strip().lower(),
        "entries": _normalize_entries(ledger_entries),
        "reference": reference.strip(),
    }
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()[:12].upper()
    return f"VOCR-{digest}"


def build_voucher_xml_with_marker(
    *,
    company_name: str,
    date: str,
    voucher_type: str,
    party_ledger: str,
    narration: str,
    ledger_entries: list[dict[str, Any]],
    voucher_uid: str,
    reference: str = "",
    use_reference_field: bool = True,
    objview: str = "",
    inventory_entries: Optional[list[dict[str, Any]]] = None,
) -> str:
    """
    Build TallyPrime Create XML preserving original narration.
    Places marker in <REFERENCE> by default; appends to <NARRATION> only if use_reference_field=False.
    When inventory_entries is provided for Purchase/Sales/Debit/Credit Note, emits Invoice Voucher View
    with ALLINVENTORYENTRIES.LIST so product details appear in Tally's Day Book.
    """
    ref_val = f"{reference.strip()} | {voucher_uid}".strip(" |") if reference.strip() else voucher_uid
    final_ref = ref_val if use_reference_field else reference.strip()
    final_narration = narration.strip() if use_reference_field else f"{narration.strip()} [ID:{voucher_uid}]".strip()

    clean_inv_entries = [ie for ie in (inventory_entries or []) if isinstance(ie, dict) and str(ie.get("stock_item_name") or "").strip()]
    v_low = voucher_type.strip().lower()
    is_invoice_vtype = v_low in ("purchase", "sales", "debit note", "credit note")
    use_item_invoice_view = bool(clean_inv_entries) and is_invoice_vtype
    has_ledger_descriptions = any(
        bool([str(d).strip() for d in (e.get("descriptions") or e.get("user_descriptions") or []) if str(d or "").strip()])
        for e in ledger_entries
        if not e.get("is_party_ledger")
    )
    use_accounting_invoice_view = (not use_item_invoice_view) and has_ledger_descriptions and is_invoice_vtype
    use_invoice_view = use_item_invoice_view or use_accounting_invoice_view
    is_purchase_side = v_low in ("purchase", "debit note")

    inv_covered_remaining: dict[str, float] = {}
    inv_xml_blocks: list[str] = []
    if use_invoice_view:
        objview = "Invoice Voucher View"
    if use_item_invoice_view:
        deemed_inv = "Yes" if is_purchase_side else "No"
        for ie in clean_inv_entries:
            sname = escape(str(ie["stock_item_name"]).strip())
            lname = str(ie.get("ledger_name") or "").strip()
            amt_abs = abs(float(ie.get("amount") or 0.0))
            if lname and amt_abs > 0.0:
                lkey = lname.lower()
                inv_covered_remaining[lkey] = inv_covered_remaining.get(lkey, 0.0) + amt_abs
            signed_amt = -amt_abs if is_purchase_side else amt_abs
            qty_val = float(ie.get("quantity") or 1.0)
            unit_str = str(ie.get("unit") or "").strip()
            qty_txt = f"{qty_val:g} {unit_str}".strip() if unit_str else f"{qty_val:g}"
            rate_val = float(ie.get("rate") or (amt_abs / qty_val if qty_val else amt_abs))
            rate_txt = f"{rate_val:.2f}/{unit_str}" if unit_str else f"{rate_val:.2f}"
            acc_alloc = ""
            if lname:
                acc_alloc = f"""
              <ACCOUNTINGALLOCATIONS.LIST>
                <LEDGERNAME>{escape(lname)}</LEDGERNAME>
                <ISDEEMEDPOSITIVE>{deemed_inv}</ISDEEMEDPOSITIVE>
                <AMOUNT>{signed_amt:.2f}</AMOUNT>
              </ACCOUNTINGALLOCATIONS.LIST>"""
            inv_xml_blocks.append(
                f"""            <ALLINVENTORYENTRIES.LIST>
              <STOCKITEMNAME>{sname}</STOCKITEMNAME>
              <ISDEEMEDPOSITIVE>{deemed_inv}</ISDEEMEDPOSITIVE>
              <RATE>{escape(rate_txt)}</RATE>
              <AMOUNT>{signed_amt:.2f}</AMOUNT>
              <ACTUALQTY>{escape(qty_txt)}</ACTUALQTY>
              <BILLEDQTY>{escape(qty_txt)}</BILLEDQTY>
              <BATCHALLOCATIONS.LIST>
                <GODOWNNAME>Main Location</GODOWNNAME>
                <BATCHNAME>Primary Batch</BATCHNAME>
                <AMOUNT>{signed_amt:.2f}</AMOUNT>
                <ACTUALQTY>{escape(qty_txt)}</ACTUALQTY>
                <BILLEDQTY>{escape(qty_txt)}</BILLEDQTY>
              </BATCHALLOCATIONS.LIST>{acc_alloc}
            </ALLINVENTORYENTRIES.LIST>"""
            )

    entries_xml = []
    clean_ref_bill = reference.strip()
    is_bill_wise_vtype = v_low in ("purchase", "sales", "debit note", "credit note")
    ordered_entries = (
        sorted(ledger_entries, key=lambda item: (0 if item.get("is_party_ledger") else 1))
        if use_invoice_view
        else ledger_entries
    )
    ledger_list_tag = "LEDGERENTRIES.LIST" if use_invoice_view else "ALLLEDGERENTRIES.LIST"
    for e in ordered_entries:
        raw_lname = str(e["ledger_name"]).strip()
        amt = float(e["amount"])
        # In Item Invoice Voucher View, subtract inventory-allocated amounts per ledger while retaining any non-inventory residual (e.g. mixed service+stock lines).
        if use_item_invoice_view and not e.get("is_party_ledger"):
            e_role = str(e.get("role") or "").lower()
            lkey = raw_lname.lower()
            rem_inv = inv_covered_remaining.get(lkey, 0.0)
            if e_role in ("", "expense_or_purchase", "income_or_sales") and rem_inv > 0.0:
                abs_row = abs(amt)
                deduct = min(abs_row, rem_inv)
                inv_covered_remaining[lkey] = max(0.0, rem_inv - deduct)
                residual_abs = round(abs_row - deduct, 2)
                if residual_abs <= 0.005:
                    continue
                amt = -residual_abs if amt < 0 else residual_abs
        lname = escape(raw_lname)
        if use_invoice_view and not e.get("is_party_ledger"):
            # In Invoice Voucher View, non-party lines share the item section's deemed direction so
            # negative round-off / discounts (credit on Purchase, debit on Sales) display with '-' cleanly.
            deemed = "Yes" if is_purchase_side else "No"
        else:
            deemed = "Yes" if str(e["is_deemed_positive"]).lower() == "yes" else "No"
        party_line = "\n              <ISPARTYLEDGER>Yes</ISPARTYLEDGER>" if e.get("is_party_ledger") else ""
        bill_alloc_xml = ""
        if e.get("is_party_ledger") and clean_ref_bill and is_bill_wise_vtype:
            bill_alloc_xml = (
                f"\n              <BILLALLOCATIONS.LIST>"
                f"\n                <NAME>{escape(clean_ref_bill)}</NAME>"
                f"\n                <BILLTYPE>New Ref</BILLTYPE>"
                f"\n                <AMOUNT>{amt:.2f}</AMOUNT>"
                f"\n              </BILLALLOCATIONS.LIST>"
            )
        desc_xml = ""
        raw_descs = e.get("descriptions") or e.get("user_descriptions") or []
        clean_descs = [str(d).strip() for d in raw_descs if str(d or "").strip()]
        if clean_descs:
            desc_lines_xml = "\n".join(
                f"                <BASICUSERDESCRIPTION>{escape(d_txt)}</BASICUSERDESCRIPTION>"
                for d_txt in clean_descs
            )
            desc_xml = (
                f"\n              <BASICUSERDESCRIPTION.LIST TYPE=\"String\">"
                f"\n{desc_lines_xml}"
                f"\n              </BASICUSERDESCRIPTION.LIST>"
            )
        entries_xml.append(
            f"""            <{ledger_list_tag}>
              <LEDGERNAME>{lname}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>{party_line}
              <AMOUNT>{amt:.2f}</AMOUNT>{bill_alloc_xml}{desc_xml}
            </{ledger_list_tag}>"""
        )

    party_tag = f"\n            <PARTYLEDGERNAME>{escape(party_ledger.strip())}</PARTYLEDGERNAME>" if party_ledger.strip() else ""
    ref_tag = f"\n            <REFERENCE>{escape(final_ref)}</REFERENCE>" if final_ref else ""
    isinvoice_tag = "\n            <ISINVOICE>Yes</ISINVOICE>" if use_invoice_view else ""
    objview_attr = f' OBJVIEW="{escape(objview.strip())}"' if objview.strip() else ""
    inv_section = ("\n" + "\n".join(inv_xml_blocks)) if inv_xml_blocks else ""
    return f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>{escape(company_name)}</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER VCHTYPE="{escape(voucher_type)}" ACTION="Create"{objview_attr}>
            <DATE>{escape(date)}</DATE>
            <VOUCHERTYPENAME>{escape(voucher_type)}</VOUCHERTYPENAME>{party_tag}{ref_tag}{isinvoice_tag}
            <NARRATION>{escape(final_narration)}</NARRATION>
{chr(10).join(entries_xml)}{inv_section}
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""


@contextmanager
def _store_file_lock(store_path: Path) -> Iterator[None]:
    """Cross-thread + OS-level file lock for single-machine POC safety."""
    store_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = store_path.with_suffix(".json.lock")
    with _THREAD_LOCK:
        with open(lock_path, "a+b") as lf:
            if os.name == "nt":
                import msvcrt
                lf.seek(0)
                if lf.tell() == 0 and lock_path.stat().st_size == 0:
                    lf.write(b"0")
                    lf.flush()
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _read_store(store_path: Path) -> dict[str, Any]:
    if not store_path.exists():
        return {"vouchers": {}}
    text = store_path.read_text(encoding="utf-8").strip()
    return json.loads(text) if text else {"vouchers": {}}


def _write_store(store_path: Path, data: dict[str, Any]) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _extract_cmpinfo_voucher_count(root: Any) -> int:
    el = root.find("./BODY/DESC/CMPINFO/VOUCHER")
    if el is not None and el.text and el.text.strip().isdigit():
        return int(el.text.strip())
    return 0


def query_daybook_vouchers(
    company_name: str,
    date: str,
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
    voucher_type: Optional[str] = None,
) -> dict[str, Any]:
    """
    Read-only server-side date-filtered Voucher Collection export.
    Uses TDL <FILTERS> ($Date = $$Date:"YYYYMMDD") + <FETCH>ALLLEDGERENTRIES.*</FETCH>.
    Parses strictly ./BODY/DATA/COLLECTION/VOUCHER so <CMPINFO><VOUCHER> is ignored.
    When live Tally reports existing vouchers in <CMPINFO><VOUCHER> (>0) yet returns an
    empty Collection (which TallyPrime does for Item Invoices / alternate period views),
    falls back to a date-bounded Voucher Register export for `voucher_type`.
    """
    target_date = date.replace("-", "").strip()
    if len(target_date) != 8 or not target_date.isdigit():
        return {"ok": False, "error": f"Invalid date format '{date}'; expected YYYYMMDD.", "vouchers": []}

    xml_req = f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>Filtered Vouchers By Date</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVCURRENTCOMPANY>{escape(company_name)}</SVCURRENTCOMPANY>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="Filtered Vouchers By Date" ISMODIFY="No" ISFIXED="No" ISINITIALIZE="Yes" ISOPTION="No" ISINTERNAL="No">
            <TYPE>Voucher</TYPE>
            <NATIVEMETHOD>*</NATIVEMETHOD>
            <FETCH>ALLLEDGERENTRIES.*</FETCH>
            <FILTERS>DateFilter</FILTERS>
          </COLLECTION>
          <SYSTEM TYPE="Formulae" NAME="DateFilter">$Date = $$Date:"{target_date}"</SYSTEM>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""
    res = post_fn(xml_req)
    if not res.get("ok") or res.get("root") is None:
        return {"ok": False, "error": res.get("error") or "Voucher export query failed", "vouchers": []}

    collection_el = res["root"].find("./BODY/DATA/COLLECTION")
    if collection_el is None:
        return {"ok": False, "error": "Malformed Tally response: missing BODY/DATA/COLLECTION", "vouchers": []}

    raw_vouchers = [element_to_dict(el) for el in collection_el.findall("VOUCHER")]
    vouchers = [v for v in raw_vouchers if str(v.get("DATE") or "").strip() == target_date]
    if vouchers:
        return {"ok": True, "error": None, "vouchers": vouchers}

    # Live TallyPrime may return empty <COLLECTION> for Item Invoices even though <CMPINFO><VOUCHER> > 0.
    vch_type_clean = (voucher_type or "").strip()
    if _extract_cmpinfo_voucher_count(res["root"]) > 0 and vch_type_clean:
        reg_req = f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
    <TYPE>Data</TYPE>
    <ID>Voucher Register</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVCURRENTCOMPANY>{escape(company_name)}</SVCURRENTCOMPANY>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        <VoucherTypeName>{escape(vch_type_clean)}</VoucherTypeName>
        <SVFROMDATE>{target_date}</SVFROMDATE>
        <SVTODATE>{target_date}</SVTODATE>
      </STATICVARIABLES>
    </DESC>
  </BODY>
</ENVELOPE>"""
        reg_res = post_fn(reg_req)
        if reg_res.get("ok") and reg_res.get("root") is not None:
            reg_vouchers = [
                element_to_dict(el)
                for el in reg_res["root"].findall("./BODY/DATA/TALLYMESSAGE/VOUCHER")
            ]
            vouchers = [v for v in reg_vouchers if str(v.get("DATE") or "").strip() == target_date]
            return {"ok": True, "error": None, "vouchers": vouchers}

    return {"ok": True, "error": None, "vouchers": vouchers}


def classify_existing_vouchers(
    daybook_vouchers: list[dict[str, Any]],
    *,
    voucher_uid: str,
    date: str,
    voucher_type: str,
    ledger_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Classify Day Book vouchers against candidate:
    - Exact VOCR marker match -> DUPLICATE (block)
    - Exact accounting fingerprint without marker -> AMBIGUOUS (manual review)
    - Otherwise -> CLEAR
    """
    target_fp = (
        date.replace("-", "").strip(),
        voucher_type.strip().lower(),
        tuple(_normalize_entries(ledger_entries)),
    )
    ambiguous_matches = []

    for v in daybook_vouchers:
        ref = str(v.get("REFERENCE") or "")
        narr = str(v.get("NARRATION") or "")
        remote_id = str(v.get("@REMOTEID") or "")
        if voucher_uid in ref or voucher_uid in narr or voucher_uid in remote_id:
            return {
                "classification": "EXACT_MARKER_MATCH",
                "matched_voucher_number": v.get("VOUCHERNUMBER", ""),
                "matched_remote_id": remote_id,
            }

        raw_entries = v.get("ALLLEDGERENTRIES.LIST") or v.get("LEDGERENTRIES.LIST") or []
        if isinstance(raw_entries, dict):
            raw_entries = [raw_entries]
        v_entries = [
            {
                "ledger_name": e.get("LEDGERNAME", ""),
                "is_deemed_positive": e.get("ISDEEMEDPOSITIVE", "Yes"),
                "amount": float(e.get("AMOUNT", 0.0) or 0.0),
            }
            for e in raw_entries
        ]
        v_fp = (
            str(v.get("DATE") or "").strip(),
            str(v.get("VCHTYPE") or v.get("VOUCHERTYPENAME") or "").strip().lower(),
            tuple(_normalize_entries(v_entries)),
        )
        if v_fp == target_fp:
            ambiguous_matches.append({
                "voucher_number": v.get("VOUCHERNUMBER", ""),
                "remote_id": remote_id,
                "narration": narr,
            })

    if ambiguous_matches:
        return {
            "classification": "AMBIGUOUS_FINGERPRINT_MATCH",
            "matches": ambiguous_matches,
        }

    return {"classification": "CLEAR"}


def _parse_import_xml(res: dict[str, Any]) -> dict[str, Any]:
    root = res.get("root")
    if root is None:
        return {"created": 0, "altered": 0, "ignored": 0, "errors": 1, "last_vch_id": ""}

    def _int_tag(tag: str) -> int:
        el = root.find(f".//{tag}")
        return int(el.text.strip()) if el is not None and el.text and el.text.strip().isdigit() else 0

    lv = root.find(".//LASTVCHID")
    return {
        "created": _int_tag("CREATED"),
        "altered": _int_tag("ALTERED"),
        "ignored": _int_tag("IGNORED"),
        "errors": _int_tag("ERRORS"),
        "last_vch_id": lv.text.strip() if lv is not None and lv.text else "",
    }


def submit_voucher_idempotent(
    *,
    company_name: str,
    source_doc_id: str,
    date: str,
    voucher_type: str,
    party_ledger: str,
    narration: str,
    ledger_entries: list[dict[str, Any]],
    reference: str = "",
    objview: str = "",
    inventory_entries: Optional[list[dict[str, Any]]] = None,
    execute: bool = False,
    store_path: Path = DEFAULT_STORE_PATH,
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
) -> dict[str, Any]:
    """
    Safe idempotent voucher submission with file locking, Day Book pre-check,
    AMBIGUOUS fingerprint flagging, and UNCERTAIN_TIMEOUT protection.
    """
    voucher_uid = compute_voucher_uid(company_name, source_doc_id, date, voucher_type, ledger_entries, reference)

    with _store_file_lock(store_path):
        store = _read_store(store_path)
        existing = store["vouchers"].get(voucher_uid)

        if existing:
            st = existing["state"]
            if st == STATE_COMMITTED:
                return {"voucher_uid": voucher_uid, "action": "BLOCKED_ALREADY_COMMITTED", "state": st, "record": existing}
            if st == STATE_UNCERTAIN_TIMEOUT:
                return {
                    "voucher_uid": voucher_uid,
                    "action": "BLOCKED_UNCERTAIN_TIMEOUT",
                    "state": st,
                    "message": "Run recover_uncertain() before any retry.",
                    "record": existing,
                }
            if st == STATE_AMBIGUOUS:
                return {"voucher_uid": voucher_uid, "action": "BLOCKED_AMBIGUOUS_MANUAL_REVIEW", "state": st, "record": existing}
            if st == STATE_PENDING:
                return {"voucher_uid": voucher_uid, "action": "BLOCKED_IN_PROGRESS", "state": st, "record": existing}

        # Read-only Day Book pre-check before any Create
        db = query_daybook_vouchers(company_name, date, post_fn=post_fn, voucher_type=voucher_type)
        if not db["ok"]:
            record = {
                "voucher_uid": voucher_uid,
                "state": STATE_FAILED,
                "error": f"Pre-check Day Book query failed: {db['error']}",
                "updated_at": time.time(),
            }
            store["vouchers"][voucher_uid] = record
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "action": "PRECHECK_FAILED", "state": STATE_FAILED, "record": record}

        match = classify_existing_vouchers(
            db["vouchers"],
            voucher_uid=voucher_uid,
            date=date,
            voucher_type=voucher_type,
            ledger_entries=ledger_entries,
        )

        if match["classification"] == "EXACT_MARKER_MATCH":
            record = {
                "voucher_uid": voucher_uid,
                "state": STATE_COMMITTED,
                "matched_voucher_number": match["matched_voucher_number"],
                "matched_remote_id": match["matched_remote_id"],
                "updated_at": time.time(),
            }
            store["vouchers"][voucher_uid] = record
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "action": "BLOCKED_FOUND_IN_TALLY", "state": STATE_COMMITTED, "record": record}

        if match["classification"] == "AMBIGUOUS_FINGERPRINT_MATCH":
            record = {
                "voucher_uid": voucher_uid,
                "state": STATE_AMBIGUOUS,
                "ambiguous_matches": match["matches"],
                "message": "Exact accounting fingerprint found without VOCR marker; manual review required.",
                "updated_at": time.time(),
            }
            store["vouchers"][voucher_uid] = record
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "action": "BLOCKED_AMBIGUOUS_MANUAL_REVIEW", "state": STATE_AMBIGUOUS, "record": record}

        if not execute:
            return {"voucher_uid": voucher_uid, "action": "DRY_RUN_ELIGIBLE", "state": "ELIGIBLE"}

        # Mark PENDING before sending Create
        store["vouchers"][voucher_uid] = {"voucher_uid": voucher_uid, "state": STATE_PENDING, "updated_at": time.time()}
        _write_store(store_path, store)

        import_xml = build_voucher_xml_with_marker(
            company_name=company_name,
            date=date,
            voucher_type=voucher_type,
            party_ledger=party_ledger,
            narration=narration,
            ledger_entries=ledger_entries,
            voucher_uid=voucher_uid,
            reference=reference,
            objview=objview,
            inventory_entries=inventory_entries,
        )
        res = post_fn(import_xml)
        err_str = str(res.get("error") or "")

        if not res.get("ok"):
            is_timeout_or_conn = "Timeout" in err_str or "ConnectError" in err_str
            new_state = STATE_UNCERTAIN_TIMEOUT if is_timeout_or_conn else STATE_FAILED
            record = {"voucher_uid": voucher_uid, "state": new_state, "error": err_str, "updated_at": time.time()}
            store["vouchers"][voucher_uid] = record
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "action": new_state, "state": new_state, "record": record}

        parsed = _parse_import_xml(res)
        if parsed["created"] == 1 and parsed["errors"] == 0:
            record = {"voucher_uid": voucher_uid, "state": STATE_COMMITTED, "import_summary": parsed, "updated_at": time.time()}
            store["vouchers"][voucher_uid] = record
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "action": "CREATED", "state": STATE_COMMITTED, "record": record}

        action_name = "PARTIAL_SUCCESS" if parsed["created"] >= 1 and parsed["errors"] > 0 else "IMPORT_ERROR"
        record = {"voucher_uid": voucher_uid, "state": STATE_FAILED, "import_summary": parsed, "updated_at": time.time()}
        store["vouchers"][voucher_uid] = record
        _write_store(store_path, store)
        return {"voucher_uid": voucher_uid, "action": action_name, "state": STATE_FAILED, "record": record}


def recover_uncertain(
    *,
    voucher_uid: str,
    company_name: str,
    date: str,
    voucher_type: str,
    ledger_entries: list[dict[str, Any]],
    store_path: Path = DEFAULT_STORE_PATH,
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
) -> dict[str, Any]:
    """
    Verify UNCERTAIN_TIMEOUT via read-only Day Book query.
    Never triggers automatic Create if verification fails or is incomplete.
    """
    with _store_file_lock(store_path):
        store = _read_store(store_path)
        existing = store["vouchers"].get(voucher_uid)
        if not existing or existing.get("state") != STATE_UNCERTAIN_TIMEOUT:
            return {"voucher_uid": voucher_uid, "state": existing.get("state") if existing else "NOT_FOUND", "action": "NO_RECOVERY_NEEDED"}

        db = query_daybook_vouchers(company_name, date, post_fn=post_fn, voucher_type=voucher_type)
        if not db["ok"]:
            # Retain UNCERTAIN_TIMEOUT; never blindly retry
            existing["last_recovery_error"] = db["error"]
            existing["updated_at"] = time.time()
            store["vouchers"][voucher_uid] = existing
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "state": STATE_UNCERTAIN_TIMEOUT, "action": "VERIFICATION_FAILED_RETAIN_UNCERTAIN"}

        match = classify_existing_vouchers(
            db["vouchers"],
            voucher_uid=voucher_uid,
            date=date,
            voucher_type=voucher_type,
            ledger_entries=ledger_entries,
        )
        if match["classification"] == "EXACT_MARKER_MATCH":
            record = {
                "voucher_uid": voucher_uid,
                "state": STATE_COMMITTED,
                "matched_voucher_number": match["matched_voucher_number"],
                "matched_remote_id": match["matched_remote_id"],
                "recovered_from_timeout": True,
                "updated_at": time.time(),
            }
            store["vouchers"][voucher_uid] = record
            _write_store(store_path, store)
            return {"voucher_uid": voucher_uid, "state": STATE_COMMITTED, "action": "RECOVERED_AS_COMMITTED"}

        # Even if absent, require explicit manual resolution before any new Create
        existing["verification_note"] = "Not found in Day Book; explicit resolution required before retry."
        existing["updated_at"] = time.time()
        store["vouchers"][voucher_uid] = existing
        _write_store(store_path, store)
        return {"voucher_uid": voucher_uid, "state": STATE_UNCERTAIN_TIMEOUT, "action": "REQUIRES_EXPLICIT_RESOLUTION"}


def unlock_deleted_voucher(
    *,
    voucher_uid: str,
    company_name: str,
    date: str,
    voucher_type: str,
    ledger_entries: list[dict[str, Any]],
    actor: str = "accountant",
    reason: str = "Voucher deleted in Tally Day Book",
    store_path: Path = DEFAULT_STORE_PATH,
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
) -> dict[str, Any]:
    """
    Safely remove a stale idempotency lock ONLY after verifying via live Tally Day Book query
    that the voucher_uid is absent from Tally (prevents accidental duplicate imports while
    allowing re-import or batch deletion when vouchers were genuinely deleted in Tally).
    """
    with _store_file_lock(store_path):
        store = _read_store(store_path)
        existing = store["vouchers"].get(voucher_uid)

        db = query_daybook_vouchers(company_name, date, post_fn=post_fn, voucher_type=voucher_type)
        if not db["ok"]:
            return {
                "voucher_uid": voucher_uid,
                "unlocked": False,
                "action": "UNLOCK_BLOCKED_TALLY_UNREACHABLE",
                "error": f"Cannot verify Tally Day Book before unlocking: {db.get('error')}",
            }

        match = classify_existing_vouchers(
            db["vouchers"],
            voucher_uid=voucher_uid,
            date=date,
            voucher_type=voucher_type,
            ledger_entries=ledger_entries,
        )
        if match["classification"] == "EXACT_MARKER_MATCH":
            return {
                "voucher_uid": voucher_uid,
                "unlocked": False,
                "action": "UNLOCK_BLOCKED_STILL_IN_TALLY",
                "error": (
                    f"Voucher '{voucher_uid}' still exists in Tally Day Book "
                    f"(Vch No: {match.get('matched_voucher_number') or 'present'}); delete it in Tally first."
                ),
            }

        prev_state = existing.get("state") if existing else "NONE"
        if existing:
            store["vouchers"].pop(voucher_uid, None)
        audit_log = list(store.get("unlock_audit") or [])
        audit_log.append({
            "timestamp": time.time(),
            "voucher_uid": voucher_uid,
            "previous_state": prev_state,
            "company_name": company_name,
            "date": date,
            "voucher_type": voucher_type,
            "actor": actor,
            "reason": reason,
            "action": "unlocked_after_verified_absence_in_tally",
        })
        store["unlock_audit"] = audit_log
        _write_store(store_path, store)
        return {
            "voucher_uid": voucher_uid,
            "unlocked": True,
            "previous_state": prev_state,
            "action": "UNLOCKED_AFTER_TALLY_VERIFY",
        }
