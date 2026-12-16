# Stage 2: Controlled TallyPrime Test Master Plan (`Voucher OCR Demo`)

> **Status:** Proposal Only — No masters or vouchers have been created or modified in TallyPrime.

---

## 1. Current Master Analysis (Verified from `tally_integration_poc/output/`)

- **Company**: `Voucher OCR Demo` (`COUNTRYNAME: India`, `STATENAME: Tamil Nadu`, `STARTINGFROM: 20260401`, `BOOKSFROM: 20260401`)
- **Accounting & Inventory Flags**:
  - `ISACCOUNTINGON: Yes`, `ISBILLWISEON: Yes`, `PURCASINVOICE: Yes`
  - `ISINVENTORYON: Yes`, `ISINTEGRATED: Yes` (Inventory is enabled, but `0` Units, `0` Stock Groups, and `0` Stock Items exist)
- **GST Configuration**:
  - `ISGSTON: Yes`, `EWAYBILLINTERSTATETHRESHOLD: 50000.00`
  - **Missing**: `GSTREGISTRATIONTYPE`, `GSTIN`, `GSTAPPLICABLEDATE`, and `GSTREGISTRATIONDETAILS.LIST` are all empty (`""` / `[]`).
- **Groups (`28`)**:
  - **15 Root (`Primary`) Groups**: `Branch / Divisions`, `Capital Account`, `Current Assets`, `Current Liabilities`, `Direct Expenses`, `Direct Incomes`, `Fixed Assets`, `Indirect Expenses`, `Indirect Incomes`, `Investments`, `Loans (Liability)`, `Misc. Expenses (ASSET)`, `Purchase Accounts`, `Sales Accounts`, `Suspense A/c`.
  - **13 Sub-Groups**: `Bank Accounts`, `Cash-in-Hand`, `Deposits (Asset)`, `Loans & Advances (Asset)`, `Stock-in-Hand`, `Sundry Debtors` (under `Current Assets`); `Duties & Taxes`, `Provisions`, `Sundry Creditors` (under `Current Liabilities`); `Bank OD A/c`, `Secured Loans`, `Unsecured Loans` (under `Loans (Liability)`); `Reserves & Surplus` (under `Capital Account`).
- **Existing Ledgers (`2`)**:
  - `Cash` → Parent: `Cash-in-Hand` (`OPENINGBALANCE: 0.00`)
  - `Profit & Loss A/c` → Parent: `Primary` (`OPENINGBALANCE: 0.00`, system P&L ledger)
- **Voucher Types (`24`)**:
  - **10 Active (`ISACTIVE: Yes`)**: `Contra`, `Credit Note`, `Debit Note`, `Journal`, `Payment`, `Physical Stock`, `Purchase`, `Receipt`, `Sales`, `Stock Journal`.
  - **14 Inactive (`ISACTIVE: No`)**: `Attendance`, `Delivery Note`, `Job Work In Order`, `Job Work Out Order`, `Material In`, `Material Out`, `Memorandum`, `Payroll`, `Purchase Order`, `Receipt Note`, `Rejections In`, `Rejections Out`, `Reversing Journal`, `Sales Order`.
  - **Numbering**: All 24 use `Automatic` (`Auto Retain`), `Yearly` restart from `20260401`, `PREVENTDUPLICATES: No`.

---

## 2. Proposed Test Master Creation List & Group Mapping

### A. Minimum Accounting Test Ledgers (7 New Ledgers)

| Proposed Ledger Name | Target Tally Group | Parent Hierarchy | Used For |
| :--- | :--- | :--- | :--- |
| `Test Supplier A` | `Sundry Creditors` | `Current Liabilities → Primary` | `Purchase`, `Payment`, `Debit Note`, `Journal` |
| `Test Customer A` | `Sundry Debtors` | `Current Assets → Primary` | `Sales`, `Receipt`, `Credit Note`, `Journal` |
| `Test Purchases` | `Purchase Accounts` | `Primary` | `Purchase`, `Debit Note` |
| `Test Sales` | `Sales Accounts` | `Primary` | `Sales`, `Credit Note` |
| `Test Bank` | `Bank Accounts` | `Current Assets → Primary` | `Contra`, `Payment`, `Receipt` |
| `Test Office Expenses` | `Indirect Expenses` | `Primary` | `Payment`, `Journal` |
| `Test Service Income` | `Indirect Incomes` | `Primary` | `Receipt`, `Journal` |

