# Phase 2, Task 2 — Core Accounting Preparation & Client Compatibility Report

**Date:** 2026-12-16  
**Baseline before Task 2:** 58 passed, 0 failed, 0 errors  
**Result after Task 2:** **74 passed, 0 failed, 0 errors, 0 skipped**

---

## 1. Files Modified & Created
| File | Change |
|---|---|
| `engine/accounting_prep.py` *(new)* | Implemented dynamic client-agnostic counter/settlement/GST/round-off/charge/discount resolution (`prepare_accounting_proposal`, `resolve_gst_ledger`, `_pick_dynamic_ledger`, `_resolve_round_off_ledger`) using `Decimal`. |
| `tally_integration_poc/master_sync.py` | Extracted `company_gstin` from `COMPANY` (`GSTIN`, `PARTYGSTIN`, `COMPANYGSTIN`, `GSTREGISTRATIONDETAILS.LIST`) into synced `MasterSnapshot`. |
| `app.py` | Replaced hardcoded demo ledger logic in `api_accounting_prepare()` with `prepare_accounting_proposal()`, passing `company_gstin` and `counter_ledger_override`. |
| `static/index.html` | Added `#accCounterSelect` (`Counter / Settlement Ledger`) dropdown inside Screen 4 Transaction Details. |
| `static/app.js` | Populated `#accCounterSelect` from `compatible_counter_ledgers`, cleared stale `userSet` overrides on transaction switches, surfaced `validation_errors` and `unresolved_warnings` in `#accWarnings`, displayed mapping reasons + clickable alternative candidate buttons for `AMBIGUOUS`/`FUZZY_REVIEW`/`UNMATCHED` rows, and disabled confirm on `arithmetic_blocked`. |
| `tests/test_accounting_prep.py` *(new)* | Added 16 isolated scenario tests using synthetic client `MasterSnapshot`s. |

No OCR prompts, OCR model settings, `engine/accounting.py` interpretation rules, `engine/transaction_grouping.py` grouping rules, Tally XML generation, or POC data were modified. Confirmation safety gates and consolidation hooks remain deferred to Task 3 as instructed.

---

## 2. Bugs Fixed
1. **Removed Hardcoded Demo Ledgers (`app.py`):** Eliminated `"Test Purchases"`, `"Test Sales"`, `"Test Office Expenses"`, and `"Test Service Income"`. Counter-ledgers now resolve dynamically from the synced Tally `MasterSnapshot` or user override (`counter_ledger_override`).
2. **Fixed Payment, Receipt & Contra Settlement Roles (`engine/accounting_prep.py`):**
   - Settlement accounts (`Cash-in-Hand`, `Bank Accounts`, `Bank OD A/c`) are always mapped using `role="settlement"` rather than `role="party"`, preventing false `INCOMPATIBLE_GROUP` errors.
   - Payment credits settlement (`role="settlement"`) and debits expense/party; Receipt debits settlement (`role="settlement"`) and credits income/party; Contra maps both Dr and Cr accounts using `role="settlement"`.
3. **Fixed GST Tax Ledger Matching (`engine/accounting_prep.py:resolve_gst_ledger`):** Filters `Duties & Taxes` ledgers by tax head (`CGST`/`SGST`/`UTGST`/`IGST`/`CESS`/`TCS`), excludes opposite direction (`Output` on Purchase, `Input` on Sales), prefers matching direction and tax rate (`9%`, `18%`, etc.), and marks >1 matching ledgers as `AMBIGUOUS` rather than guessing.
4. **Fixed Dr/Cr Calculation & Arithmetic Mismatch (`engine/accounting_prep.py`):**
   - Replaced float arithmetic with quantized `Decimal` (`q2`).
   - Removed the bug where `base_amt` fell back to `total_amount` and then added taxes again.
   - Added separate Dr/Cr rows for `tax_lines`, `additional_charges` (with keyword-overlap matching e.g. `Freight Charges` → `Freight Inward`), `discounts` (credit on Purchase, debit on Sales), and `round_off` (explicit + micro-tolerance diff within `0.50`).
   - When `reconciliation["status"] == "mismatch"`, blocks unbalanced entry generation (`arithmetic_blocked=True`, `ledger_rows=[]`, `is_balanced=False`) while preserving all original extracted amounts in `accounting`.
5. **Passed Client Company GSTIN (`master_sync.py`, `engine/accounting_prep.py`):** Reads `company_gstin` from `MasterSnapshot` and passes it into `interpret_and_validate_accounting(..., client_company_gstin=comp_gstin)`.

---

## 3. Accounting Calculation Changes
All monetary math inside `prepare_accounting_proposal()` uses `Decimal` via `to_decimal()` and `q2()`:
- On reconciled invoices (`abs(total_dec - (subtotal_dec + tax_sum + charges_sum - discounts_sum + explicit_round_off)) <= tol`): uses `subtotal_dec` as base, adds each tax, charge, discount, and net `effective_round_off`, guaranteeing exact `Dr == Cr`.
- When `subtotal_dec` is absent and `total_dec` is present with taxes/charges/discounts: safely derives `base_dec = total_dec - tax_sum - charges_sum + discounts_sum - explicit_round_off` instead of double-counting tax.
- When `reconciliation.status == "mismatch"` (or derived base `< 0`): sets `arithmetic_blocked=True`, returns empty `ledger_rows`, and surfaces `validation_errors`.

---

