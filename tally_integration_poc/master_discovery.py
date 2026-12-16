from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tally_client import build_collection_export_xml, element_to_dict, post_tally_xml

COMPANY_NAME = "Voucher OCR Demo"
OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def _save_outputs(name: str, parsed_payload: dict[str, Any], raw_xml: str) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / f"{name}.json").write_text(json.dumps(parsed_payload, indent=2), encoding="utf-8")
    (OUTPUT_DIR / f"{name}_raw.xml").write_text(raw_xml, encoding="utf-8")


def _extract_collection_items(res: dict[str, Any], tag_name: str) -> list[dict[str, Any]]:
    if not res["ok"] or res["root"] is None:
        return []
    items = res["root"].findall(f"./BODY/DATA/COLLECTION/{tag_name}")
    return [element_to_dict(el) for el in items]


def discover_company_info(company_name: str = COMPANY_NAME) -> dict[str, Any]:
    """1. Retrieve Company information (name, country, state, FY, GST details)."""
    xml_req = build_collection_export_xml(
        collection_id="Company Info",
        object_type="Company",
        company_name=company_name,
        native_methods=["*"],
    )
    res = post_tally_xml(xml_req)
    raw_items = _extract_collection_items(res, "COMPANY")
    # Filter to target company if multiple are open
    matched = [c for c in raw_items if (c.get("@NAME") or c.get("NAME")) == company_name] or raw_items

    companies = []
    for c in matched:
        gst_regs = c.get("GSTREGISTRATIONDETAILS.LIST") or []
        if isinstance(gst_regs, dict):
            gst_regs = [gst_regs]
        companies.append({
            "company_name": c.get("NAME") or c.get("@NAME") or "",
            "country": c.get("COUNTRYNAME") or "",
            "state": c.get("STATENAME") or "",
            "starting_from": c.get("STARTINGFROM") or "",
            "books_from": c.get("BOOKSFROM") or "",
            "gst_registration_type": c.get("GSTREGISTRATIONTYPE") or "",
            "gstin": c.get("GSTIN") or c.get("PARTYGSTIN") or c.get("COMPANYGSTIN") or "",
            "gst_registration_details": gst_regs,
            "all_properties": c,
        })

    payload = {
        "operation": "company_info",
        "http_status": res["http_status"],
        "tally_status": res["tally_status"],
        "error": res["error"],
        "count": len(companies),
        "companies": companies,
    }
    _save_outputs("company_info", payload, res["raw_xml"])
    return payload


def discover_groups(company_name: str = COMPANY_NAME) -> dict[str, Any]:
    """2. Retrieve Group masters (group name, parent group, properties)."""
    xml_req = build_collection_export_xml(
        collection_id="All Groups",
        object_type="Group",
        company_name=company_name,
        native_methods=["*"],
    )
    res = post_tally_xml(xml_req)
    raw_items = _extract_collection_items(res, "GROUP")

    groups = [
        {
            "group_name": g.get("NAME") or g.get("@NAME") or "",
            "parent_group": g.get("PARENT") or "",
            "is_revenue": g.get("ISREVENUE") or "",
            "is_deemed_positive": g.get("ISDEEMEDPOSITIVE") or "",
            "affects_gross_profit": g.get("AFFECTSGROSSPROFIT") or "",
            "all_properties": g,
        }
        for g in raw_items
    ]

    payload = {
        "operation": "groups",
        "http_status": res["http_status"],
        "tally_status": res["tally_status"],
        "error": res["error"],
        "count": len(groups),
        "groups": groups,
    }
    _save_outputs("groups", payload, res["raw_xml"])
    return payload


def discover_ledgers(company_name: str = COMPANY_NAME) -> dict[str, Any]:
    """3. Retrieve Ledger masters (ledger name, parent group, GST details, properties)."""
    xml_req = build_collection_export_xml(
        collection_id="All Ledgers",
        object_type="Ledger",
        company_name=company_name,
        native_methods=["*"],
    )
    res = post_tally_xml(xml_req)
    raw_items = _extract_collection_items(res, "LEDGER")

    ledgers = [
        {
            "ledger_name": l.get("NAME") or l.get("@NAME") or "",
            "parent_group": l.get("PARENT") or "",
            "gst_registration_type": l.get("GSTREGISTRATIONTYPE") or "",
            "party_gstin": l.get("PARTYGSTIN") or l.get("GSTIN") or "",
            "state": l.get("LEDSTATENAME") or l.get("STATENAME") or "",
            "country": l.get("COUNTRYNAME") or "",
            "opening_balance": l.get("OPENINGBALANCE") or "",
            "closing_balance": l.get("CLOSINGBALANCE") or "",
            "tax_type": l.get("TAXTYPE") or "",
            "gst_duty_head": l.get("GSTDUTYHEAD") or "",
            "all_properties": l,
        }
        for l in raw_items
    ]

    payload = {
        "operation": "ledgers",
        "http_status": res["http_status"],
        "tally_status": res["tally_status"],
        "error": res["error"],
        "count": len(ledgers),
        "ledgers": ledgers,
    }
    _save_outputs("ledgers", payload, res["raw_xml"])
    return payload


