# Accounting Preparation Module — Technical Audit Report

**Audit Date:** 2026-12-16  
**Scope:** Strictly read-only technical audit of Accounting Preparation across `engine/accounting.py`, `tally_integration_poc/ledger_mapper.py`, `app.py`, `static/app.js`, `static/index.html`, `engine/transaction_grouping.py`, and `tally_integration_poc/idempotency.py`.  
**Safety Compliance:** Zero source files, configurations, test fixtures, or Tally records were modified. All 13 scenarios were evaluated via isolated temporary-directory simulation (`TestClient` + mocked snapshot); **no live TallyPrime imports or connections were run during this audit.**

---

## 1. Executive Summary
The Accounting Preparation module has a **strong deterministic interpretation core** (`engine/accounting.py`: `Decimal`-based math, Indian amount-in-words parsing, GSTIN checksum validation, multi-rate tax extraction, and arithmetic reconciliation) and a **well-structured 5-tier ledger mapper** (`tally_integration_poc/ledger_mapper.py`).

However, the **integration glue between interpretation, ledger mapping, UI validation, and confirmation** (`app.py` `api_accounting_prepare` / `api_accounting_confirm` and `static/app.js`) is **currently prototype-grade and NOT safe for real client companies** due to several critical defects discovered in this audit:
1. **Hardcoded `Voucher OCR Demo` counter-ledger defaults** (`"Test Purchases"`, `"Test Sales"`, `"Test Office Expenses"`, `"Test Service Income"`) in `app.py:1063`.
2. **`INCOMPATIBLE_GROUP` bug on Payment & Receipt settlement accounts** (`Test Bank` / `Cash` mapped with `role="party"` instead of `role="settlement"`).
3. **Unbalanced Dr/Cr generation** in `api_accounting_prepare` when `round_off`, `additional_charges`, `discounts`, or `taxable_amt + tax_sum != total_amount` occur.
4. **Missing confirmation safety gates**: `POST /api/accounting/confirm` and `confirmAccountingReady()` allow `ready_for_tally=True` with **unreviewed OCR documents**, **blank/invalid dates**, **`Unknown` voucher types**, and **`UNMATCHED` / `AMBIGUOUS` / `FUZZY_REVIEW` / `INCOMPATIBLE_GROUP` ledgers**.
5. **Unwired transaction consolidation**: `consolidate_transaction_pages()` is imported in `app.py:55` but never invoked on grouped vouchers before accounting preparation, causing unconsolidated Inward Checklist + Invoice pairs to inherit the Inward Checklist date instead of the Primary Invoice date.
6. **Client GST tax-ledger mismatch**: `api_accounting_prepare` passes `"CGST"` / `"SGST"` literally to `map_ledger_name()`, which scores below `fuzzy_threshold=0.78` against real-world names such as `"Input CGST"`, `"Output CGST @ 9%"`, or `"CGST Input"`.

---

## 2. Existing Accounting Preparation Implementation

