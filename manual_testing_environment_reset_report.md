# Manual Testing Environment Reset Report

## 1. Reset Summary

The **Voucher OCR & Tally Import** application and connected **TallyPrime 7.1 (Educational Mode)** company **Voucher OCR Demo** have been reset to a clean state for manual testing.

- **Application URL:** `http://127.0.0.1:8000` (started cleanly after stopping previous processes on ports 8000 and 8001; active uvicorn PID: `28276`)
- **TallyPrime Endpoint:** `http://localhost:9000`
- **Active Company:** `Voucher OCR Demo`
- **New Uploads / Voucher Imports Created During Reset:** None (0)

---

## 2. Application Data Cleared

Old runtime data and test runs were cleared from `data/` and the idempotency store was reset:

| Item | Before | After | Status |
|---|---|---|---|
| `data/batches/` | 3 batch dirs (`b_1a52f97a`, `b_79598cd8`, `b_f1468881`) | 0 items | Cleared |
| `data/accounting_prep/` | 3 prepared records | 0 items | Cleared |
| `data/uploads/` | 5 upload dirs (`f_12d221d2`, `f_4cb1f3de`, `f_6c3d2091`, `f_a2f3319c`, `f_a6ae9ae9`) | 0 items | Cleared |
| `data/voucher_groups/` | 6 group files | 0 items | Cleared |
| `data/cache/` | 9 OCR cache files | 0 items | Cleared |
| `data/benchmarks/` & `data/vouchers/` | 0 items | 0 items | Empty |
| `data/upload_index.json` | Present | Removed | Cleared |
| `data/grouping_audit.jsonl` | Present | Removed | Cleared |
| `data/correction_audit.jsonl` | Present | Removed | Cleared |
| `data/general_runs.jsonl` | Present | Removed | Cleared |
| `data/benchmark_runs.jsonl` | Present | Removed | Cleared |
| `data/evaluations.jsonl` | Present | Removed | Cleared |
| `data/task_grouping_report.md` | Present | Removed | Cleared |
| `tally_integration_poc/output/idempotency_store.json` | 9 committed POC/UAT keys | `{"vouchers": {}}` (0 entries) | Reset |

### Preserved Items
- Source code (`app.py`, `engine/`, `static/`, `tally_integration_poc/`)
- Regression tests (`tests/`, `tally_integration_poc/test_*.py`)
- Configuration files (`data/tally_settings.json`, `data/custom_models.json`)
- Historical project audit and UAT markdown reports

---

## 3. TallyPrime Voucher Deletion (`Voucher OCR Demo`)

All 10 previously identified POC and UAT test vouchers were deleted cleanly via TallyPrime XML `Import Data` (`ACTION="Delete"` matching `DATE`, `VCHTYPE`, `TAGNAME="Voucher Number"`, and `TAGVALUE`) in reverse voucher-number order:

| Order | Master ID | Date | Voucher Type | Voucher No | Reference | Tally Result |
|---|---|---|---|---|---|---|
| 1 | 10 | `02-Apr-2026` (`20260402`) | Payment | 3 | `UAT-PAY-002 \| VOCR-C6F38A2785DD` | `DELETED=1`, `ERRORS=0` |
| 2 | 9 | `02-Apr-2026` (`20260402`) | Payment | 2 | `VOCR-3A849F0652DF` | `DELETED=1`, `ERRORS=0` |
| 3 | 8 | `02-Apr-2026` (`20260402`) | Credit Note | 1 | `VOCR-B1693942CE12` | `DELETED=1`, `ERRORS=0` |
| 4 | 7 | `02-Apr-2026` (`20260402`) | Debit Note | 1 | `VOCR-C525C437A292` | `DELETED=1`, `ERRORS=0` |
| 5 | 6 | `02-Apr-2026` (`20260402`) | Sales | 1 | `VOCR-9C17E3EAF9D8` | `DELETED=1`, `ERRORS=0` |
| 6 | 5 | `02-Apr-2026` (`20260402`) | Purchase | 1 | `VOCR-18A118181372` | `DELETED=1`, `ERRORS=0` |
| 7 | 4 | `02-Apr-2026` (`20260402`) | Journal | 1 | `VOCR-6612F934009E` | `DELETED=1`, `ERRORS=0` |
| 8 | 3 | `02-Apr-2026` (`20260402`) | Contra | 1 | `VOCR-A10B20B0E485` | `DELETED=1`, `ERRORS=0` |
| 9 | 2 | `02-Apr-2026` (`20260402`) | Receipt | 1 | `VOCR-48781B690ED0` | `DELETED=1`, `ERRORS=0` |
| 10 | 1 | `01-Apr-2026` (`20260401`) | Payment | 1 | *(none)* | `DELETED=1`, `ERRORS=0` |

### TallyPrime Masters Preserved
Read-only collection queries after deletion confirmed zero vouchers remain and all existing masters remain untouched:
- **Vouchers:** `0`
- **Groups:** `28`
- **Ledgers:** `9`
- **Voucher Types:** `24` (none deleted or recreated)

---

## 4. Application Startup & Post-Reset Verification Results

After restarting the application on `http://127.0.0.1:8000`, all verification checks passed:

| Check | Endpoint / Method | Verified Result |
|---|---|---|
| Tally Connection | `POST /api/tally/test-connection` | HTTP `200` — `connected: true`, `url: "http://localhost:9000"`, `companies: ["Voucher OCR Demo"]` |
| Master Sync | `POST /api/tally/sync-masters` | HTTP `200` — `ok: true`, `company_name: "Voucher OCR Demo"`, `groups: 28`, `ledgers: 9`, `voucher_types: 24`, `units: 0`, `stock_groups: 0`, `stock_items: 0` |
| Dashboard Metrics | `GET /api/dashboard` | HTTP `200` — All counts `0` (`total_uploaded_pages`, `identified_documents`, `accounting_transactions`, `auto_grouped_count`, `groups_requiring_confirmation`, `kept_separate_count`, `pending_extraction_reviews`, `transactions_ready_for_accounting`, `vouchers_ready_for_tally`, `successfully_imported_vouchers`, `poc_imported_vouchers`), `recent_batches: []` |
| Tally Import Queue | `GET /api/tally/queue` | HTTP `200` — `items: []` |
| Day Book `20260401` | `query_daybook_vouchers("Voucher OCR Demo", "20260401")` | `ok: true`, `count: 0`, `error: null` |
| Day Book `20260402` | `query_daybook_vouchers("Voucher OCR Demo", "20260402")` | `ok: true`, `count: 0`, `error: null` |
| Live Tally Collection Counts | `build_collection_export_xml` (`Voucher`, `Group`, `Ledger`, `VoucherType`) | `Voucher: 0`, `Group: 28`, `Ledger: 9`, `VoucherType: 24` |

---

## 5. Ready for Manual Testing

The application is running at `http://127.0.0.1:8000` and connected to `Voucher OCR Demo` at `http://localhost:9000` with clean application storage, an empty Tally Day Book, and all synced test masters intact.
