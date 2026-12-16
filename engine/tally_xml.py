from __future__ import annotations

from html import escape
from engine.schemas import VoucherData


def _tally_date(iso_date: str) -> str:
    """Convert YYYY-MM-DD to Tally YYYYMMDD."""
    cleaned = iso_date.replace("-", "").strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        return cleaned
    return "20261208"


def voucher_to_tally_xml(voucher: VoucherData, company_name: str = "My Company") -> str:
    """Generate a Tally Prime compatible XML Voucher Import envelope."""
    vdate = _tally_date(voucher.date)
    vtype = escape(voucher.voucher_type or "Payment")
    vnum = escape(voucher.voucher_number or "")
    party = escape(voucher.party_ledger or "Cash")
    account = escape(voucher.account_ledger or "Cash")
    narration = escape(voucher.narration or "")
    comp = escape(company_name)

    ledger_entries_xml = []

    if voucher.line_items:
        for item in voucher.line_items:
            ledger_name = escape(item.particulars or party)
            is_deemed_positive = "Yes" if item.dr_cr == "Dr" else "No"
            signed_amt = -abs(item.amount) if item.dr_cr == "Dr" else abs(item.amount)
            ledger_entries_xml.append(
                f"""      <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>{ledger_name}</LEDGERNAME>
        <ISDEEMEDPOSITIVE>{is_deemed_positive}</ISDEEMEDPOSITIVE>
        <AMOUNT>{signed_amt:.2f}</AMOUNT>
      </ALLLEDGERENTRIES.LIST>"""
            )
    else:
        is_payment_like = voucher.voucher_type in ("Payment", "Purchase", "Debit Note")
        is_deemed_positive = "Yes" if is_payment_like else "No"
        signed_amt = -abs(voucher.total_amount) if is_payment_like else abs(voucher.total_amount)
        ledger_entries_xml.append(
            f"""      <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>{party}</LEDGERNAME>
        <ISDEEMEDPOSITIVE>{is_deemed_positive}</ISDEEMEDPOSITIVE>
        <AMOUNT>{signed_amt:.2f}</AMOUNT>
      </ALLLEDGERENTRIES.LIST>"""
        )

    # Counterparty / Settlement Account entry (balancing entry)
    if voucher.voucher_type in ("Payment", "Purchase", "Debit Note"):
        acct_deemed = "No"
        acct_amt = abs(voucher.total_amount)
    else:
        acct_deemed = "Yes"
        acct_amt = -abs(voucher.total_amount)

    ledger_entries_xml.append(
        f"""      <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>{account}</LEDGERNAME>
        <ISDEEMEDPOSITIVE>{acct_deemed}</ISDEEMEDPOSITIVE>
        <AMOUNT>{acct_amt:.2f}</AMOUNT>
      </ALLLEDGERENTRIES.LIST>"""
    )

    entries_block = "\n".join(ledger_entries_xml)

    return f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>{comp}</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER VCHTYPE="{vtype}" ACTION="Create">
            <DATE>{vdate}</DATE>
            <VOUCHERTYPENAME>{vtype}</VOUCHERTYPENAME>
            <VOUCHERNUMBER>{vnum}</VOUCHERNUMBER>
            <PARTYLEDGERNAME>{party}</PARTYLEDGERNAME>
            <NARRATION>{narration}</NARRATION>
{entries_block}
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""