| Component | File & Function | Responsibility & Current State |
|---|---|---|
| **Accounting Interpretation & Validation** | `engine/accounting.py` → `interpret_and_validate_accounting()`, `_flatten_doc()`, `_parse_tables()`, `_classify_voucher_provisional()` | Parses dates, invoice/ref numbers, seller/buyer/counterparty names & GSTINs, line items, taxes, charges, discounts, round-off, and amount-in-words using `Decimal`; performs GSTIN checksum and arithmetic reconciliation. Leaves `dr_cr_status="unconfirmed_pending_client_rules"` and `ledger_entries=[]` intentionally. |
| **Ledger Mapping Engine** | `tally_integration_poc/ledger_mapper.py` → `map_ledger_name()`, `is_group_compatible()`, `load_approved_mappings()`, `save_approved_mapping()` | 5-tier lookup (`exact_name` → `normalized_name` → `approved_mapping` → `fuzzy_match` → `UNMATCHED`/`AMBIGUOUS`/`INCOMPATIBLE_GROUP`) against synced Tally `MasterSnapshot`. |
| **Accounting API** | `app.py` → `api_accounting_transactions()`, `api_accounting_prepare()`, `api_accounting_confirm()` | Lists batch documents, runs `interpret_and_validate_accounting()`, builds candidate Dr/Cr `ledger_rows` with `map_ledger_name()`, validates `abs(dr_sum - cr_sum) <= 0.01`, computes `VOCR-` UID, and writes `data/accounting_prep/<bid>__<fid>.json`. |
| **Accounting UI (Screen 4)** | `static/index.html` (`#screen-accounting`) & `static/app.js` → `loadAccountingTransactions()`, `prepareSelectedAccounting()`, `renderAccLedgerTable()`, `confirmAccountingReady()` | Displays Transaction selector, Voucher Type, Date, Party, Ref, Narration, datalist-backed Ledger Mapping table (`Ledger \| Group \| Debit \| Credit \| Mapping Status`), Dr/Cr totals, and `Confirm Ready for Tally`. |
| **Idempotent Tally XML Bridge** | `app.py` → `api_tally_queue()`, `api_tally_import()`, `api_tally_verify()`; `tally_integration_poc/idempotency.py` → `compute_voucher_uid()`, `build_voucher_xml_with_marker()`, `submit_voucher_idempotent()` | Consumes `data/accounting_prep/*.json`, generates `<ENVELOPE>` XML with `<REFERENCE>` `VOCR-<12hex>` marker and `OBJVIEW="Accounting Voucher View"` for Purchase/Sales/Debit Note/Credit Note, and tracks state in `idempotency_store.json`. |

---

## 3. Complete Accounting Data Flow

1. **Corrected OCR Data → Input Selection:**
   - `app.py:api_accounting_transactions()` (`L999–1027`) reads `res.get("corrected_extracted") or res.get("extracted")` for every item in the batch (does **not** filter out unreviewed `review_required` items).
   - `app.py:api_accounting_prepare()` (`L1038`) selects `doc = res.get("corrected_extracted") or res.get("extracted")`.
2. **Transaction Grouping & Consolidation:**
   - `engine/transaction_grouping.py:consolidate_transaction_pages()` (`L457`) produces `primary_role` + `supporting_documents[]`.
   - **Gap:** `consolidate_transaction_pages` is imported in `app.py:55` but never called when saving merged/confirmed voucher groups into batch results. `_flatten_doc()` (`engine/accounting.py:273`) handles `supporting_documents` cleanly if present, otherwise flattens all `pages[]` sequentially (`L281–292`).
3. **Accounting Interpretation (`engine/accounting.py:interpret_and_validate_accounting`, `L581–866`):**
   - **Voucher Type Identification:** `_classify_voucher_provisional()` (`L529–578`) compares `seller_name`/`seller_gstin` and `buyer_name`/`buyer_gstin` against `client_company_name` (sourced in `app.py:1043` from `(snap or {}).get("company_name") or tally_cfg.get("company_name")`) and `client_company_gstin` (`os.getenv("CLIENT_COMPANY_GSTIN", "")`). Note: `MasterSnapshot` does **not** pass `company_gstin` into `interpret_and_validate_accounting()` (`app.py:1041–1044`). Without client match on an Invoice, returns `"Unknown"`.
   - **Transaction Date:** Collects valid dates via `normalize_date_str()` into `dates_found[]`; picks `dates_found[0]` (`L794`) and warns if missing or multiple dates exist.
   - **Party Ledger Identification:** Picks `counterparty_name` based on `party_role_provisional` (`client_is_buyer` → `seller_name`, `client_is_seller` → `buyer_name`, else `seller_name or generic_party or buyer_name`). In `app.py:1047–1053`, uses `payload.party_ledger_override or counterparty_name or seller_name or buyer_name`.
   - **Purchase / Sales / Expense / Income Mapping:** `app.py:1060–1064` sets `counter_role` (`expense_or_purchase`, `income_or_sales`, or `settlement` for `Contra`), then **hardcodes** `counter_raw` to `"Test Purchases"`, `"Test Sales"`, `"Test Office Expenses"`, or `"Test Service Income"` unless `counter_ledger_override` is sent (and `static/app.js` never exposes or sends `counter_ledger_override`).
   - **CGST / SGST / IGST:** `_detect_tax_type()` (`engine/accounting.py:313–329`) + `_dedupe_tax_lines()` (`L516–526`) extract `TaxLine(tax_type, rate_pct, amount)` for `CGST`, `SGST`, `IGST`, `CESS`, `TCS`. `app.py:1078–1094` maps each `tl.tax_type` using `map_ledger_name(..., role="tax")`.
   - **Debit & Credit Entries:** `app.py:1075–1094` splits into two branches: `(Purchase, Payment, Debit Note)` → Dr `counter` + Dr `tax_lines`, Cr `party`; `else` `(Sales, Receipt, Contra, Journal, Credit Note, Unknown)` → Dr `party`, Cr `counter` + Cr `tax_lines`.
   - **Total Amount Validation:** `engine/accounting.py:760–789` reconciles `subtotal_taxable + total_tax + total_charges - total_discount + round_off == total_amount` within `ACCOUNTING_RECON_TOLERANCE` (`0.50` default), and `parse_indian_amount_in_words()` cross-checks `amount_in_words`.
   - **Narration & Reference Numbers:** `engine/accounting.py` extracts `voucher_number` and `reference_number`; `static/app.js:1133–1134` defaults `#accRef` from `voucher_number || reference_number || invoice_number` and `#accNarration` from `"<VoucherType> - <Party>"`.
