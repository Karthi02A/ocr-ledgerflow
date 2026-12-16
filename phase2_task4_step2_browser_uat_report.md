# Phase 2 – Task 4, Step 2: Browser UAT & Accounting Preparation Report

**Date:** 2026-12-16  
**Browser URL:** `http://127.0.0.1:8001` *(fresh FastAPI server PID `5824`; stale port `8000` PID `2192` left untouched)*  
**TallyPrime Endpoint:** `http://localhost:9000` (TallyPrime 7.1)  
**Active Tally Company:** `Voucher OCR Demo`  
**Test Data:** Clearly marked synthetic UAT Payment voucher (`uat_test_payment_voucher.jpg`, `Voucher No: UAT-PAY-001`, synthetic data only)

---

## 1. Settings & Live Tally Verification
- **Header Badges:** `Voucher OCR & Tally Import` | `#envModelBadge`: `gemini • gemini-3.5-flash-lite` | `#tallyConnBadge`: `Tally: Connected (Voucher OCR Demo)`
- **Test Connection (`#btnTestTallyConn`):** `#setTallyConnMsg` = `Connected! Open companies: Voucher OCR Demo`; `#setDiscoveredCompanies` & `#setTallyCompany` = `Voucher OCR Demo`.
- **Master Sync (`#btnSyncMasters`):** `#setSyncSummary` = `Synced 'Voucher OCR Demo' at 2026-12-16T07:03:27.756303+00:00: 28 groups, 9 ledgers, 24 voucher types, 0 stock items.`
- **Review Setting:** `#setRequireReview` = `true` (checked).

---

## 2. Upload, OCR Extraction & Review
- **Upload:** Uploaded synthetic `uat_test_payment_voucher.jpg` (`131,123 bytes`) via Screen 2 (`POST /api/files/upload-batch` `[200]`) -> Upload Queue `#1 uat_test_payment_voucher.jpg (1p)`.
- **Batch Extraction (`#btnStartBatch`):**
  - Batch ID: `b_f1468881`, Voucher/File ID: `v_0351412f`
  - Status: `completed`, Progress: `1 / 1` (`1 pages`), Latency: `7.42s` (`1663/699 tok`; prep `120.8ms | layout 5.6ms | ocr 7.3s`), Errors: `0`.
- **Extracted Fields (`mapped`):**
  - **header:** `Document Type = Payment Voucher`, `Voucher No = UAT-PAY-001`, `Company Name = Voucher OCR Demo`, `Voucher Date = 02-Apr-2026`
  - **details:** `Paid To / Account Name = Test Office Expenses`, `Payment Mode / Paid From = Cash`
  - **summary:** `Total Amount = 500.00`, `Amount in Words = Five Hundred Only`, `Narration = UAT test payment`, `Prepared By = UAT QA Tester (Synthetic Data Only)`
  - **line_items:** `Particulars / Expense Account = Test Office Expenses (UAT synthetic test payment)`, `Amount (INR) = 500.00`
- **Document Preview:** Image loaded in Screen 3 (`naturalWidth: 1000`, `naturalHeight: 720`, `Page 1 / 1`).
- **Mark Reviewed (`#btnMarkReviewed`):** `#revFeedback` = `Document marked as reviewed and corrections saved (original OCR preserved).`

---

## 3. Confirmation Safety Gate Verification
1. **Unreviewed Review-Gate Test (before `Mark Reviewed`):**
   - Selecting `b_f1468881 / v_0351412f` in Accounting Preparation triggered `POST /api/accounting/prepare` -> **HTTP `400 Bad Request`**.
   - `#accWarnings` & `#accLedgerBody` displayed: `Document review required before accounting: 'uat_test_payment_voucher.jpg' (status='extracted') must be marked as reviewed in Extraction & Review.`
   - `#accBalanceBadge`: `Blocked` (`badge-danger`); `#btnAccConfirm`: `disabled = true`.
2. **Pre-Override Validation Gate (when auto-detected as `Sales` — see Section 5):**
   - With `Test Office Expenses` (`Indirect Expenses`) under `Sales`, ledger mapping flagged `INCOMPATIBLE_GROUP`, blocking confirmation until corrected.

---

## 4. Live Master Mapping & Prepared Accounting Entries (`Voucher Type = Payment`)
After selecting `Voucher Type = Payment` and setting `#accNarration = UAT test payment`:

