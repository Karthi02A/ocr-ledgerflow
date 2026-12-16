# Stage 5A – Accounting Integration Audit (Read-Only)

**Company:** `Voucher OCR Demo` (TallyPrime 7.1 Educational Mode)  
**Scope:** Stage 3 (`Payment`), Stage 4 (`idempotency.py`, `test_idempotency.py`), Stage 5 (`Receipt`, `Contra`, `Journal`, `Purchase`, `Sales`, `Debit Note`, `Credit Note`), and `voucher_type_compatibility.md`.  
**Mode:** Strictly read-only audit — no vouchers imported, no files modified outside this report.

---

## 1. Verified vs. Unverified Feature Matrix

| Feature / Voucher Type | Import Tested | `CREATED=1, ERRORS=0` | Dr/Cr Signs & Balance (`0.00`) | `<NARRATION>` Preserved | `<REFERENCE>` `VOCR-` Persisted | `EXACT_MARKER_MATCH` Verified |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`Payment`** (Stage 3, `LASTVCHID=1`) | **Yes** | **Yes** | **Yes** (`-500` / `+500`) | **Yes** | **No** *(not sent in Stage 3)* | **No** *(classified `AMBIGUOUS` in TC1)* |
| **`Receipt`** (`LASTVCHID=2`) | **Yes** | **Yes** | **Yes** (`-1000` / `+1000`) | **Yes** | **Yes** (`VOCR-48781B690ED0`) | **Yes** |
| **`Contra`** (`LASTVCHID=3`) | **Yes** | **Yes** | **Yes** (`-2000` / `+2000`) | **Yes** | **Yes** (`VOCR-A10B20B0E485`) | **Yes** |
| **`Journal`** (`LASTVCHID=4`) | **Yes** | **Yes** | **Yes** (`-300` / `+300`) | **Yes** | **Yes** (`VOCR-6612F934009E`) | **Yes** |
| **`Purchase`** (`LASTVCHID=5`, Acct View) | **Yes** | **Yes** | **Yes** (`-600` / `+600`) | **Yes** | **Yes** (`VOCR-18A118181372`) | **Yes** |
| **`Sales`** (`LASTVCHID=6`, Acct View) | **Yes** | **Yes** | **Yes** (`-1000` / `+1000`) | **Yes** | **Yes** (`VOCR-9C17E3EAF9D8`) | **Yes** |
| **`Debit Note`** (`LASTVCHID=7`, Acct View) | **Yes** | **Yes** | **Yes** (`-100` / `+100`) | **Yes** | **Yes** (`VOCR-C525C437A292`) | **Yes** |
| **`Credit Note`** (`LASTVCHID=8`, Acct View) | **Yes** | **Yes** | **Yes** (`-100` / `+100`) | **Yes** | **Yes** (`VOCR-B1693942CE12`) | **Yes** |
| **`Physical Stock` / `Stock Journal`** | **No** | — | — | — | — | — |

---

## 2. Audit Findings

### A. XML Structure, Signs & Marker Verification
- All 8 live vouchers balanced to `0.00` (`ISDEEMEDPOSITIVE=Yes` with negative `<AMOUNT>` for Debit; `ISDEEMEDPOSITIVE=No` with positive `<AMOUNT>` for Credit).
- Running `classify_existing_vouchers(...)` against all 7 Stage 5 vouchers in `stage5_credit_note_verify.json` returned `EXACT_MARKER_MATCH` for `7/7`.
- `idempotency_store.json` accurately records all 7 Stage 5 `VOCR-` UIDs as `COMMITTED` with matching `last_vch_id` (`2` through `8`).