4. **Prepared Voucher Persistence & Tally Import:**
   - `static/app.js:confirmAccountingReady()` (`L1182–1212`) converts `debit > 0` to `is_deemed_positive="Yes"`, `amount=-debit` and `credit > 0` to `is_deemed_positive="No"`, `amount=+credit`, and POSTs to `/api/accounting/confirm`.
   - `app.py:api_accounting_confirm()` (`L1116–1163`) validates balance, computes deterministic `voucher_uid` (`VOCR-<12hex>`), and saves `data/accounting_prep/<bid>__<fid>.json` with `ready_for_tally=True`.
   - `app.py:api_tally_import()` (`L1185–1222`) submits ready records through `submit_voucher_idempotent()`.

---

## 4. Supported Voucher Scenarios (Isolated Temp-Dir Simulation Results)
Executed against a mocked `MasterSnapshot` (`Voucher OCR Demo` + `Input CGST`, `Input SGST`, `Alpha Traders`, `Alpha Trader`) using `TestClient(app_mod.app)` with zero live Tally calls:

| # | Scenario | Support Status | Expected Entries | Actual Observed Behaviour (`POST /api/accounting/prepare`) | Validation & Risk |
|---|---|---|---|---|---|
| 1 | Simple Purchase | **Supported** | Dr Purchase 1000 / Cr Supplier 1000 | `vtype=Purchase date='20260402' dr=1000 cr=1000 bal=True`, `Test Purchases (MATCHED)`, `Test Supplier A (MATCHED)` | Fails on client company without `"Test Purchases"` ledger |
| 2 | Simple Sales | **Supported** | Dr Customer 1500 / Cr Sales 1500 | `vtype=Sales date='20260402' dr=1500 cr=1500 bal=True`, `Test Customer A (MATCHED)`, `Test Sales (MATCHED)` | Fails on client company without `"Test Sales"` ledger |
| 3 | Expense / Payment | **Partial (Bug)** | Dr Expense 500 / Cr Bank 500 | `vtype=Payment dr=500 cr=500 bal=True`, `Test Office Expenses (MATCHED)`, `Test Bank (INCOMPATIBLE_GROUP)` | `role="party"` rejects `Bank Accounts` under `GROUP_COMPATIBILITY[("payment","party")]` |
| 4 | Receipt | **Partial (Bug)** | Dr Bank 1000 / Cr Income 1000 | `vtype=Receipt dr=1000 cr=1000 bal=True`, `Test Bank (INCOMPATIBLE_GROUP)`, `Test Service Income (MATCHED)` | `role="party"` rejects `Bank Accounts` under `GROUP_COMPATIBILITY[("receipt","party")]` |
| 5 | Purchase with GST | **Partial** | Dr Purchase 1700 + Dr CGST 153 + Dr SGST 153 / Cr Supplier 2006 | `vtype=Purchase date='20250820' dr=2006 cr=2006 bal=True`; `CGST` & `SGST` both `UNMATCHED` despite `Input CGST`/`Input SGST` in snapshot | Literal `"CGST"` fails fuzzy threshold against `"Input CGST"` / `"CGST @ 9%"` |
| 6 | Sales with GST | **Partial** | Dr Customer 1180 / Cr Sales 1000 + Cr CGST 90 + Cr SGST 90 | `vtype=Sales date='20260402' dr=1180 cr=1180 bal=True`; `CGST` & `SGST` both `UNMATCHED` | Same GST ledger naming gap; UI still allows Confirm! |
| 7 | Unmatched Party Ledger | **Partial (Safety Gap)** | Block confirm until mapped | `Unknown Vendor Pvt Ltd` flagged `UNMATCHED`, **but `POST /api/accounting/confirm` returned `200 ready_for_tally`** | Confirm endpoint & UI do not block `UNMATCHED` ledgers |
| 8 | Ambiguous Ledger Mapping | **Partial (Safety Gap)** | Block confirm until chosen | `"Alpha Trade"` flagged `AMBIGUOUS` (`Alpha Traders` vs `Alpha Trader`), **not blocked on confirm** | Needs explicit candidate-picker UI + confirm guard |
| 9 | Debit/Credit Mismatch (`100+9+9 != 125`) | **Partial (Bug)** | Flag mismatch & balance cleanly or block | `validation_errors=['Arithmetic mismatch...']`, **but `api_accounting_prepare` output `dr=143.0 cr=125.0 bal=False`** | Fallback set `base_amt=total_amount` (125) AND still added tax rows (18) |
| 10 | Missing Transaction Date | **Partial (Safety Gap)** | Warn and block Tally confirm | `date=''`, `validation_warnings=['Missing or unparsed voucher_date']`, **but `confirm` returned `200 ready_for_tally`** | Blank date will fail in Tally XML import later |
| 11 | Supporting Doc w/ Duplicate Total | **Supported (if consolidated)** / **Risk (if not)** | Single ₹2,006 entry, invoice date `20250820` | Consolidated via `consolidate_transaction_pages`: `date='20250820' dr=2006 cr=2006`. Unconsolidated merged pages: **`date='20250910'` (Inward Checklist date)** | `consolidate_transaction_pages` is not yet hooked into post-merge/confirm batch results |
| 12 | Bill-Wise Allocation | **Not Implemented** | `<BILLALLOCATIONS.LIST>` when `ISBILLWISEON=Yes` | Not parsed, stored, or emitted in `build_voucher_xml_with_marker()` | *(Note: Confirm with client if bill-wise is enabled on client ledgers)* |
| 13 | Inventory Transaction | **Not Implemented** | Stock item/unit mapping + `ALLINVENTORYENTRIES.LIST` | `engine/accounting.py` parses `line_items` (desc, qty, unit, rate, HSN), but `app.py` and `idempotency.py` only emit `Accounting Voucher View` ledger entries | *(Note: Confirm with client if Accounting-only vs Item Invoice mode is used)* |

