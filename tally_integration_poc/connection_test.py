from __future__ import annotations

import os
import sys
import httpx

TALLY_URL = (os.getenv("TALLY_URL") or "http://localhost:9100").strip() or "http://localhost:9100"
TIMEOUT_SECONDS = 15.0

# Read-only documented TallyPrime XML Export request for active/loaded companies
LIST_COMPANIES_XML = """<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>List of Companies</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="List of Companies" ISMODIFY="No" ISFIXED="No" ISINITIALIZE="Yes" ISOPTION="No" ISINTERNAL="No">
            <TYPE>Company</TYPE>
            <NATIVEMETHOD>Name</NATIVEMETHOD>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


def main() -> int:
    headers = {"Content-Type": "application/xml"}
    print(f"Sending read-only List of Companies XML request to {TALLY_URL}...")

    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
            response = client.post(TALLY_URL, content=LIST_COMPANIES_XML, headers=headers)
    except httpx.ConnectError as exc:
        print(f"CONNECTION ERROR: Could not connect to TallyPrime at {TALLY_URL}.")
        print(f"Details: {exc}")
        print(f"Check that TallyPrime 7.1 is open with Client/Server = Server/Both at {TALLY_URL}.")
        return 1
    except httpx.TimeoutException as exc:
        print(f"TIMEOUT ERROR: TallyPrime did not respond within {TIMEOUT_SECONDS}s.")
        print(f"Details: {exc}")
        return 1
    except httpx.HTTPError as exc:
        print(f"HTTP ERROR: {type(exc).__name__}: {exc}")
        return 1

    print(f"HTTP Status Code: {response.status_code}")
    print("--- Complete TallyPrime Response ---")
    print(response.text)
    return 0 if response.status_code == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
