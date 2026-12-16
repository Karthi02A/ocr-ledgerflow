# Phase 1, Task 1 — Test Infrastructure Restoration & Regression Baseline Report

**Date:** 2026-12-16  
**Scope:** Restore missing test fixtures, install `pytest` in `.venv`, and establish a green baseline across all seven `tests/` suites without modifying production OCR, accounting, frontend, or Tally integration code.

---

## 1. Environment & Dependency Changes
- **Existing `requirements.txt`:** Already listed `pytest>=8.0.0` (no changes to `requirements.txt` needed).
- **Virtual Environment Installation:**
  ```powershell
  .\.venv\Scripts\python.exe -m pip install "pytest>=8.0.0"
  ```
  - Installed `pytest-9.2.0` (with `colorama-0.4.6`, `iniconfig-2.3.1`, `packaging-26.4`, `pluggy-1.7.0`, `pygments-2.21.0`).
  - Verified with `.\.venv\Scripts\python.exe -m pytest --version` → `pytest 9.2.0`.

---

## 2. Missing Fixtures Resolved
Instead of duplicating or fabricating voucher images, the six legacy test files were updated to reference the two real scanned sample documents already present in `sample_vouchers/`:
- **Invoice fixture:** `sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg` (replaced missing `sample_vouchers/invoice.webp.jpg`)
- **Inward Checklist fixture:** `sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg` (replaced missing `sample_vouchers/inward_checklist.webp.jpg`)

Additionally:
- Created [sample_vouchers/benchmark_manifest.example.json](file:///c:/Voucher%20extration/sample_vouchers/benchmark_manifest.example.json) referencing the two existing `sample_vouchers/` images and three registered models (`gemini-3.5-flash-lite`, `gemini-3.8-flash`, `glm-ocr:latest`) for `tests/test_benchmark.py::TestBenchmarkScoring::test_sample_manifest_is_valid_and_files_exist`.

---

## 3. Files Modified & Created
| File | Change |
|---|---|
| `tests/test_accounting.py` | Updated 2 `invoice.webp.jpg` paths to `Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg`. |
| `tests/test_benchmark.py` | Updated `invoice.webp.jpg` path in `TestBenchmarkRunnerOffline` to `Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg`. |
| `tests/test_grouper.py` | Updated `inv_bytes` and `chk_bytes` paths in both test classes to the existing `_page-0004.jpg` and `_page-0003.jpg` files. |
| `tests/test_mapper.py` | Updated `sample_files` list to `_page-0004.jpg` and `_page-0003.jpg`. |
| `tests/test_pipeline.py` | Updated 3 `invoice.webp.jpg` paths to `_page-0004.jpg`. |
| `tests/test_review.py` | Updated `inv_bytes` / `checklist_bytes` paths and updated `test_unified_routes_and_security` to assert current `/` (`static/index.html` — `Voucher OCR & Tally Import`) and `/review` (`static/review.html`) routes while preserving all `400` security checks. |
| `sample_vouchers/benchmark_manifest.example.json` | Created manifest pointing to the two existing sample images. |

No production files in `app.py`, `engine/`, `static/`, or `tally_integration_poc/` were modified.

---

## 4. Test Execution Results

### Individual Suite Runs & Full Suite Run
Command:
```powershell
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe -m pytest tests/ -v --tb=short
```

| Test Suite | Passed | Failed | Errors | Skipped | Notes |
|---|---:|---:|---:|---:|---|
| `tests/test_accounting.py` | 9 | 0 | 0 | 0 | Accounting primitives, tolerance, GST, escalation |
| `tests/test_benchmark.py` | 7 | 0 | 0 | 0 | Presets, manifest, scoring, offline runner |
| `tests/test_grouper.py` | 6 | 0 | 0 | 0 | Duplicate detection, merge/split/move/reorder, upload API |
| `tests/test_mapper.py` | 4 | 0 | 0 | 0 | Snake_case, spatial mapping, bleed flags, preprocess/layout |
| `tests/test_pipeline.py` | 14 | 0 | 0 | 0 | Normalizer, JSON parsing, security IDs, mocked LLM clients |
| `tests/test_review.py` | 3 | 0 | 0 | 0 | Dynamic review, corrections, exports, routes & security |
| `tests/test_transaction_grouping.py` | 8 | 0 | 0 | 0 | TG1–TG9 grouping & confirmation tests |
| **TOTAL (`tests/`)** | **51** | **0** | **0** | **0** | **51 passed in 6.86s** |

---

## 5. Remaining Environment Notes (Out of Scope for Task 1)
- **Live TallyPrime POC Tests (`tally_integration_poc/test_idempotency.py`, `tally_integration_poc/test_ledger_mapper.py`):** Require TallyPrime 7.1 to be open with `Voucher OCR Demo` loaded on `http://localhost:9000` for their live read-only Day Book / Master Sync checks (`TC1` and `test_10_live_readonly_sync`).
- **Deprecation Warnings (non-blocking):** `pymupdf` (`typing.ByteString`), `starlette.testclient` (`httpx`), and Pillow `Image.getdata` in `engine/grouper.py:107` emit deprecation warnings but do not fail tests.
- **Browser E2E Tests:** Still pending in a later phase (all frontend checks in `tests/` use FastAPI `TestClient` + HTML/JS assertions).