---

## 5. Missing and Partially Supported Features

### Partially Supported
- **Voucher type identification & mapping:** Handles Purchase/Sales/Payment/Receipt/Contra/Journal/Debit Note/Credit Note provisionally, but relies on `client_company_name` (`MasterSnapshot.company_name`) without passing `company_gstin`, and `api_accounting_prepare` skips `Contra` settlement/counter mapping.
- **Purchase, Sales, Expense & Income ledger mapping:** Hardcoded `"Test Purchases"` / `"Test Sales"` / `"Test Office Expenses"` / `"Test Service Income"` in `app.py:1063` instead of dynamic role-compatible selection from synced `snapshot["ledgers"]`.
- **GST handling (CGST, SGST, IGST):** Interpreted accurately in `engine/accounting.py`, but `api_accounting_prepare` does not resolve tax ledgers by rate, input/output direction (`Purchase` vs `Sales`), or token containment against client `Duties & Taxes` ledgers, nor does it surface rate/GSTIN mismatches as blocking errors.
- **Round-off, additional charges, and discounts:** Extracted accurately in `engine/accounting.py` (`charges`, `discounts`, `round_off`), **but completely omitted from `ledger_rows` in `app.py:1066–1095`**.
- **Narration, reference, and date handling:** UI/API accepts blank dates and shows warnings only in `accWarnings` (ignores `validation_errors`!).
- **Missing or ambiguous ledger handling & review gate:** Flags `UNMATCHED`/`AMBIGUOUS`/`FUZZY_REVIEW`/`INCOMPATIBLE_GROUP`, but neither `static/app.js` nor `app.py:api_accounting_confirm()` prevents confirming unreviewed docs or unresolved ledgers; `save_alias_*` is also unused by UI.

