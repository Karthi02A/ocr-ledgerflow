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
) -> str:
    """
    Build TallyPrime Create XML preserving original narration.
    Places marker in <REFERENCE> by default; appends to <NARRATION> only if use_reference_field=False.
    """
    ref_val = f"{reference.strip()} | {voucher_uid}".strip(" |") if reference.strip() else voucher_uid
    final_ref = ref_val if use_reference_field else reference.strip()
    final_narration = narration.strip() if use_reference_field else f"{narration.strip()} [ID:{voucher_uid}]".strip()

    entries_xml = []
    clean_ref_bill = reference.strip()
    is_bill_wise_vtype = voucher_type.strip().lower() in ("purchase", "sales", "debit note", "credit note")
    for e in ledger_entries:
        lname = escape(str(e["ledger_name"]))
        deemed = "Yes" if str(e["is_deemed_positive"]).lower() == "yes" else "No"
        amt = float(e["amount"])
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
        entries_xml.append(
            f"""            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{lname}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>{party_line}
              <AMOUNT>{amt:.2f}</AMOUNT>{bill_alloc_xml}
            </ALLLEDGERENTRIES.LIST>"""
        )

    party_tag = f"\n            <PARTYLEDGERNAME>{escape(party_ledger.strip())}</PARTYLEDGERNAME>" if party_ledger.strip() else ""
    ref_tag = f"\n            <REFERENCE>{escape(final_ref)}</REFERENCE>" if final_ref else ""
    objview_attr = f' OBJVIEW="{escape(objview.strip())}"' if objview.strip() else ""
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
            <VOUCHERTYPENAME>{escape(voucher_type)}</VOUCHERTYPENAME>{party_tag}{ref_tag}
            <NARRATION>{escape(final_narration)}</NARRATION>
{chr(10).join(entries_xml)}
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


def query_daybook_vouchers(
    company_name: str,
    date: str,
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
) -> dict[str, Any]:
    """
    Read-only server-side date-filtered Voucher Collection export.
    Uses TDL <FILTERS> ($Date = $$Date:"YYYYMMDD") + <FETCH>ALLLEDGERENTRIES.*</FETCH>.
    Parses strictly ./BODY/DATA/COLLECTION/VOUCHER so <CMPINFO><VOUCHER> is ignored.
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
        db = query_daybook_vouchers(company_name, date, post_fn=post_fn)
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

        db = query_daybook_vouchers(company_name, date, post_fn=post_fn)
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
