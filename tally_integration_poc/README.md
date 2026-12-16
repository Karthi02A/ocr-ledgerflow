# TallyPrime 7.1 Python Connection POC

Standalone read-only proof of concept to verify HTTP XML communication between Python and **TallyPrime 7.1** (`http://localhost:9000`).

- **Read-only**: Sends an `EXPORT` `Collection` (`List of Companies`) XML request. It does **not** create, alter, or import any vouchers.
- **No extra dependencies**: Uses `httpx` from the existing `.venv`.

## Prerequisites
1. TallyPrime 7.1 is running on this machine.
2. In TallyPrime: `F1 (Help) -> Settings -> Connectivity -> Client/Server Configuration`:
   - `TallyPrime acts as`: **Server** (or **Both**)
   - `Port`: **9000**
3. A company (e.g. `Voucher OCR Demo`) is loaded in TallyPrime.

## How to Run
From `c:\Voucher extration`:

```powershell
.\.venv\Scripts\python.exe tally_integration_poc\connection_test.py
```

Expected output:
- `HTTP Status Code: 200`
- XML `<RESPONSE>` containing the loaded company name (`Voucher OCR Demo`).