### Not Implemented *(Confirm Client Requirement Before Building)*
- **Bill-wise allocation (`BILLALLOCATIONS.LIST`):** Needed only if client parties have `ISBILLWISEON = Yes` in TallyPrime.
- **Inventory / Stock item mapping (`ALLINVENTORYENTRIES.LIST`, units, godowns):** Needed only if client posts Item Invoices / Stock Journals rather than Accounting Voucher View.

---

## 6. Accounting Correctness and Safety Risks
1. **Unmatched/Unvalidated Confirmation Bypass (`app.py:1116–1163`, `static/app.js:1169`):** Confirmed by Scenario 7 & 10 returning `HTTP 200 ready_for_tally` with `voucher_date=""` and non-existent ledger `"Unknown Vendor Pvt Ltd"`.
2. **Unreviewed OCR Documents Allowed (`app.py:1009–1026`, `app_settings.json`):** `require_review_before_accounting` preference exists in `/api/settings` (`app.py:1101`) but is never enforced in `/api/accounting/prepare` or `/api/accounting/confirm`.
3. **Validation Errors Dropped in UI (`static/app.js:1140–1141`):** Screen 4 renders `accounting.validation_warnings`, **but ignores `accounting.validation_errors`** (GSTIN checksum failures, arithmetic mismatches, amount-in-words mismatches, missing total)!
4. **Hardcoded Demo Ledger Dependency (`app.py:1063`):** Breaks compatibility when switching to any client TallyPrime company.
5. **Payment/Receipt Bank/Cash Rejection (`app.py:1058–1060`):** `Bank Accounts` / `Cash-in-Hand` classified as `INCOMPATIBLE_GROUP` when passed with `role="party"`.
6. **Stale User Override State in UI (`static/app.js:1117–1118`):** `prepareSelectedAccounting()` checks `$("accVoucherType").dataset.userSet` / `$("accParty").dataset.userSet`, which are neither set nor cleared on transaction switch in `app.js`.
7. **Positive Protections Verified Intact:**
   - Debit = Credit balance check enforced on `/api/accounting/confirm` (`400` if unbalanced).
   - Original `extracted` OCR data preserved untouched alongside `corrected_extracted`.
   - `consolidate_transaction_pages` + `_flatten_doc` prevent supporting-doc duplicate totals when consolidated.
   - `submit_voucher_idempotent` (`VOCR-` UID + file lock + Day Book verification) protects import retries against duplicates.

---

## 7. Test Results
- **Existing accounting test suite (`tests/test_accounting.py`):** **9 passed, 0 failed, 0 errors** (verified in prior task baseline; offline/mocked — no live Tally tests run here).
- **Isolated Accounting Preparation Audit Simulation (12 scenarios above via `TestClient` + temp dir):**
  - Passed cleanly: Scenarios 1 (`Simple Purchase`), 2 (`Simple Sales`), 11 (`Consolidated Supporting`).
  - Revealed defects: Scenarios 3 & 4 (`INCOMPATIBLE_GROUP` on `Test Bank`), 5 & 6 (`UNMATCHED` GST ledgers), 7 & 8 & 10 (`confirm` allowed unvalidated/unmatched/blank-date vouchers), 9 (Dr/Cr `143 != 125`), 11b (unconsolidated date priority).

---

