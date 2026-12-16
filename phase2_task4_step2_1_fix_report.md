# Phase 2 – Task 4, Step 2.1: Browser UAT Defect Fixes Report

**Date:** 2026-12-16  
**Baseline before Step 2.1:** 94 passed, 0 failed, 0 errors, 0 skipped  
**Result after Step 2.1:** **104 passed, 0 failed, 0 errors, 0 skipped** (`node --check static/app.js` exit code `0`)

---

## 1. Root Causes Identified

### Defect 1 — Voucher Type Classification Precedence (`engine/accounting.py`)
1. In `_classify_voucher_provisional()`, buyer/seller company-name matching (`is_seller -> "Sales"`) ran **before** explicit non-invoice voucher keyword checks (`Payment`, `Receipt`, `Contra`, `Journal`, `Debit Note`, `Credit Note`). When a Payment Voucher included `"Company Name: Voucher OCR Demo"` in its header, OCR mapped `company_name` into `seller_name`, causing `_classify_voucher_provisional()` to return `"Sales"` prematurely before reaching `"payment" in dt_l`.
2. Additionally, generic non-commercial documents containing only a header `Company Name` (`header_company_only=True` with no invoice/bill/buyer evidence) could falsely trigger `"Sales"`, and `counterparty_name` fallback could select the client's own company name from `seller_name` instead of `generic_party` (`Paid To` / `Received From`). Also, `"from"` in seller matching ran before `"received_from"` in `generic_party`.

### Defect 2 — Narration Prefill (`static/app.js` & `engine/accounting_prep.py`)
- Neither `prepare_accounting_proposal()` nor `prepareSelectedAccounting()` read extracted OCR narration fields (`narration` / `remarks`), so `static/app.js` always overwrote `#accNarration.value` with `<VoucherType> - <Party>` (`"Payment - Test Office Expenses"`) on load/refresh, discarding both OCR-extracted narration and any manual user edit during refresh/re-render.

---

## 2. Files Modified & Created
| File | Change |
|---|---|
| [engine/accounting.py](file:///c:/Voucher%20extration/engine/accounting.py) | Updated `_classify_voucher_provisional()` to classify explicit voucher types (`Credit Note`, `Debit Note`, `Contra`, `Receipt`, `Payment`, `Journal`) before buyer/seller `Purchase`/`Sales` inference; prevented header-only `company_name` from falsely triggering `Sales` on ambiguous docs; checked `party`/`paid_to`/`received_from`/`payee` before `from`; and avoided selecting the client's own `seller_name` as `counterparty_name` when `generic_party` exists. |
| [engine/accounting_prep.py](file:///c:/Voucher%20extration/engine/accounting_prep.py) | Added `_extract_narration_from_doc()` and returned `extracted_narration` and `proposed_narration` in `prepare_accounting_proposal()`. |
| [static/app.js](file:///c:/Voucher%20extration/static/app.js) | Added `accUserNarrations` per-transaction state, `_extractDocNarration()`, `resolveInitialAccNarration()`, and `#accNarration.oninput` handler so `#accNarration` uses extracted OCR narration when available, falls back to `<VoucherType> - <Party>` only when unavailable, and preserves manual edits across refreshes, transaction switches, and table re-renders. |
| [tests/test_uat_step2_1_fixes.py](file:///c:/Voucher%20extration/tests/test_uat_step2_1_fixes.py) *(new)* | Added 10 tests (`test_01`–`test_10`) covering all required classification precedence and narration prefill/preservation scenarios. |

No Tally XML integration files, prepared voucher files, idempotency records, UAT batch data, OCR prompts, or model settings were modified.

---

## 3. Fix Details
- **Explicit Voucher Precedence (`engine/accounting.py:529-592`):** Evaluates `Credit Note` -> `Debit Note` -> `Contra` -> `Receipt` -> `Payment` -> `Journal` first, then applies buyer/seller matching for commercial/invoice documents (`Purchase` vs `Sales`), preserving `Unknown` when evidence is insufficient.
- **Narration Extraction & Prefill (`engine/accounting_prep.py:467-505`, `static/app.js:33, 1191-1255, 1625`):** Reads OCR `narration` (then `remarks`/`note`), surfaces `extracted_narration` & `proposed_narration` from `POST /api/accounting/prepare`, uses extracted narration initially in `#accNarration`, falls back to `<VoucherType> - <Party>` when empty, and stores per-transaction manual edits in `accUserNarrations[txKey]` so re-preparing, changing dropdowns, or re-rendering never overwrites user input.

---

## 4. New Tests (`tests/test_uat_step2_1_fixes.py`)
1. `test_01_payment_voucher_with_company_header` — PASSED
2. `test_02_receipt_voucher_with_company_header` — PASSED
3. `test_03_contra_voucher_with_company_header` — PASSED
4. `test_04_journal_voucher_with_company_header` — PASSED
5. `test_05_debit_note_and_credit_note_with_company_header` — PASSED
6. `test_06_normal_purchase_invoice` — PASSED
7. `test_07_normal_sales_invoice` — PASSED
8. `test_08_ambiguous_document_without_enough_evidence_stays_unknown` — PASSED
9. `test_09_backend_extracts_narration_or_uses_clean_fallback` — PASSED
10. `test_10_frontend_js_narration_prefill_fallback_and_edit_preservation` — PASSED

---

## 5. Regression Test Results
- **Step 2.1 Fix Suite (`tests/test_uat_step2_1_fixes.py`):** **10 passed, 0 failed** in `0.58s`.
- **Accounting + Prep + Safety + Fixes (`test_accounting.py`, `test_accounting_prep.py`, `test_accounting_safety_and_consolidation.py`, `test_uat_step2_1_fixes.py`):** **55 passed, 0 failed** (`9 + 16 + 20 + 10`).
- **Complete Suite (`$env:PYTHONPATH="."; .\.venv\Scripts\python.exe -m pytest tests/ --tb=short`):** **104 passed, 0 failed, 0 errors, 0 skipped** in `11.70s` (up from 94-test baseline).
- **Frontend JS Check (`node --check "c:\Voucher extration\static\app.js"`):** Exit code `0`.

---

## 6. Confirmation — Zero Tally Vouchers Imported
**Confirmed:** Zero live TallyPrime connections or voucher imports were executed during Step 2.1. Existing UAT batch data, prepared voucher files, and idempotency records remain preserved untouched.
