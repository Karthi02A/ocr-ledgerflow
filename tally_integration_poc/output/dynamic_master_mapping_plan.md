# Task 3 Plan: Dynamic Tally Master Synchronization & Ledger Mapping Engine

> **Status:** Design & Plan Only — No implementation files created yet, no Tally masters or vouchers modified, and main OCR application untouched.

---

## 1. Existing Code Inspection Summary
- **`tally_integration_poc/tally_client.py`**: Provides `build_collection_export_xml`, `post_tally_xml` (with `httpx` error handling and `&#4;` XML control-character sanitization), and `element_to_dict`.
- **`tally_integration_poc/master_discovery.py`**: Provides `discover_company_info`, `discover_groups`, `discover_ledgers`, `discover_voucher_types`, and `discover_inventory_masters`. Currently saves per-operation JSON/XML to `output/` and defaults to `COMPANY_NAME = "Voucher OCR Demo"`.
- **`tally_integration_poc/idempotency.py`**: Provides `compute_voucher_uid`, `submit_voucher_idempotent`, and `query_daybook_vouchers` (Stage 5B TDL date-filtered).
- **`engine/accounting.py`**: Defines normalized accounting models (`AccountingLineItem`, `TaxLine`, `GSTINValidation`) that our future integration layer will connect to, without modifying `engine/accounting.py` during Task 3.

---

## 2. Proposed Architecture (Isolated Inside `tally_integration_poc/`)

```
TallyPrime 7.1 (HTTP XML :9000)
        │  (read-only Collection exports via tally_client / master_discovery)
        ▼
master_sync.py  ──►  MasterSnapshot (Company, Groups + Hierarchy, Ledgers, VoucherTypes, Inventory)
        │
        ▼
ledger_mapper.py ◄── approved_mappings.json (human-approved historical aliases)
        │
        ▼
Structured MappingResult (matched_ledger, match_method, match_status, score, alternatives, requires_human_approval)
```

### A. Dynamic Master Synchronization (`tally_integration_poc/master_sync.py`)
- **No hardcoded company or ledger names**:
  - `discover_active_companies()` queries `List of Companies` (`<TYPE>Company</TYPE>`).
  - `sync_masters(company_name: str | None = None, save_snapshot: bool = True)` reuses `master_discovery.py` functions (`discover_company_info`, `discover_groups`, `discover_ledgers`, `discover_voucher_types`, `discover_inventory_masters`) for the target `company_name` (or auto-selects if exactly 1 company is open).
- **Group Hierarchy Resolution**:
  - Builds a parent-chain index (`group_name -> root_ancestors`) from `groups` so custom client sub-groups (e.g., `South Sundry Creditors` → `Sundry Creditors` → `Current Liabilities`) inherit compatibility automatically.
- **Snapshot Persistence & Refresh**:
  - Saves `tally_integration_poc/output/master_snapshot.json` with `synced_at` timestamp. Calling `sync_masters(...)` again immediately picks up any newly created ledgers in Tally.

### B. Ledger Mapping Engine (`tally_integration_poc/ledger_mapper.py`)
Accepts `(extracted_name, voucher_type, role, master_snapshot, approved_mappings)` where `role` is optional (`"party"`, `"settlement"`, `"expense_or_purchase"`, `"income_or_sales"`, `"tax"`, `"any"`).

#### Group Compatibility Matrix (Using Ancestor Chain)
| Voucher Type | `party` | `settlement` | `expense_or_purchase` | `income_or_sales` | `tax` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `Payment` | `Sundry Creditors`, `Current Liabilities` | `Cash-in-Hand`, `Bank Accounts`, `Bank OD A/c` | `Direct Expenses`, `Indirect Expenses`, `Fixed Assets` | — | `Duties & Taxes` |
| `Receipt` | `Sundry Debtors`, `Current Assets` | `Cash-in-Hand`, `Bank Accounts`, `Bank OD A/c` | — | `Direct Incomes`, `Indirect Incomes` | `Duties & Taxes` |
| `Contra` | — | `Cash-in-Hand`, `Bank Accounts`, `Bank OD A/c` | — | — | — |
| `Purchase` / `Debit Note` | `Sundry Creditors` | — | `Purchase Accounts`, `Direct Expenses`, `Indirect Expenses` | — | `Duties & Taxes` |
| `Sales` / `Credit Note` | `Sundry Debtors` | — | — | `Sales Accounts`, `Direct Incomes`, `Indirect Incomes` | `Duties & Taxes` |
| `Journal` | `Sundry Creditors`, `Sundry Debtors`, `Current Liabilities`, `Current Assets` | — | `Direct Expenses`, `Indirect Expenses`, `Purchase Accounts`, `Fixed Assets` | `Direct Incomes`, `Indirect Incomes`, `Sales Accounts` | `Duties & Taxes` |