*(Existing `Cash` under `Cash-in-Hand` is reused for cash `Payment`, `Receipt`, and `Contra`.)*

### B. Additional Masters for GST Testing (Separate)
- **Company GST Registration**: Set State (`Tamil Nadu`), Registration Type (`Regular`), and a test GSTIN in `F11` (Company GST Details).
- **Ledgers under `Duties & Taxes`**:
  - `CGST` (`Duties & Taxes`, Tax Type: `GST`, Duty Head: `CGST`)
  - `SGST` (`Duties & Taxes`, Tax Type: `GST`, Duty Head: `SGST`)
  - `IGST` (`Duties & Taxes`, Tax Type: `GST`, Duty Head: `IGST`)
- Update `Test Supplier A` / `Test Customer A` with State (`Tamil Nadu` for intra-state) and GST Registration Type.

### C. Additional Masters for Inventory Testing (Separate)
- **Unit**: `Nos` (Formal Name: `Numbers`, Simple Unit, Decimal Places: `0`)
- **Stock Group**: `Test Consumables` (Parent: `Primary`)
- **Stock Item**: `Test Toner 88A` (Under: `Test Consumables`, Units: `Nos`)

---

## 3. Voucher Testing Matrix (Active Voucher Types Only)

### Part A: Active Accounting Vouchers (8 Types)

| Voucher Type | Required Masters | Expected Structure & Example Dr/Cr | Required Fields | Validation Rules | Inventory Req? |
| :--- | :--- | :--- | :--- | :--- | :---: |
| **`Purchase`** | `Test Supplier A`, `Test Purchases` (+ `CGST`/`SGST` if GST) | Accounting Invoice / Item Invoice.<br>**Dr** `Test Purchases` `600.00`<br>**Cr** `Test Supplier A` `600.00` | `DATE` (`YYYYMMDD`), `PARTYLEDGERNAME`, `VOUCHERTYPENAME` | `Sum(Dr) == Sum(Cr)`, valid FY date (`>= 20260401`), `Test Supplier A` exists | Optional (accounting mode works without items) |
| **`Sales`** | `Test Customer A`, `Test Sales` (+ `CGST`/`SGST` if GST) | **Dr** `Test Customer A` `1000.00`<br>**Cr** `Test Sales` `1000.00` | `DATE`, `PARTYLEDGERNAME`, `VOUCHERTYPENAME` | `Sum(Dr) == Sum(Cr)`, positive amount, `Test Customer A` exists | Optional |
| **`Payment`** | `Cash` or `Test Bank`, plus `Test Office Expenses` or `Test Supplier A` | **Dr** `Test Office Expenses` `500.00`<br>**Cr** `Cash` `500.00` | `DATE`, `VOUCHERTYPENAME`, `NARRATION`, Dr/Cr entries | `Sum(Dr) == Sum(Cr)`, settlement ledger is `Cash-in-Hand` or `Bank Accounts` | No |
| **`Receipt`** | `Cash` or `Test Bank`, plus `Test Service Income` or `Test Customer A` | **Dr** `Test Bank` `1000.00`<br>**Cr** `Test Service Income` `1000.00` | `DATE`, `VOUCHERTYPENAME`, `NARRATION`, Dr/Cr entries | `Sum(Dr) == Sum(Cr)`, settlement ledger is `Cash-in-Hand` or `Bank Accounts` | No |
| **`Contra`** | `Cash`, `Test Bank` | **Dr** `Test Bank` `2000.00`<br>**Cr** `Cash` `2000.00` | `DATE`, `VOUCHERTYPENAME`, Dr/Cr entries | Both ledgers must belong to `Cash-in-Hand` / `Bank Accounts` / `Bank OD A/c`; `Sum(Dr) == Sum(Cr)` | No |
| **`Journal`** | `Test Office Expenses`, `Test Supplier A` (2 non-cash/bank ledgers) | **Dr** `Test Office Expenses` `300.00`<br>**Cr** `Test Supplier A` `300.00` | `DATE`, `VOUCHERTYPENAME`, Dr/Cr entries | `Sum(Dr) == Sum(Cr)`, standard Journal avoids `Cash`/`Bank` unless configured | No |
| **`Debit Note`** | `Test Supplier A`, `Test Purchases` | **Dr** `Test Supplier A` `100.00`<br>**Cr** `Test Purchases` `100.00` | `DATE`, `PARTYLEDGERNAME`, `VOUCHERTYPENAME` | `Sum(Dr) == Sum(Cr)`, valid original invoice ref if bill-wise active | Optional |
| **`Credit Note`** | `Test Customer A`, `Test Sales` | **Dr** `Test Sales` `100.00`<br>**Cr** `Test Customer A` `100.00` | `DATE`, `PARTYLEDGERNAME`, `VOUCHERTYPENAME` | `Sum(Dr) == Sum(Cr)`, valid original invoice ref if bill-wise active | Optional |