| Ledger | Tally Parent Group | Debit (₹) | Credit (₹) | Mapping Status | Reason |
|---|---|---:|---:|---|---|
| `Test Office Expenses` | `Indirect Expenses` | `500.00` | `0.00` | `MATCHED` | `Exact ledger name match under compatible group 'Indirect Expenses'.` |
| `Cash` | `Cash-in-Hand` | `0.00` | `500.00` | `MATCHED` | `Exact ledger name match under compatible group 'Cash-in-Hand'.` |

- **Transaction Details:** `Voucher Type = Payment`, `Voucher Date = 20260402`, `Party Ledger = Test Office Expenses`, `Counter / Settlement Ledger = Cash`, `Invoice / Reference No = UAT-PAY-001`, `Narration = UAT test payment`.
- **Totals & Status:** `#accTotalsLabel` = `Dr: 500.00 | Cr: 500.00` | `#accBalanceBadge` = `Balanced` (`badge-success`) | `#accWarnings` = empty | `#btnAccConfirm` enabled.
- **Prepared Persistence (`POST /api/accounting/confirm` `[200]`):** Saved [b_f1468881__v_0351412f.json](file:///c:/Voucher%20extration/data/accounting_prep/b_f1468881__v_0351412f.json) with deterministic `voucher_uid = VOCR-F942D06B3E02`, `ready_for_tally = true`.
- **Tally Import Queue (`GET /api/tally/queue` & Screen 5):**
  - New UAT row: `v_0351412f` (`VOCR-F942D06B3E02`) | `Payment` | `20260402` | `Test Office Expenses` | `500.00` | `READY` | `-` | `Eligible`.
  - Existing row `v_62f86a12` (`b_1a52f97a`, `VOCR-CD35FF5E9AE4`) and `8` POC records remain preserved untouched (`successfully_imported_vouchers = 0`, `poc_imported_vouchers = 8`).

---

## 5. Evidence & Discovered Defects

### Evidence
- Browser screenshot on Screen 5 (`Tally Import` showing `v_0351412f` `READY`): ![Tally Import Queue](file:///C:/Users/KARTHIKEYAN/.gemini/antigravity/brain/9b94cf44-5614-49f4-b8a1-ebbde5667281/uat_step2_tally_queue.png)
- Browser session recordings generated under subagent artifacts (`recording.mp4` through `recording_5.mp4`).

### Discovered Defects (Reported Without Code Edits)
1. **Voucher Type Classification Precedence Bug (`engine/accounting.py:547-568`, `_classify_voucher_provisional`):**
   - **Symptom:** When a `Payment Voucher` carries the client company's own header (`Company Name: Voucher OCR Demo`), OCR places `Company Name` into `seller_name`. `_classify_voucher_provisional()` checks `is_seller -> "Sales"` (lines `547-557`) **before** checking explicit voucher keywords (`"payment" in dt_l`, `"receipt" in dt_l`, `"contra" in dt_l`, `"journal" in dt_l`, `"debit note" in dt_l`, `"credit note" in dt_l` on lines `559-570`), causing `Payment Voucher` to auto-default to `Sales`.
   - **Recommended Fix (awaiting approval):** Check explicit non-invoice voucher document types (`Credit Note`, `Debit Note`, `Contra`, `Receipt`, `Payment`, `Journal`) **before** falling back to buyer/seller company matching (`Purchase`/`Sales`).
2. **Narration Pre-fill (`static/app.js`, `prepareSelectedAccounting`):**
   - **Symptom:** `#accNarration` always defaults to `"<VoucherType> - <Party>"` even when OCR extracted a `Narration` field (`"UAT test payment"`), requiring manual entry in `#accNarration`.
3. **Minor Accessibility / Browser Issues (DevTools):** `GET /favicon.ico [404]` on page load; `14` form fields missing associated `<label>` and `61` form elements missing `id`/`name` attributes.

---

## 6. Explicit Confirmation — Zero Tally Vouchers Imported
**Confirmed:** Neither `Import Selected`, `Import All Eligible`, nor `Verify in Tally` was executed in the browser or via API. Zero Tally vouchers were created, altered, or imported into `Voucher OCR Demo` during Phase 2 – Task 4 Step 2.
