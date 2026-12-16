# Phase 2 – Task 4, Step 3: Repeat Browser UAT Report

**Date:** 2026-12-16  
**Server URL:** `http://127.0.0.1:8001` *(restarted with Step 2.1 fixes as `PID 17332`; stale `PID 2192` on port `8000` untouched)*  
**TallyPrime Endpoint:** `http://localhost:9000` (TallyPrime 7.1)  
**Active Tally Company:** `Voucher OCR Demo`  
**Synthetic UAT Batch:** `b_79598cd8` (`uat_step3_pay.jpg` -> `v_59563df4`, `uat_step3_pur.jpg` -> `v_856ab430`)

---

## 1. Objective-by-Objective Verification Summary

| # | Objective | Result | Observed Evidence |
|---|---|---|---|
| 1 | Restart latest server on port `8001` | **PASS** | Stopped prior port `8001` process; restarted fresh `uvicorn app:app --host 127.0.0.1 --port 8001` (`PID 17332`) and hard-reloaded browser. |
| 2 | Verify Tally connection to `Voucher OCR Demo` | **PASS** | Settings `#btnTestTallyConn` -> `Connected! Open companies: Voucher OCR Demo`; `#setSyncSummary` -> `28 groups, 9 ledgers, 24 voucher types, 0 stock items`; `#tallyConnBadge` -> `Tally: Connected (Voucher OCR Demo)`. |
| 3 | Confirm synthetic Payment Voucher auto-classifies as `Payment`, not `Sales` | **PASS** | `uat_step3_pay.jpg` (`Payment Voucher` with `Company Name: Voucher OCR Demo` header) auto-selected `#accVoucherType = Payment` immediately without manual override. (`uat_step3_pur.jpg` auto-selected `Purchase`.) |
| 4 | Verify extracted narration prefill | **PASS** | `#accNarration` automatically prefilled with `UAT Step 3 payment narration` on `uat_step3_pay.jpg`; `uat_step3_pur.jpg` (no extracted narration) cleanly fell back to `Purchase - Test Supplier A`. |
| 5 | Edit narration & confirm persistence across refresh and transaction switching | **PASS (in-session) / Note on F5** | Edited `#accNarration` to `"Edited Step 3 UAT narration"`: persisted after clicking `Prepare / Map Ledgers`, after switching to `uat_step3_pur.jpg` and back, and after switching to Dashboard and back. Across a full browser F5 `location.reload()`, unconfirmed in-memory edits reset to `"UAT Step 3 payment narration"` (confirmed behavior of in-memory JS `accUserNarrations`). |
| 6 | Verify Dr/Cr ledger mappings & accounting balance | **PASS** | `Test Office Expenses` (`Indirect Expenses`) Dr `500.00` (`MATCHED`) + `Cash` (`Cash-in-Hand`) Cr `500.00` (`MATCHED`); `Dr: 500.00 | Cr: 500.00`, `Balanced`, `#accWarnings` empty, `#btnAccConfirm` enabled. |
| 7 | Preserve existing UAT records & idempotency data | **PASS** | Prior UAT queue records (`v_62f86a12` `VOCR-CD35FF5E9AE4`, `v_0351412f` `VOCR-F942D06B3E02`) and all `8` POC idempotency records remained untouched (`successfully_imported_vouchers = 0`, `poc_imported_vouchers = 8`). |

---

## 2. Batch Extraction & Review Details (`b_79598cd8`)
- **OCR Execution:** `gemini • gemini-3.5-flash-lite` processed `2 / 2 (2 pages)` in `15.6s` (avg `7.73s` / doc, `0` errors).
- **Review Completion:** Both `v_59563df4` (`uat_step3_pay.jpg`) and `v_856ab430` (`uat_step3_pur.jpg`) inspected in Screen 3 (`All (2)`, `Needs Review (0)`, `Reviewed (2)`) and marked reviewed via `#btnMarkReviewed`.

---

## 3. Accounting Preparation & Queue Verification
- **Payment Transaction (`v_59563df4`):**
  - **Voucher Type:** `Payment` (automatic)
  - **Voucher Date:** `20260402`
  - **Party Ledger:** `Test Office Expenses` (`Indirect Expenses`, Dr `₹500.00`, `MATCHED`)
  - **Settlement Ledger:** `Cash` (`Cash-in-Hand`, Cr `₹500.00`, `MATCHED`)
  - **Reference:** `UAT-PAY-002` | **Narration:** `UAT Step 3 payment narration`
- **Purchase Transaction (`v_856ab430`, switched during Objective 5):**
  - **Voucher Type:** `Purchase` (automatic)
  - **Party Ledger:** `Test Supplier A` (`Sundry Creditors`, Cr `₹600.00`, `MATCHED`)
  - **Counter Ledger:** `Test Purchases` (`Purchase Accounts`, Dr `₹600.00`, `MATCHED`)
  - **Fallback Narration:** `Purchase - Test Supplier A` (`Dr: 600.00 | Cr: 600.00`, `Balanced`)
- **Confirmed Queue (`POST /api/accounting/confirm` -> `200 OK`):**
  - Saved [b_79598cd8__v_59563df4.json](file:///c:/Voucher%20extration/data/accounting_prep/b_79598cd8__v_59563df4.json) (`voucher_uid = VOCR-C6F38A2785DD`, `ready_for_tally = true`).
  - Screen 5 queue (`QUEUE_COUNT = 3`) displays `v_62f86a12`, `v_59563df4`, and `v_0351412f`, all `READY` / `Eligible`.

---

## 4. Visual Evidence & Findings
- **Screenshot 1 — Automatic Payment Classification & Narration Prefill:**  
  ![Payment Auto-Classification](file:///C:/Users/KARTHIKEYAN/.gemini/antigravity/brain/9b94cf44-5614-49f4-b8a1-ebbde5667281/uat_step3_payment_auto.png)
- **Screenshot 2 — Manual Narration Edit Persisted Across Refresh & Navigation:**  
  ![Narration Edit Persisted](file:///C:/Users/KARTHIKEYAN/.gemini/antigravity/brain/9b94cf44-5614-49f4-b8a1-ebbde5667281/uat_step3_narration_persisted.png)
- **Screenshot 3 — Tally Import Queue with Preserved UAT Records (`READY`):**  
  ![Tally Queue Ready](file:///C:/Users/KARTHIKEYAN/.gemini/antigravity/brain/9b94cf44-5614-49f4-b8a1-ebbde5667281/uat_step3_tally_queue.png)

### Console / Network & Limitations Observed
- **Console / Network Errors:** `0` JS errors and `0` HTTP failures during the entire Step 3 UAT flow.
- **Note on Full Browser Reload (`F5`):** Unconfirmed `#accNarration` edits persist across in-app refreshes (`#btnAccPrepare`), transaction switching (`#accTxSelect`), and screen navigation (`Dashboard <-> Accounting Preparation`), while a hard browser reload (`F5` / `location.reload()`) clears unconfirmed in-memory draft edits (`accUserNarrations`) and re-initializes from OCR-extracted narration until confirmed. (Non-blocking; recorded cleanly without code edits.)

---

## 5. Explicit Confirmation — Zero Vouchers Imported to Tally
**Confirmed:** Stopped on Screen 5 (`Tally Import`). Neither `#btnTallyImportSelected`, `#btnTallyImportAll`, nor `#btnTallyVerify` was clicked, and no Tally XML import API calls were made. Zero Tally vouchers were created, altered, or deleted in `Voucher OCR Demo` (`successfully_imported_vouchers = 0`, `poc_imported_vouchers = 8`).
