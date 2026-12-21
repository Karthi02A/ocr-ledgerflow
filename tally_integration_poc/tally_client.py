from __future__ import annotations

from html import escape
import re
from typing import Any
import xml.etree.ElementTree as ET

import httpx

from connection_test import TALLY_URL, TIMEOUT_SECONDS


def build_collection_export_xml(
    collection_id: str,
    object_type: str,
    company_name: str,
    native_methods: list[str] | None = None,
) -> str:
    """Build a documented read-only TallyPrime Collection EXPORT XML envelope."""
    methods = native_methods or ["*"]
    methods_xml = "\n".join(f"            <NATIVEMETHOD>{escape(m)}</NATIVEMETHOD>" for m in methods)
    return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>{escape(collection_id)}</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVCURRENTCOMPANY>{escape(company_name)}</SVCURRENTCOMPANY>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="{escape(collection_id)}" ISMODIFY="No" ISFIXED="No" ISINITIALIZE="Yes" ISOPTION="No" ISINTERNAL="No">
            <TYPE>{escape(object_type)}</TYPE>
{methods_xml}
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


def post_tally_xml(xml_payload: str, url: str = TALLY_URL, timeout: float = TIMEOUT_SECONDS) -> dict[str, Any]:
    """Send HTTP POST XML request to TallyPrime using connection_test settings."""
    headers = {"Content-Type": "application/xml"}
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, content=xml_payload.encode("utf-8"), headers=headers)
    except httpx.ConnectError as exc:
        return {
            "ok": False,
            "http_status": None,
            "tally_status": None,
            "error": f"ConnectError: Could not connect to {url}: {exc}",
            "raw_xml": "",
            "root": None,
        }
    except httpx.TimeoutException as exc:
        return {
            "ok": False,
            "http_status": None,
            "tally_status": None,
            "error": f"TimeoutException: Request timed out after {timeout}s: {exc}",
            "raw_xml": "",
            "root": None,
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "http_status": None,
            "tally_status": None,
            "error": f"HTTPError ({type(exc).__name__}): {exc}",
            "raw_xml": "",
            "root": None,
        }

    raw_xml = resp.text
    if resp.status_code != 200:
        return {
            "ok": False,
            "http_status": resp.status_code,
            "tally_status": None,
            "error": f"HTTP {resp.status_code}: {raw_xml[:400]}",
            "raw_xml": raw_xml,
            "root": None,
        }

    # TallyPrime emits invalid XML 1.0 control char refs like &#4; (e.g. "&#4; Primary" / "&#4; Not Applicable")
    sanitized_xml = re.sub(
        r"&#(x?[0-9a-fA-F]+);",
        lambda m: (
            m.group(0)
            if (
                int(m.group(1)[1:], 16) if m.group(1).startswith("x") else int(m.group(1))
            ) in (9, 10, 13) or (
                int(m.group(1)[1:], 16) if m.group(1).startswith("x") else int(m.group(1))
            ) >= 32
            else ""
        ),
        raw_xml,
    )

    try:
        root = ET.fromstring(sanitized_xml)
    except ET.ParseError as exc:
        return {
            "ok": False,
            "http_status": resp.status_code,
            "tally_status": None,
            "error": f"XML ParseError: {exc}",
            "raw_xml": raw_xml,
            "root": None,
        }

    status_el = root.find("./HEADER/STATUS")
    tally_status = status_el.text.strip() if status_el is not None and status_el.text else None
    line_error_el = root.find(".//LINEERROR")
    tally_err = line_error_el.text.strip() if line_error_el is not None and line_error_el.text else None

    if tally_err:
        return {
            "ok": False,
            "http_status": resp.status_code,
            "tally_status": tally_status,
            "error": f"Tally LINEERROR: {tally_err}",
            "raw_xml": raw_xml,
            "root": root,
        }

    return {
        "ok": True,
        "http_status": resp.status_code,
        "tally_status": tally_status,
        "error": None,
        "raw_xml": raw_xml,
        "root": root,
    }


def element_to_dict(el: ET.Element) -> dict[str, Any]:
    """Convert an XML master element into a clean nested dict preserving attributes and children."""
    data: dict[str, Any] = {}
    if el.attrib:
        for k, v in el.attrib.items():
            data[f"@{k}"] = v
    for child in list(el):
        tag = child.tag
        children = list(child)
        val: Any = element_to_dict(child) if children else (child.text or "").strip()
        if tag in data:
            if not isinstance(data[tag], list):
                data[tag] = [data[tag]]
            data[tag].append(val)
        else:
            data[tag] = val
    return data


def build_ledger_create_xml(
    *,
    company_name: str,
    ledger_name: str,
    parent_group: str,
    gstin: str = "",
    state: str = "",
    is_billwise_on: bool = False,
    gst_duty_head: str = "",
) -> str:
    """Build a documented TallyPrime All Masters LEDGER ACTION='Create' XML envelope."""
    extra_tags: list[str] = []
    if is_billwise_on:
        extra_tags.append("          <ISBILLWISEON>Yes</ISBILLWISEON>")
    if state.strip():
        extra_tags.append(f"          <LEDSTATENAME>{escape(state.strip())}</LEDSTATENAME>")
    if gstin.strip():
        extra_tags.append("          <GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE>")
        extra_tags.append(f"          <PARTYGSTIN>{escape(gstin.strip().upper())}</PARTYGSTIN>")
    if gst_duty_head.strip():
        extra_tags.append("          <TAXTYPE>GST</TAXTYPE>")
        extra_tags.append(f"          <GSTDUTYHEAD>{escape(gst_duty_head.strip())}</GSTDUTYHEAD>")
    extra_xml = ("\n" + "\n".join(extra_tags)) if extra_tags else ""
    return f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>All Masters</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>{escape(company_name)}</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <LEDGER NAME="{escape(ledger_name)}" ACTION="Create">
            <NAME.LIST>
              <NAME>{escape(ledger_name)}</NAME>
            </NAME.LIST>
            <PARENT>{escape(parent_group)}</PARENT>{extra_xml}
          </LEDGER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""