def discover_voucher_types(company_name: str = COMPANY_NAME) -> dict[str, Any]:
    """4. Retrieve Voucher Type masters (name, underlying parent type, configuration)."""
    xml_req = build_collection_export_xml(
        collection_id="All VoucherTypes",
        object_type="VoucherType",
        company_name=company_name,
        native_methods=["*"],
    )
    res = post_tally_xml(xml_req)
    raw_items = _extract_collection_items(res, "VOUCHERTYPE")

    vtypes = [
        {
            "voucher_type_name": v.get("NAME") or v.get("@NAME") or "",
            "underlying_type": v.get("PARENT") or "",
            "numbering_method": v.get("NUMBERINGMETHOD") or "",
            "is_active": v.get("ISACTIVE") or "",
            "is_deemed_positive": v.get("ISDEEMEDPOSITIVE") or "",
            "prevent_duplicates": v.get("PREVENTDUPLICATES") or "",
            "all_properties": v,
        }
        for v in raw_items
    ]

    payload = {
        "operation": "voucher_types",
        "http_status": res["http_status"],
        "tally_status": res["tally_status"],
        "error": res["error"],
        "count": len(vtypes),
        "voucher_types": vtypes,
    }
    _save_outputs("voucher_types", payload, res["raw_xml"])
    return payload


def discover_inventory_masters(company_name: str = COMPANY_NAME) -> dict[str, Any]:
    """5. Retrieve Inventory masters: Units, Stock Groups, and Stock Items."""
    # Units
    res_units = post_tally_xml(
        build_collection_export_xml("All Units", "Unit", company_name, ["*"])
    )
    units_raw = _extract_collection_items(res_units, "UNIT")
    units = [
        {
            "unit_name": u.get("NAME") or u.get("@NAME") or "",
            "formal_name": u.get("ORIGINALNAME") or u.get("FORMALNAME") or "",
            "is_simple_unit": u.get("ISSIMPLEUNIT") or "",
            "decimal_places": u.get("DECIMALPLACES") or "",
            "all_properties": u,
        }
        for u in units_raw
    ]
    _save_outputs("inventory_units", {
        "http_status": res_units["http_status"],
        "tally_status": res_units["tally_status"],
        "error": res_units["error"],
        "count": len(units),
        "units": units,
    }, res_units["raw_xml"])

    # Stock Groups
    res_sg = post_tally_xml(
        build_collection_export_xml("All StockGroups", "StockGroup", company_name, ["*"])
    )
    sg_raw = _extract_collection_items(res_sg, "STOCKGROUP")
    stock_groups = [
        {
            "stock_group_name": sg.get("NAME") or sg.get("@NAME") or "",
            "parent_group": sg.get("PARENT") or "",
            "all_properties": sg,
        }
        for sg in sg_raw
    ]
    _save_outputs("inventory_stock_groups", {
        "http_status": res_sg["http_status"],
        "tally_status": res_sg["tally_status"],
        "error": res_sg["error"],
        "count": len(stock_groups),
        "stock_groups": stock_groups,
    }, res_sg["raw_xml"])

    # Stock Items
    res_si = post_tally_xml(
        build_collection_export_xml("All StockItems", "StockItem", company_name, ["*"])
    )
    si_raw = _extract_collection_items(res_si, "STOCKITEM")
    stock_items = [
        {
            "stock_item_name": si.get("NAME") or si.get("@NAME") or "",
            "parent_group": si.get("PARENT") or "",
            "base_units": si.get("BASEUNITS") or "",
            "gst_applicable": si.get("GSTAPPLICABLE") or "",
            "hsn_code": si.get("HSNCODE") or "",
            "all_properties": si,
        }
        for si in si_raw
    ]
    _save_outputs("inventory_stock_items", {
        "http_status": res_si["http_status"],
        "tally_status": res_si["tally_status"],
        "error": res_si["error"],
        "count": len(stock_items),
        "stock_items": stock_items,
    }, res_si["raw_xml"])

    return {
        "operation": "inventory_masters",
        "units": {
            "http_status": res_units["http_status"],
            "tally_status": res_units["tally_status"],
            "error": res_units["error"],
            "count": len(units),
        },
        "stock_groups": {
            "http_status": res_sg["http_status"],
            "tally_status": res_sg["tally_status"],
            "error": res_sg["error"],
            "count": len(stock_groups),
        },
        "stock_items": {
            "http_status": res_si["http_status"],
            "tally_status": res_si["tally_status"],
            "error": res_si["error"],
            "count": len(stock_items),
        },
    }


def main() -> None:
    print(f"Running Read-Only Master Discovery for '{COMPANY_NAME}'...")
    comp = discover_company_info()
    grps = discover_groups()
    ledg = discover_ledgers()
    vtyp = discover_voucher_types()
    inv = discover_inventory_masters()

    summary = {
        "company_name": COMPANY_NAME,
        "company_info": {
            "http_status": comp["http_status"],
            "tally_status": comp["tally_status"],
            "count": comp["count"],
            "error": comp["error"],
        },
        "groups": {
            "http_status": grps["http_status"],
            "tally_status": grps["tally_status"],
            "count": grps["count"],
            "error": grps["error"],
        },
        "ledgers": {
            "http_status": ledg["http_status"],
            "tally_status": ledg["tally_status"],
            "count": ledg["count"],
            "error": ledg["error"],
        },
        "voucher_types": {
            "http_status": vtyp["http_status"],
            "tally_status": vtyp["tally_status"],
            "count": vtyp["count"],
            "error": vtyp["error"],
        },
        "inventory": inv,
    }
    (OUTPUT_DIR / "discovery_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
