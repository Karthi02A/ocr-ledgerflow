# Phase 1, Task 3 — Dashboard Performance, Data Accuracy & Batch Crash Recovery Report

**Date:** 2026-12-16  
**Baseline before Task 3:** 55 passed, 0 failed, 0 errors  
**Result after Task 3:** **58 passed, 0 failed, 0 errors, 0 skipped**

---

## 1. Files Modified & Created
| File | Purpose |
|---|---|
| `app.py` | Added fingerprint-validated Dashboard grouping cache (`_get_or_compute_grouping_report`, `invalidate_grouping_summary`), application-specific Tally imported voucher filtering, startup `recover_interrupted_batches` lifespan hook, and `POST /api/batches/{batch_id}/retry-interrupted`. |
| `engine/batch_queue.py` | Added `_recompute_batch_counts`, `_COMPLETED_ITEM_STATUSES`, per-item idempotency guard & atomic result writes (`_atomic_write_json`) in `_process_one_item`, queued-only filtering in `_run_batch_worker`, `recover_interrupted_batches()`, and `retry_interrupted_batch()`. |
| `engine/grouper.py` | Added `"interrupted"` to `VOUCHER_STATUSES` so crashed batch recovery can record interrupted voucher group status cleanly. |
| `static/app.js` | Added `"interrupted"` status badge mapping and **Retry Interrupted** button for interrupted batches on Dashboard. |
| `tests/test_dashboard_and_recovery.py` | Added 3 tests verifying Dashboard cache reuse + invalidation, application-only import counts (preserving POC records), and startup recovery + safe retry without rerunning completed docs. |

No OCR prompts, AI model configs, `ledger_mapper.py`, `accounting.py`, `transaction_grouping.py`, or Tally XML generation / `tally_integration_poc/output/idempotency_store.json` data were altered.

---

## 2. Dashboard Performance Changes
- Added `_compute_grouping_fingerprint(target_batch, active_groups)` and `_get_or_compute_grouping_report()` in [app.py](file:///c:/Voucher%20extration/app.py), persisting per-batch cached reports at `data/batches/<batch_id>/grouping_summary.json`.
- Repeated `GET /api/dashboard` calls verify the cheap fingerprint against current batch item statuses and active group metadata and reuse the saved grouping summary without calling `analyze_and_group_vouchers()`.
- Explicit `invalidate_grouping_summary()` calls are triggered on every mutating workflow endpoint: upload, clear-staged, batch start, retry-interrupted, merge, move-page, split, reorder, approve, auto-group, confirm-suggestion, correction save, and mark-reviewed.

---

## 3. Imported Count Correction
- In `api_dashboard()` ([app.py](file:///c:/Voucher%20extration/app.py)), `successfully_imported_vouchers` now filters `COMMITTED` states in `TALLY_IDEMPOTENCY_STORE` strictly to `voucher_uid` values registered in application preparation records (`data/accounting_prep/*.json`).
- Standalone POC records in `tally_integration_poc/output/idempotency_store.json` remain completely untouched and are counted separately under `metrics.poc_imported_vouchers`.

---

## 4. Batch Crash Recovery Design
- **Startup Recovery (`recover_interrupted_batches` via FastAPI `lifespan`):**
  - Scans `data/batches/b_*/manifest.json` for batches left in `status == "running"` without an active worker task.
  - Preserves items whose result JSON already exists on disk (promoting `"extracted"` / `"review_required"` cleanly, or `"failed"` if an error was saved).
  - Never marks unfinished `"queued"` / `"processing"` items as completed; marks them `"interrupted"` and sets `batch["status"] = "interrupted"` (or `"completed"` if all items already finished).
  - Appends a `startup_recovery` entry to `manifest.json["recovery_history"]`.
- **Safe Retry (`retry_interrupted_batch` / `POST /api/batches/{batch_id}/retry-interrupted`):**
  - Skips all already-completed items (`_COMPLETED_ITEM_STATUSES`) and promotes any valid saved result found on disk before re-queuing only `"interrupted"` items (`status = "queued"`).
  - `_run_batch_worker()` executes only `"queued"` items (skipping completed and non-retried failed items), and `_process_one_item()` enforces an idempotency check + `_atomic_write_json()` write so completed results are never rerun or duplicated.

---

## 5. Test Execution Results
- `node --check static\app.js` → `0` (valid syntax)
- `pytest tests/test_dashboard_and_recovery.py -v`:
  - `test_dashboard_counts_only_app_imported_vouchers_preserving_poc_records` — **PASSED**
  - `test_dashboard_reuses_grouping_cache_and_invalidates_on_change` — **PASSED**
  - `test_startup_recovery_and_safe_retry_without_rerunning_completed` — **PASSED**
- Full regression suite (`pytest tests/ -v --tb=short`):
  - **Total:** **58 passed, 0 failed, 0 errors, 0 skipped** in **8.36s**

---

## 6. Remaining Limitations
- Single-process in-memory `_TASKS` tracking assumes one `uvicorn` worker process (`--workers 1`); multi-process worker scaling will require a persistent job queue/DB in a later phase.
- Browser E2E DOM testing and Phase 2 OCR-to-Tally live workflow verification remain scheduled for Phase 2.