*(If a candidate ledger matches by name but its group hierarchy is incompatible with `(voucher_type, role)`, it is **never** auto-selected — it returns `INCOMPATIBLE_GROUP` with `requires_human_approval=True`.)*

#### 5-Tier Matching Priority
1. **Exact Match**: `extracted_name == ledger_name` (within compatible groups; if incompatible group, flag `INCOMPATIBLE_GROUP`).
2. **Normalized Match**: Lowercase, collapse whitespace, strip punctuation/dots/hyphens, normalize `&` → `and`, strip leading `M/s` / `Messrs`. If multiple ledgers collide after normalization → `AMBIGUOUS`.
3. **Approved Historical Mapping**: Lookup `(company_name, normalized_extracted_name, role)` in `approved_mappings.json` — verifies the target ledger still exists in the latest `MasterSnapshot` and has a compatible group.
4. **Controlled Fuzzy Matching**: `difflib.SequenceMatcher` + token-overlap score across compatible-group ledgers:
   - Score `>= 0.78` with clear margin (`>= 0.08` above 2nd best) → `FUZZY_MATCH` (`requires_human_approval=True`, never auto-posted without review).
   - Multiple candidates above threshold with margin `< 0.08` → `AMBIGUOUS` (`matched_ledger=None`, all candidates in `alternative_candidates`, `requires_human_approval=True`).
5. **Unmatched**: No candidate meets threshold → `UNMATCHED` (`matched_ledger=None`, top near-misses in `alternative_candidates`, `requires_human_approval=True`).

### C. Structured Mapping Result
```json
{
  "extracted_name": "m/s test supplier a.",
  "matched_ledger": "Test Supplier A",
  "matched_parent_group": "Sundry Creditors",
  "match_method": "normalized_name",
  "match_status": "MATCHED",
  "confidence_score": 1.0,
  "reason": "Normalized name matched compatible ledger under Sundry Creditors",
  "alternative_candidates": [],
  "requires_human_approval": false
}
```
- `match_status` values: `MATCHED` | `FUZZY_REVIEW` | `AMBIGUOUS` | `INCOMPATIBLE_GROUP` | `UNMATCHED`.
- Only `exact_name`, unambiguous `normalized_name`, and verified `approved_mapping` set `requires_human_approval: false`.

---

## 3. Planned Tests (`tally_integration_poc/test_ledger_mapper.py`)
1. Exact match (`"Test Supplier A"` → `MATCHED`, `requires_human_approval=False`).
2. Case-insensitive match (`"test office expenses"` → `"Test Office Expenses"`).
3. Whitespace and punctuation normalization (`"  M/s. Test   Supplier-A. "` → `"Test Supplier A"`).
4. Approved historical mapping (`"Unique Copiers Chennai"` → `"Test Supplier A"` via `approved_mappings.json`).
5. Fuzzy match (`"Test Ofice Expences"` → `"Test Office Expenses"`, `FUZZY_REVIEW`, `requires_human_approval=True`).
6. Multiple similar ledgers (`"Shree Ganesh"` against `Shree Ganesh Traders` & `Shree Ganesh Trading` → `AMBIGUOUS`, `matched_ledger=None`, both listed in `alternative_candidates`).
7. No match (`"XYZ Unknown Party"` → `UNMATCHED`, `requires_human_approval=True`).
8. Incompatible ledger group (`"Test Bank"` as `party` on `Purchase`, or `"Test Office Expenses"` on `Contra` → `INCOMPATIBLE_GROUP`, `requires_human_approval=True`).
9. New ledger created in Tally after synchronization (simulated snapshot refresh adds `"New Vendor Z"` → re-sync picks it up and maps immediately; plus 1 read-only live sync test against `Voucher OCR Demo`).

---

## 4. Files to Create / Modify (All Inside `tally_integration_poc/`)
- **Create**:
  - `tally_integration_poc/master_sync.py`
  - `tally_integration_poc/ledger_mapper.py`
  - `tally_integration_poc/test_ledger_mapper.py`
  - `tally_integration_poc/output/dynamic_master_mapping_plan.md` *(created)*
- **Modify**: None of the existing `tally_integration_poc` test files (`connection_test.py`, `idempotency.py`, `payment_reference_test.py`) or main app files (`app.py`, `engine/`, `static/`) will be modified.
