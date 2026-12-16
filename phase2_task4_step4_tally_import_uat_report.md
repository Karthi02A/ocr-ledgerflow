# Phase 2 – Task 4, Step 4: Controlled Tally Import UAT Report

**Date:** 2026-12-16  
**Server URL:** `http://127.0.0.1:8001` (`PID 17332`)  
**TallyPrime Endpoint:** `http://localhost:9000` (TallyPrime 7.1)  
**Target Company:** `Voucher OCR Demo`  
**Imported Synthetic Voucher:** `b_79598cd8` / `v_59563df4` (`UAT-PAY-002`, `VOCR-C6F38A2785DD`)

---

## 1. Live Import Execution (`POST /api/tally/import`)
Submitted **exactly one** voucher (`items: [{"batch_id": "b_79598cd8", "file_id": "v_59563df4"}]`):

- **HTTP Status:** `200 OK`
- **Voucher UID:** `VOCR-C6F38A2785DD`
- **Idempotency Action / State:** `CREATED` / `COMMITTED`
- **Tally Import Counts:** `CREATED = 1`, `ALTERED = 0`, `IGNORED = 0`, `ERRORS = 0`, `LASTVCHID = 10`

---

## 2. Live Tally Day Book & API Verification

### A. Application Verification (`POST /api/tally/verify`)
- HTTP `200 OK`:
  ```json
  {
    "verified": [
      {
        "voucher_uid": "VOCR-C6F38A2785DD",
        "ok": true,
        "found_in_tally": true,
        "error": null
      }
    ]
  }
  ```

### B. Read-Only Live Day Book Export (`20260402`)
`query_daybook_vouchers("Voucher OCR Demo", "20260402")` returned `ok=True`, `9` total vouchers on `20260402` (up from `8` pre-import) with **exactly `1`** voucher matching `VOCR-C6F38A2785DD`:

| Tally XML Field | Observed Value |
|---|---|
| `VOUCHERNUMBER` | `3` |
| `LASTVCHID` / `GUID` | `10` / `028854d8-db00-442c-a644-2ddec9f74a5d-0000000a` |
| `DATE` | `20260402` |
| `VOUCHERTYPENAME` | `Payment` |
| `REFERENCE` | `UAT-PAY-002 | VOCR-C6F38A2785DD` |
| `NARRATION` | `UAT Step 3 payment narration` |
| Debit Entry | `Test Office Expenses` — `ISDEEMEDPOSITIVE="Yes"`, `AMOUNT="-500.00"` (`₹500.00` Dr) |
| Credit Entry | `Cash` — `ISDEEMEDPOSITIVE="No"`, `AMOUNT="500.00"` (`₹500.00` Cr) |

*(Note: TallyPrime stored `PARTYLEDGERNAME="Cash"` internally on the Payment voucher while preserving both accounting ledger entries accurately.)*

---

## 3. Idempotency Record & Duplicate Protection Test
1. **Idempotency Store ([idempotency_store.json](file:///c:/Voucher%20extration/tally_integration_poc/output/idempotency_store.json)):**
   - Recorded `VOCR-C6F38A2785DD` with `state = "COMMITTED"` and `import_summary = {"created": 1, "altered": 0, "ignored": 0, "errors": 0, "last_vch_id": "10"}`.
   - All `8` prior POC keys (`VOCR-48781B690ED0`, `VOCR-A10B20B0E485`, `VOCR-6612F934009E`, `VOCR-18A118181372`, `VOCR-9C17E3EAF9D8`, `VOCR-C525C437A292`, `VOCR-B1693942CE12`, `VOCR-3A849F0652DF`) remain intact (`9` total keys).
2. **Safe Duplicate-Protection Check:**
   - Re-submitting the identical single-item request (`b_79598cd8 / v_59563df4`) to `POST /api/tally/import` returned HTTP `200`:
     - `action`: `BLOCKED_ALREADY_COMMITTED`
     - `state`: `COMMITTED`
   - Re-querying live Tally Day Book for `20260402` confirmed total vouchers remained `9` and matches for `VOCR-C6F38A2785DD` remained `1` — zero duplicate vouchers created in Tally.

---

## 4. Queue, Dashboard & Preservation Checks
- **Tally Import Queue (`GET /api/tally/queue`):**
  - `v_62f86a12` (`VOCR-CD35FF5E9AE4`): `READY` *(untouched)*
  - `v_59563df4` (`VOCR-C6F38A2785DD`): `COMMITTED` (`tally_voucher_number = "10"`)
  - `v_0351412f` (`VOCR-F942D06B3E02`): `READY` *(untouched)*
- **Dashboard Metrics (`GET /api/dashboard`):**
  - `successfully_imported_vouchers`: `1`
  - `poc_imported_vouchers`: `8`
  - Application import counter accurately counts only the `1` application-workflow import while keeping the `8` standalone POC records separate and preserved.

---

## 5. Summary
Exactly **one** approved synthetic Payment voucher (`b_79598cd8 / v_59563df4`, `UAT-PAY-002`, `VOCR-C6F38A2785DD`, `Test Office Expenses` Dr ₹500 / `Cash` Cr ₹500) was created and verified in TallyPrime 7.1 (`Voucher OCR Demo`), duplicate re-import was safely blocked (`BLOCKED_ALREADY_COMMITTED`), and all other `READY` vouchers and POC records remain untouched.
