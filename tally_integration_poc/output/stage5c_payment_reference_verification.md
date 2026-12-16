# Stage 5C – Payment Voucher Reference Persistence Verification

**Company:** `Voucher OCR Demo` (TallyPrime 7.1 Educational Mode)  
**Script:** `tally_integration_poc/payment_reference_test.py --execute`  
**Fixture:** `tally_integration_poc/fixtures/stage5c_payment_ref.xml`  
**Verification Output:** `tally_integration_poc/output/stage5c_payment_verify.json`

---

## 1. Import Execution Result

- **`source_doc_id`**: `stage5c_payment_ref_001`
- **`voucher_uid`**: `VOCR-3A849F0652DF`
- **Tally Import Summary**: `CREATED: 1` | `ALTERED: 0` | `IGNORED: 0` | `ERRORS: 0` | `LASTVCHID: 9`
- **Idempotency Store State**: `COMMITTED`

---

## 2. Stage 5B Date-Filtered Day Book Verification (`20260402`)

- **Query**: `query_daybook_vouchers("Voucher OCR Demo", "20260402")` (`daybook_ok: true`, `matched_count: 1`)
- **Verified Fields**:
  - **Date**: `20260402`
  - **Voucher Type**: `Payment`
  - **Voucher Number**: `2` *(Stage 3 Payment #1 on `20260401` untouched)*
  - **Party Ledger**: `Test Bank`
  - **Reference (`<REFERENCE>`)**: **`VOCR-3A849F0652DF`** *(exact match persisted & exported)*
  - **Narration (`<NARRATION>`)**: `Stage 5C Payment reference persistence test` *(preserved)*
  - **REMOTEID**: `028854d8-db00-442c-a644-2ddec9f74a5d-00000009`
  - **Ledger Entries**:
    - Debit: `Test Office Expenses` | `ISDEEMEDPOSITIVE: Yes` | `AMOUNT: -250.00`
    - Credit: `Test Bank` | `ISDEEMEDPOSITIVE: No` | `AMOUNT: 250.00`
- **Marker Classification**: `EXACT_MARKER_MATCH`

---

## 3. Regression Suite (`TC1–TC9`)

Re-ran `.\.venv\Scripts\python.exe tally_integration_poc\test_idempotency.py`:
- **TC1–TC9**: **All 9 passed** (updated `TC7` `20260402` expected count to `>= 8` after adding this 8th `20260402` voucher).

---

## 4. Conclusion

All **8/8 active accounting voucher types** (`Payment`, `Receipt`, `Contra`, `Journal`, `Purchase`, `Sales`, `Debit Note`, `Credit Note`) are now **live-verified** in TallyPrime 7.1 for import, Dr/Cr balance, narration preservation, and `<REFERENCE>VOCR-...</REFERENCE>` idempotency marker persistence.