## 4. Dynamic Ledger Mapping Behaviour
`_pick_dynamic_ledger()` resolves compatible ledgers per `(voucher_type, role)` from `snapshot["ledgers"]` using ordered group-preference tiers (`Purchase Accounts` before `Direct/Indirect Expenses` for Purchase; `Indirect/Direct Expenses` before `Purchase Accounts` for Payment; `Sales Accounts` before `Incomes` for Sales; `Indirect/Direct Incomes` before `Sales Accounts` for Receipt):
- Explicit `counter_ledger_override` → mapped via 5-tier `map_ledger_name()`.
- Hint-term match (line item description or charge label) → 5-tier `map_ledger_name()` + keyword token overlap (`FUZZY_REVIEW` on unique meaningful keyword hit).
- 1 ledger in preferred non-adjustment pool → `MATCHED`.
- >1 ledgers in pool → `AMBIGUOUS` (`matched_ledger=None`, `requires_human_approval=True`, candidates exposed in UI).
- 0 compatible ledgers → `UNMATCHED` (`requires_human_approval=True`) with explicit warning.

---

## 5. GST Mapping Behaviour
`resolve_gst_ledger()` resolves against `Duties & Taxes` ledgers (`is_group_compatible(..., "tax", ancestors)`):
- Checks human-approved mappings first.
- Filters by tax type (`CGST`, `SGST`/`UTGST`, `IGST`, `CESS`, `TCS`) or `gst_duty_head`.
- Excludes opposite direction (`Output` excluded on `Purchase`/`Debit Note`; `Input` excluded on `Sales`/`Credit Note`) and prefers explicit matching direction (`Input` / `Output`) when present.
- Filters by `rate_pct` when available (excluding conflicting rate percentages).
- Returns `MATCHED` only when **exactly 1** ledger matches; returns `AMBIGUOUS` when multiple match and `UNMATCHED` when none match.

---

## 6. Frontend Changes
- **[static/index.html](file:///c:/Voucher%20extration/static/index.html):** Added `#accCounterSelect` in Screen 4 Transaction Details.
- **[static/app.js](file:///c:/Voucher%20extration/static/app.js):**
  - `_resetAccOverrides()` clears stale `userSet` flags when switching transactions.
  - `prepareSelectedAccounting()` sends `counter_ledger_override`, populates `#accCounterSelect` with `compatible_counter_ledgers`, and renders `validation_errors`, `unresolved_warnings`, and `validation_warnings` in `#accWarnings`.
  - `renderAccLedgerTable()` displays `MATCHED`, `FUZZY_REVIEW`, `AMBIGUOUS`, `UNMATCHED`, and `INCOMPATIBLE_GROUP` badges, mapping reason hints, clickable alternative candidate chips (`.acc-alt-pick`), and `Mismatch Blocked` state when `arithmetic_blocked` is true.

---

## 7. New Test Cases (`tests/test_accounting_prep.py`)
All 16 new scenario tests passed:
1. `test_01_purchase_client_company_different_ledger_names` — PASSED
2. `test_02_sales_client_company_different_ledger_names` — PASSED
3. `test_03_expense_payment_with_cash_ledger` — PASSED
4. `test_04_payment_with_bank_ledger` — PASSED
5. `test_05_receipt_with_bank_ledger` — PASSED
6. `test_06_contra_between_cash_and_bank` — PASSED
7. `test_07_purchase_with_cgst_and_sgst` — PASSED
8. `test_08_sales_with_cgst_and_sgst` — PASSED
9. `test_09_purchase_with_igst` — PASSED
10. `test_10_ambiguous_gst_ledger_mapping` — PASSED
11. `test_11_freight_and_additional_charges` — PASSED
12. `test_12_discount_balanced` — PASSED
13. `test_13_round_off_positive_and_negative` — PASSED
14. `test_14_arithmetic_mismatch_blocks_unbalanced_entries` — PASSED
15. `test_15_no_compatible_counter_ledger_returns_unresolved` — PASSED
16. `test_16_client_company_gstin_passed_into_interpretation` — PASSED

---

## 8. Full Regression Test Results
```powershell
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
- **Total:** **74 passed, 0 failed, 0 errors, 0 skipped** in **7.99s**
  - `test_accounting.py`: 9 passed
  - `test_accounting_prep.py`: 16 passed
  - `test_benchmark.py`: 7 passed
  - `test_dashboard_and_recovery.py`: 3 passed
  - `test_grouper.py`: 6 passed
  - `test_grouping_controls_and_review.py`: 4 passed
  - `test_mapper.py`: 4 passed
  - `test_pipeline.py`: 14 passed
  - `test_review.py`: 3 passed
  - `test_transaction_grouping.py`: 8 passed
- `node --check static\app.js` → exited `0`.
- `Select-String` check confirmed zero occurrences of `"Test Purchases"`, `"Test Sales"`, `"Test Office Expenses"`, or `"Test Service Income"` in `app.py` and `engine/accounting_prep.py`.

---

## 9. Remaining Limitations (Deferred to Task 3 / Later Phases)
- **Confirmation Safety Gates (`Task 3`):** `POST /api/accounting/confirm` still allows confirming blank dates or unreviewed / `UNMATCHED` / `AMBIGUOUS` rows if manually edited — enforcement of confirmation gates and post-merge transaction consolidation (`consolidate_transaction_pages()`) belongs to **Task 3**.
- **Bill-Wise & Inventory (`Phase 4`):** `BILLALLOCATIONS.LIST` and `ALLINVENTORYENTRIES.LIST` are out of scope pending client confirmation.

---

## 10. Live Tally Voucher Confirmation
**Confirmed:** Zero live TallyPrime connections or voucher imports were executed during this task. All tests ran against synthetic `MasterSnapshot` fixtures and temporary directories.
