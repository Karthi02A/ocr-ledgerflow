# TallyPrime 7.1 Voucher Type & Master Analysis (Read-Only)

**Company:** `Voucher OCR Demo`  
**Source Files:** `voucher_types.json` (24), `groups.json` (28), `ledgers.json` (2), `inventory_*.json` (0)

---

## 1. All 24 Voucher Types by Category

All 24 voucher types use `NUMBERINGMETHOD: Automatic` (`NUMBERINGSUBMETHOD: Auto Retain`), `RESTARTFROM: Yearly` (`DATE: 20260401`), `PREVENTDUPLICATES: No`, `ISOPTIONAL: No`, `ISTAXINVOICE: No`, and `COMMONNARRATION: Yes`.

### Purchase (2)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Purchase` | `Purchase` | `Purc` | Yes | No | No |
| `Purchase Order` | `Purchase Order` | `Purc Order` | No | No | No |

### Sales (2)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Sales` | `Sales` | `Sale` | Yes | Yes | No |
| `Sales Order` | `Sales Order` | `Sales Ordr` | No | Yes | No |

### Payment (1)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Payment` | `Payment` | `Pymt` | Yes | Yes | No |

### Receipt (1)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Receipt` | `Receipt` | `Rcpt` | Yes | No | No |

### Contra (1)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Contra` | `Contra` | `Ctra` | Yes | No | No |

### Journal (2)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Journal` | `Journal` | `Jrnl` | Yes | Yes | No |
| `Reversing Journal` | `Reversing Journal` | `Rev Jrnl` | No | Yes | No |

### Debit Note (1)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Debit Note` | `Debit Note` | `D/Note` | Yes | Yes | No |

### Credit Note (1)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Credit Note` | `Credit Note` | `C/Note` | Yes | No | No |

### Other (13 — Inventory, Job Work, Payroll, Memorandum)
| Voucher Type Name | Underlying (`PARENT`) | Alias (`MAILINGNAME`) | Active (`ISACTIVE`) | Deemed Positive | Affects Stock |
| :--- | :--- | :--- | :---: | :---: | :---: |
| `Physical Stock` | `Physical Stock` | `Phy Stk` | Yes | Yes | Yes |
| `Stock Journal` | `Stock Journal` | `Stk Jrnl` | Yes | Yes | Yes |
| `Delivery Note` | `Delivery Note` | `Dely Note` | No | No | Yes |
| `Material In` | `Material In` | `Mat In` | No | Yes | Yes |
| `Material Out` | `Material Out` | `Mat Out` | No | Yes | Yes |
| `Receipt Note` | `Receipt Note` | `Rcpt Note` | No | Yes | Yes |
| `Rejections In` | `Rejections In` | `Rej In` | No | Yes | Yes |
| `Rejections Out` | `Rejections Out` | `Rej Out` | No | No | Yes |
| `Job Work In Order` | `Job Work In Order` | `Job Wrk In Ordr` | No | Yes | No |
| `Job Work Out Order` | `Job Work Out Order` | `Job Wrk Out Ordr` | No | No | No |
| `Attendance` | `Attendance` | `Attd` | No | Yes | No |
| `Payroll` | `Payroll` | `Pyrl` | No | Yes | No |
| `Memorandum` | `Memorandum` | `Memo` | No | Yes | No |

**Summary:** 10 Active (`ISACTIVE=Yes`) — `Contra`, `Credit Note`, `Debit Note`, `Journal`, `Payment`, `Physical Stock`, `Purchase`, `Receipt`, `Sales`, `Stock Journal`. 14 Inactive (`ISACTIVE=No`).

---

## 2. Relationship Between the 28 Groups and 2 Ledgers

- **Groups (`28`)**: TallyPrime created the standard 28-group chart of accounts hierarchy:
  - **Root (`Primary`) groups (15)**: `Branch / Divisions`, `Capital Account`, `Current Assets`, `Current Liabilities`, `Direct Expenses`, `Direct Incomes`, `Fixed Assets`, `Indirect Expenses`, `Indirect Incomes`, `Investments`, `Loans (Liability)`, `Misc. Expenses (ASSET)`, `Purchase Accounts`, `Sales Accounts`, `Suspense A/c`.
  - **Sub-groups (13)**:
    - Under `Current Assets`: `Bank Accounts`, `Cash-in-Hand`, `Deposits (Asset)`, `Loans & Advances (Asset)`, `Stock-in-Hand`, `Sundry Debtors`.
    - Under `Current Liabilities`: `Duties & Taxes`, `Provisions`, `Sundry Creditors`.
    - Under `Loans (Liability)`: `Bank OD A/c`, `Secured Loans`, `Unsecured Loans`.
    - Under `Capital Account`: `Reserves & Surplus`.
- **Ledgers (`2`)**:
  1. `Cash` → Parent group: `Cash-in-Hand` → `Current Assets` → `Primary` (`OPENINGBALANCE: 0.00`).
  2. `Profit & Loss A/c` → Parent group: `Primary` (`OPENINGBALANCE: 0.00`, system P&L ledger).

---

## 3. Readiness with Current Default Masters vs. Required Test Ledgers

- **Usable right now with existing default masters**:
  - **None for real double-entry business vouchers.** Only `Cash` is a usable transaction ledger; `Profit & Loss A/c` is a system closing ledger and should not be used as a counterparty in normal vouchers.
- **Additional test masters needed before voucher-import testing**:
  - **Contra**: At least 1 ledger under `Bank Accounts` (e.g., `Union Bank of India`) to test `Cash <-> Bank`.
  - **Payment / Receipt**: Ledgers under `Indirect Expenses` / `Direct Expenses` (e.g., `Printing & Stationery`, `Toner Refilling`), `Indirect Incomes`, and `Sundry Creditors` / `Sundry Debtors`.
  - **Purchase / Sales / Debit Note / Credit Note**: Ledgers under `Purchase Accounts`, `Sales Accounts`, `Sundry Creditors`, `Sundry Debtors`, and `Duties & Taxes` (`CGST`, `SGST`, `IGST` once GST is enabled).
  - **Journal**: At least 2 non-cash/non-bank ledgers (e.g., Expense + Creditor/Provision).
  - **Inventory vouchers (`Stock Journal`, `Physical Stock`, `Receipt Note`, `Delivery Note`)**: Require creating `Units`, `Stock Groups`, and `Stock Items` (currently `0`), plus activating `Receipt Note` / `Delivery Note` if needed (`ISACTIVE=No`).