## 8. Client-Specific Requirements to Confirm
Before extending Accounting Preparation beyond core Accounting Voucher View, confirm with the client:
1. **Accounting-only vs Inventory mode:** Does the client enter purchase/sales in Accounting Voucher View or Item Invoice mode (requiring `StockItem` / `Unit` masters)?
2. **Bill-wise accounting (`ISBILLWISEON`):** Do their Sundry Creditors / Debtors in TallyPrime require New Ref / Agst Ref bill allocations on Purchase/Sales/Payment/Receipt?
3. **GST Ledger Structure:** What are their exact CGST/SGST/IGST ledger naming conventions (e.g., separate `Input CGST 9%` / `Output CGST 9%` vs single `CGST`)?
4. **Default Expense/Purchase/Sales Ledgers:** Should purchases map to one default ledger per company or per HSN/item category?
5. **Voucher Numbering:** Automatic vs Manual (and whether Educational Mode date rules apply in UAT only).

---

## 9. Recommended Implementation Order (Phase 2)
1. **Task 2 — Fix Core Accounting Preparation Bugs & Client Compatibility (`app.py`, `static/app.js`):**
   - Remove hardcoded `"Test Purchases"` / `"Test Sales"` / `"Test Office Expenses"` / `"Test Service Income"`; pick compatible counter-ledgers dynamically from `snapshot["ledgers"]` (plus UI dropdown for counter-ledger selection).
   - Fix `Payment`/`Receipt`/`Contra` roles (`settlement` vs `party`) and `round_off` / `charges` / `discounts` / mismatched-subtotal Dr/Cr balancing.
   - Improve GST tax ledger matching (`Input`/`Output` + `CGST`/`SGST`/`IGST` + rate % scoring over `Duties & Taxes` group).
   - Pass `company_gstin` from `MasterSnapshot` into `interpret_and_validate_accounting()`.
2. **Task 3 — Confirmation Safety Gates, Review Enforcement & Consolidation Hook (`app.py`, `static/app.js`):**
   - Enforce `review_status` gate when `require_review_before_accounting` is enabled, surface `validation_errors` in Screen 4, validate `voucher_date` (`YYYYMMDD`), valid `voucher_type != "Unknown"`, and block `confirm` unless every ledger row is resolved (`MATCHED` or explicitly human-approved with alias saving via `save_alias_*`).
   - Run `consolidate_transaction_pages()` automatically on multi-page grouped vouchers before accounting prep.
3. **Task 4 — End-to-End OCR-to-Tally & Browser Verification (`Voucher OCR Demo`):**
   - Live UAT against open TallyPrime 7.1 + timeout/ambiguous recovery UI (`/api/tally/recover`).
4. **Phase 4 (Conditional on Client Confirmation):** Bill-wise `BILLALLOCATIONS.LIST` and Inventory `ALLINVENTORYENTRIES.LIST`.

---

## 10. Test Cases and Acceptance Criteria for Next Tasks
- **AT1:** Switching `MasterSnapshot` from `Voucher OCR Demo` to a simulated client company (`Acme Pvt Ltd` with `"Purchase Local"`, `"Input CGST 9%"`, `"Input SGST 9%"`) prepares balanced Purchase/Sales entries with zero references to `"Test *"` ledgers.
- **AT2:** Payment & Receipt vouchers map Bank/Cash ledgers under `role="settlement"` (`MATCHED`) rather than `INCOMPATIBLE_GROUP`.
- **AT3:** Invoices with `round_off`, `discount`, `freight`, or arithmetic mismatch never produce unbalanced Dr/Cr proposals, and arithmetic mismatch blocks auto-confirmation until corrected.
- **AT4:** `POST /api/accounting/confirm` rejects (`400`) unreviewed documents (when enforced), blank/invalid `voucher_date`, `voucher_type="Unknown"`, and `UNMATCHED`/`AMBIGUOUS`/`FUZZY_REVIEW`/`INCOMPATIBLE_GROUP` ledgers unless explicitly approved.
- **AT5:** Manual ledger correction in Screen 4 optionally persists an alias via `save_approved_mapping()` so the next invoice from that vendor auto-matches as `approved_mapping`.
- **AT6:** Merged Inward Checklist + Tax Invoice pairs automatically consolidate so `Primary Invoice` date and tax lines govern Accounting Preparation without duplicating ₹2,006.