### Part B: Active Inventory / Operational Vouchers (2 Types — Separate from Accounting)

| Voucher Type | Required Masters | Expected Structure | Required Fields | Validation Rules | Inventory Req? |
| :--- | :--- | :--- | :--- | :--- | :---: |
| **`Stock Journal`** | `Test Toner 88A`, `Nos` | Source (Consumption) & Destination (Production/Transfer) stock item entries | `DATE`, `STOCKITEMNAME`, `ACTUALQTY` / `BILLEDQTY`, `RATE`, `AMOUNT` | Non-zero quantity & valid `StockItem` + `Unit` | **Yes** |
| **`Physical Stock`** | `Test Toner 88A`, `Nos` | Physical closing stock count verification | `DATE`, `STOCKITEMNAME`, `ACTUALQTY` | Valid `StockItem` + `Unit` | **Yes** |

*(Inactive operational/inventory types such as `Receipt Note`, `Delivery Note`, `Purchase Order`, `Sales Order`, `Material In`, `Material Out` remain `ISACTIVE: No` and are not tested unless explicitly activated.)*

---

## 4. Missing Configuration Identified
1. **Company GST Details**: `ISGSTON` is `Yes`, but `GSTREGISTRATIONTYPE`, `GSTIN`, and `GSTREGISTRATIONDETAILS.LIST` are blank in `Voucher OCR Demo`.
2. **Tax Ledgers**: `0` ledgers exist under `Duties & Taxes` (`CGST`, `SGST`, `IGST` missing).
3. **Transaction Ledgers**: Only `Cash` and `Profit & Loss A/c` exist — none of the 7 accounting test ledgers exist yet.
4. **Inventory Masters**: `0` Units, `0` Stock Groups, and `0` Stock Items exist even though `ISINVENTORYON` is `Yes`.
5. **Educational Mode Date Rule**: TallyPrime Educational Mode only accepts voucher dates on the **1st, 2nd, or 31st** of a month (e.g., `20260401`, `20260402`, `20260501`).

---

## 5. Manual Creation Procedure in TallyPrime 7.1 (`Voucher OCR Demo`)

1. **Open Company**: Ensure `Voucher OCR Demo` is the active company (`F3` → Select Company).
2. **Create the 7 Accounting Ledgers**:
   - Go to **Gateway of Tally → Create → Ledger** (`Alt+G` → Create Master → Ledger):
     1. `Test Supplier A` → Under: `Sundry Creditors` (`Maintain balances bill-by-bill`: `Yes`)
     2. `Test Customer A` → Under: `Sundry Debtors` (`Maintain balances bill-by-bill`: `Yes`)
     3. `Test Purchases` → Under: `Purchase Accounts`
     4. `Test Sales` → Under: `Sales Accounts`
     5. `Test Bank` → Under: `Bank Accounts`
     6. `Test Office Expenses` → Under: `Indirect Expenses`
     7. `Test Service Income` → Under: `Indirect Incomes`
3. *(Optional — for GST tests)*:
   - Press **`F11` (Features)** → **Enable Goods and Services Tax (GST)** (`Yes`) → set State: `Tamil Nadu`, Registration Type: `Regular` → Save.
   - **Create → Ledger**: `CGST`, `SGST`, `IGST` under `Duties & Taxes` (Type of Duty/Tax: `GST`).
4. *(Optional — for Inventory tests)*:
   - **Create → Unit**: Symbol `Nos`, Formal Name `Numbers`.
   - **Create → Stock Group**: `Test Consumables` (Under `Primary`).
   - **Create → Stock Item**: `Test Toner 88A` (Under `Test Consumables`, Units `Nos`).
5. **Verify**: Re-run `.\.venv\Scripts\python.exe tally_integration_poc\master_discovery.py` to confirm the new ledgers appear in `ledgers.json`.