### B. Stale Documentation in `voucher_type_compatibility.md`
- **Section 7 ("Unverified Assumptions")** is stale:
  - Items 2, 3, and 4 (`Purchase`/`Sales`/`Debit Note`/`Credit Note` in `Accounting Voucher View` without `BILLALLOCATIONS.LIST`, `Contra` with `PARTYLEDGERNAME="Test Bank"`, and `Journal` without `<PARTYLEDGERNAME>`) are now **Verified**.
  - Item 1 (`<REFERENCE>` persistence) is **Verified for 7/8 accounting types**, leaving only **`Payment` `<REFERENCE>` persistence** unverified.

### C. Missing Accounting Fields & Configuration-Dependent Requirements
1. **GST / Tax Ledgers (`Duties & Taxes`)**: `CGST`, `SGST`, `IGST` multi-line tax entries and party/company GSTINs have **not** been tested yet.
2. **Bill-Wise Allocations (`BILLALLOCATIONS.LIST`)**: Although `Sales` and `Credit Note` imported with `Test Customer A` (`ISBILLWISEON=Yes`), explicit `Agst Ref` / `New Ref` bill allocations (critical for `Payment` against supplier invoices and `Receipt` against customer invoices) are untested.
3. **Item Invoice Mode (`OBJVIEW="Invoice Voucher View"`)**: `ALLINVENTORYENTRIES.LIST`, Stock Items, Units, HSN/SAC, and Qty/Rate entries are untested (`0` inventory masters).
4. **TDS, Cost Centres, Round-Off, Bank/Cheque Details (`BANKALLOCATIONS.LIST`)**: Untested.

### D. Idempotency, Error Handling & Timeout Recovery Review
- **Strengths**: Deterministic `compute_voucher_uid`, OS-level file lock (`msvcrt.locking`), `AMBIGUOUS` classification for markerless fingerprint matches, and strict no-blind-retry `UNCERTAIN_TIMEOUT` recovery (`TC1–TC6` pass).
- **Gaps Identified**:
  1. **Unbounded Collection Export**: `query_daybook_vouchers` fetches **all vouchers in the company** (`<TYPE>Voucher</TYPE>` with no TDL `<FILTERS>` date filter) and filters `DATE` in Python.
  2. **Empty `DATE` Fallback**: Line 213 (`if not v.get("DATE") or ...`) would keep any voucher element missing a `DATE` tag.
  3. **Substring Marker Match**: `if voucher_uid in ref` uses substring matching; safe for `VOCR-<12hex>`, but exact token boundary matching is cleaner.

---

## 3. Production Blockers (Must Resolve Before Client Rollout)

1. **Unbounded `Voucher` Collection Export**: Fetching all company vouchers for every pre-check will time out on a real client company with thousands of vouchers — must add a TDL `<FILTERS>` date filter (`$Date = ...`).
2. **Single-Machine JSON Store**: `idempotency_store.json` must be replaced with SQLite (WAL) or PostgreSQL before production multi-worker use.
3. **GST & Multi-Line Invoice Testing**: Client vouchers include CGST/SGST and line items; GST-enabled test company + `Duties & Taxes` ledgers must be verified.
4. **Ledger Master Mapping & Fuzzy Matching**: Real OCR party/expense names must map to exact existing TallyPrime ledger names (otherwise Tally rejects with `Ledger does not exist`).
5. **`Payment` `<REFERENCE>` Verification**: Run 1 `Payment` test with `<REFERENCE>VOCR-...</REFERENCE>` to confirm 8/8 parity.
6. **Licensed TallyPrime**: Educational Mode restricts dates to the 1st, 2nd, and 31st of each month.

---

## 4. Recommended Fixes (Not Implemented Yet)
1. Add a TDL date filter (`<FILTERS>DateFilter</FILTERS>`) to `query_daybook_vouchers` in `idempotency.py`.
2. Update Section 7 of `voucher_type_compatibility.md` to reflect the verified items and isolate `Payment` `<REFERENCE>` as the sole remaining accounting-type check.
3. Add a GST-enabled test ledger setup (`CGST`, `SGST`, `IGST`) as the next controlled stage before integrating with the OCR pipeline.
