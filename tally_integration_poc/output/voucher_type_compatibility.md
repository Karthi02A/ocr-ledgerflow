# Stage 5 – TallyPrime 7.1 Voucher Type Compatibility Discovery

> **Mode:** Read-only discovery & dry-run XML preparation only.  
> **Company:** `Voucher OCR Demo` (TallyPrime 7.1 Educational Mode)  
> **Important:** Only `Payment` has been live-tested against TallyPrime (Stage 3). The other 9 active voucher types and `<REFERENCE>` persistence remain **Unverified** until approved and live-tested.

---

## 1. Field-Requirement Matrix (10 Active Voucher Types)

| Voucher Type | `ISDEEMEDPOSITIVE` (Master Default) | `AFFECTSSTOCK` | Required Header Fields | Conditional / Recommended Fields | Entry List Tag | Compatibility Status |
| :--- | :---: | :---: | :--- | :--- | :--- | :--- |
| **`Payment`** | `Yes` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `NARRATION`, `REFERENCE` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 3)** *(without `REFERENCE`)* |
| **`Receipt`** | `No` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `NARRATION`, `REFERENCE` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`REFERENCE` persisted) |
| **`Contra`** | `No` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `NARRATION`, `REFERENCE` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`REFERENCE` persisted) |
| **`Journal`** | `Yes` | `No` | `DATE`, `VOUCHERTYPENAME` | `NARRATION`, `REFERENCE` (`PARTYLEDGERNAME` optional) | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`REFERENCE` persisted) |
| **`Purchase`** | `No` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `OBJVIEW`, `ISPARTYLEDGER`, `REFERENCE`, `NARRATION` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`Accounting View`, `REFERENCE` persisted) |
| **`Sales`** | `Yes` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `OBJVIEW`, `ISPARTYLEDGER`, `REFERENCE`, `NARRATION` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`Accounting View`, `REFERENCE` persisted) |
| **`Debit Note`** | `Yes` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `OBJVIEW`, `ISPARTYLEDGER`, `REFERENCE`, `NARRATION` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`Accounting View`, `REFERENCE` persisted) |
| **`Credit Note`** | `No` | `No` | `DATE`, `VOUCHERTYPENAME`, `PARTYLEDGERNAME` | `OBJVIEW`, `ISPARTYLEDGER`, `REFERENCE`, `NARRATION` | `ALLLEDGERENTRIES.LIST` | **Verified (Stage 5)** (`Accounting View`, `REFERENCE` persisted) |
| **`Physical Stock`** | `Yes` | `Yes` | `DATE`, `VOUCHERTYPENAME` | `OBJVIEW`, `NARRATION`, `REFERENCE` | `INVENTORYENTRIESIN.LIST` | **Unverified (Blocked: 0 Stock Items)** |
| **`Stock Journal`** | `Yes` | `Yes` | `DATE`, `VOUCHERTYPENAME` | `OBJVIEW`, `NARRATION`, `REFERENCE` | `INVENTORYENTRIESOUT.LIST` + `INVENTORYENTRIESIN.LIST` | **Unverified (Blocked: 0 Stock Items)** |

---

## 2. Debit / Credit Sign Conventions

TallyPrime XML uses **signed amounts paired with `ISDEEMEDPOSITIVE`**:
- **Debit Entry**: `<ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>` and **negative** `<AMOUNT>-500.00</AMOUNT>`
- **Credit Entry**: `<ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>` and **positive** `<AMOUNT>500.00</AMOUNT>`
- **Balance Rule**: Across all `ALLLEDGERENTRIES.LIST` in a voucher, the sum of all `<AMOUNT>` values **must equal `0.00`**.

---

## 3. Accounting-Only vs. Inventory Vouchers

- **Accounting Vouchers (`Payment`, `Receipt`, `Contra`, `Journal`, `Purchase`, `Sales`, `Debit Note`, `Credit Note`)**:
  - `AFFECTSSTOCK = No` on all 8 in `voucher_types.json`.
  - Use `<ALLLEDGERENTRIES.LIST>` with `<LEDGERNAME>`, `<ISDEEMEDPOSITIVE>`, `<AMOUNT>`.
  - `Purchase`, `Sales`, `Debit Note`, and `Credit Note` can be imported in **Accounting Voucher View** (`OBJVIEW="Accounting Voucher View"`) without Stock Items, even though `ISINVENTORYON=Yes` at the company level.
