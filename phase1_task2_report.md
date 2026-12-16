# Phase 1, Task 2 — Manual Grouping Controls & Review Error Handling Report

**Date:** 2026-12-16  
**Baseline before Task 2:** 51 passed, 0 failed, 0 errors  
**Result after Task 2:** **55 passed, 0 failed, 0 errors, 0 skipped**

---

## 1. Files Modified & Created
| File | Purpose |
|---|---|
| `static/index.html` | Added `#groupingMsg`, `#splitConfirmPanel` (`#splitAfterSelect`, `#splitPreviewLeft`, `#splitPreviewRight`, `#btnConfirmSplit`, `#btnCancelSplit`), `#groupPageControls` (`#groupPagesList`), and `#revFeedback`; bumped asset cache-busters to `?v=20261216`. |
| `static/styles.css` | Added `.alert-success`, `.group-panel`, `.group-panel-head`, `.group-page-row`, `.split-preview-grid`, and `.split-preview-box`. |
| `static/app.js` | Implemented Split, Move Page, Reorder Pages, Merge refresh + validation, Upload/Review page & doc navigation, and strict `res.ok` / `try-catch` error handling in `saveReviewCorrections()`. |
| `tests/test_grouping_controls_and_review.py` | Created 4 new API + Node VM frontend JS tests covering Split, Move, Reorder, invalid grouping calls, correction save success/failure, and original OCR preservation. |

No changes were made to OCR prompts, model config, Tally XML integration, `ledger_mapper.py`, `accounting.py`, or `transaction_grouping.py`.

---

## 2. Implementation Details

### A. Split Voucher (`POST /api/vouchers/{voucher_id}/split`)
- Wired `btnSplitVoucher` to `openSplitPanel()` in [app.js](file:///c:/Voucher%20extration/static/app.js).
- `#splitConfirmPanel` lets the user choose `split_after_index` (`0 .. pages.length - 2`), displays a live two-column preview of **Group 1** and **Group 2** pages via `updateSplitPreview()`, and requires clicking **Confirm Split** (`confirmSplitVoucher()`).
- Validates `res.ok`, syncs active groups from `GET /api/vouchers` via `syncUploadedGroupsFromServer()`, selects the first split group, and renders `#groupingMsg` success/error banners.

### B. Move Page (`POST /api/vouchers/move-page`)
- Implemented `renderGroupPageControls()` and `moveSelectedPageToTarget()` in [app.js](file:///c:/Voucher%20extration/static/app.js).
- Each page row inside `#groupPagesList` shows a destination voucher dropdown (`.move-target-sel`) containing only other active groups and a **Move Page** button.
- Blocks moving when no other group exists or source == target, validates `res.ok`, refreshes affected groups from `GET /api/vouchers`, and reports clear success/error feedback.

### C. Reorder Pages (`POST /api/vouchers/{voucher_id}/reorder`)
- Implemented `reorderSelectedVoucherPage(fromIdx, toIdx)` with `↑` and `↓` buttons on each page row inside `#groupPagesList`.
- Validates bounds client-side before sending `{ new_order }`, validates `res.ok`, updates `currentPageIdx`, refreshes from `GET /api/vouchers`, and preserves page IDs and preview selection.
- Also wired `#btnPrevPage` / `#btnNextPage` (Upload preview), `#btnPrevDoc` / `#btnNextDoc`, and `#btnDocPrevPage` / `#btnDocNextPage` (Extraction & Review viewer), and fixed `#btnMergeSelected` to validate `res.ok` and refresh from the server.

### D. Extraction Review Save Error Handling (`saveReviewCorrections`)
- Updated `saveReviewCorrections(markReviewed)` in [app.js](file:///c:/Voucher%20extration/static/app.js):
  - Disables **Save Changes** and **Mark Reviewed** during the request and restores them in `finally`.
  - Wraps `fetch(...)` in `try/catch` and validates `res.ok`.
  - On HTTP error or network exception, displays the error in `#revFeedback` (`.alert-error`) and `#globalAlert` without showing any false success or overwriting unsaved edits.
  - On success, preserves the currently reviewed document selection (`loadReviewBatchDocs(revBatchId, docId)`) and displays `.alert-success` in `#revFeedback`, while `save_document_corrections()` preserves the original `extracted` payload immutably.

---

## 3. Test Execution Results

### New Tests (`tests/test_grouping_controls_and_review.py`)
```powershell
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe -m pytest tests/test_grouping_controls_and_review.py -v
```
- `test_correction_save_success_failure_and_original_ocr_preservation` — **PASSED**
- `test_split_reorder_move_and_invalid_operations` — **PASSED**
- `test_frontend_js_split_move_reorder_and_review_error_handling` (Node `vm` execution of `static/app.js`) — **PASSED**
- `test_index_html_has_required_controls` — **PASSED**
- **Result:** **4 passed in 2.32s**

### Full Regression Suite (`tests/`)
```powershell
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```
- **Total:** **55 passed, 0 failed, 0 errors, 0 skipped** in **47.65s** (`test_accounting.py`: 9, `test_benchmark.py`: 7, `test_grouper.py`: 6, `test_grouping_controls_and_review.py`: 4, `test_mapper.py`: 4, `test_pipeline.py`: 14, `test_review.py`: 3, `test_transaction_grouping.py`: 8).

### Syntax Check
- `node --check static\app.js` → `JS_SYNTAX_OK`

---

## 4. Remaining Limitations
- **Real Browser E2E Testing:** `playwright` is not installed in `.venv`; frontend JS was verified through `node --check`, HTML assertions, `TestClient` API integration tests, and a Node `vm` harness over `static/app.js` rather than live Chromium DOM automation (planned for Phase 2).
- **Pre-Extraction vs Post-Extraction Scope:** Manual Split/Move/Reorder controls operate on the active pre-extraction upload queue (`GET /api/vouchers`, `status == "uploaded"`) cleanly; syncing post-extraction batch manifests after group edits remains a Phase 1 Task 3 / Phase 2 item.