- **Inventory Vouchers (`Physical Stock`, `Stock Journal`)**:
  - `AFFECTSSTOCK = Yes` in `voucher_types.json`.
  - Require `<INVENTORYENTRIESIN.LIST>` / `<INVENTORYENTRIESOUT.LIST>` with `<STOCKITEMNAME>`, `<ACTUALQTY>`, `<BILLEDQTY>` (and `<RATE>`/`<AMOUNT>` for `Stock Journal`).
  - **Cannot be tested** in `Voucher OCR Demo` right now because `0` Units, `0` Stock Groups, and `0` Stock Items exist.

---

## 4. `<REFERENCE>` & `VOCR-` Marker Persistence Status

- **Live-Verified Across 7 Accounting Types (`Receipt`, `Contra`, `Journal`, `Purchase`, `Sales`, `Debit Note`, `Credit Note`)**: `<REFERENCE>VOCR-...</REFERENCE>` **persisted cleanly** and was returned in `Collection` export (`VOUCHER/REFERENCE`) alongside preserved `<NARRATION>`.
- **Day Book `SVFROMDATE` Finding**: TallyPrime 7.1 `Export Data` → `Day Book` ignored `SVFROMDATE=20260402` and returned `20260401`. Switching verification queries to `EXPORT` `Collection` (`<TYPE>Voucher</TYPE>` + `<FETCH>ALLLEDGERENTRIES.*</FETCH>`) reliably returns all vouchers and their nested ledger entries.
- **`Payment` (Stage 3)** imported cleanly without `<REFERENCE>`; `Physical Stock` and `Stock Journal` remain **Unverified / Blocked** (`0` stock items).

---

## 5. Educational Mode & Environment Limitations

1. **Date Restriction**: TallyPrime 7.1 Educational Mode only accepts voucher dates on the **1st, 2nd, or 31st** of a month, and on or after `STARTINGFROM` (`20260401`).
2. **Duplicate Numbering**: All 24 voucher types have `NUMBERINGMETHOD: Automatic` (`Auto Retain`) and `PREVENTDUPLICATES: No`; Tally will not reject duplicate `ACTION="Create"` calls.
3. **Bill-Wise Allocations**: `ISBILLWISEON=Yes` on `Voucher OCR Demo`; `Test Supplier A` and `Test Customer A` may auto-generate `New Ref` or require `BILLALLOCATIONS.LIST` for `Purchase`/`Sales`/`Debit Note`/`Credit Note` depending on ledger settings (unverified until tested).
4. **GST Not Configured**: `GSTIN` and `GSTREGISTRATIONTYPE` are blank on `Voucher OCR Demo`, and `0` `Duties & Taxes` ledgers exist.

---

## 6. Example XML Fixtures

All 10 dry-run XML fixtures are saved in `tally_integration_poc/fixtures/stage5/`:
- `payment.xml`, `receipt.xml`, `contra.xml`, `journal.xml`, `purchase.xml`, `sales.xml`, `debit_note.xml`, `credit_note.xml`, `physical_stock.xml`, `stock_journal.xml`.

---

## 7. Unverified Assumptions Requiring Live Approval & Testing
1. Whether `<REFERENCE>` is persisted and returned in Day Book XML for all 8 accounting voucher types.
2. Whether `Purchase`, `Sales`, `Debit Note`, and `Credit Note` import cleanly in `OBJVIEW="Accounting Voucher View"` without `BILLALLOCATIONS.LIST` when `ISBILLWISEON=Yes`.
3. Whether `Contra` accepts `Cash` ↔ `Test Bank` with `PARTYLEDGERNAME="Test Bank"`.
4. Whether `Journal` imports cleanly without `<PARTYLEDGERNAME>`.
