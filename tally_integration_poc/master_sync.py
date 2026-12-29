from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Callable

from tally_client import build_collection_export_xml, element_to_dict, post_tally_xml

DEFAULT_SNAPSHOT_PATH = Path(__file__).resolve().parent / "output" / "master_snapshot.json"


def discover_active_companies(
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
) -> dict[str, Any]:
    """Read-only discovery of currently loaded companies in TallyPrime."""
    xml_req = """<ENVELOPE>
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
    res = post_fn(xml_req)
    if not res.get("ok") or res.get("root") is None:
        return {"ok": False, "error": res.get("error") or "Company list query failed", "companies": []}
    names = []
    for el in res["root"].findall("./BODY/DATA/COLLECTION/COMPANY"):
        d = element_to_dict(el)
        n = (d.get("NAME") or d.get("@NAME") or "").strip()
        if n:
            names.append(n)
    return {"ok": True, "error": None, "companies": names}


def build_group_ancestors(groups: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Map each group name to its full ancestor chain (including itself)."""
    parent_map = {
        str(g.get("group_name") or "").strip(): str(g.get("parent_group") or "").strip()
        for g in groups
        if g.get("group_name")
    }
    ancestors: dict[str, list[str]] = {}
    for gname in parent_map:
        chain: list[str] = []
        seen: set[str] = set()
        curr = gname
        while curr and curr not in seen:
            seen.add(curr)
            chain.append(curr)
            curr = parent_map.get(curr, "")
        ancestors[gname] = chain
    return ancestors


def load_snapshot(snapshot_path: Path = DEFAULT_SNAPSHOT_PATH) -> dict[str, Any] | None:
    if not snapshot_path.exists():
        return None
    text = snapshot_path.read_text(encoding="utf-8").strip()
    return json.loads(text) if text else None


def sync_masters(
    company_name: str | None = None,
    snapshot_path: Path = DEFAULT_SNAPSHOT_PATH,
    save_snapshot: bool = True,
    post_fn: Callable[[str], dict[str, Any]] = post_tally_xml,
) -> dict[str, Any]:
    """
    Read-only dynamic synchronization of TallyPrime masters.
    Preserves the previous snapshot if any synchronization step fails.
    """
    target_company = (company_name or "").strip()
    if not target_company:
        comp_list = discover_active_companies(post_fn=post_fn)
        if not comp_list["ok"]:
            return {"ok": False, "preserved_previous": True, "error": comp_list["error"], "snapshot": load_snapshot(snapshot_path)}
        if len(comp_list["companies"]) == 1:
            target_company = comp_list["companies"][0]
        elif not comp_list["companies"]:
            return {"ok": False, "preserved_previous": True, "error": "No open company found in TallyPrime.", "snapshot": load_snapshot(snapshot_path)}
        else:
            return {
                "ok": False,
                "preserved_previous": True,
                "error": f"Multiple companies open ({comp_list['companies']}); specify company_name explicitly.",
                "snapshot": load_snapshot(snapshot_path),
            }

    def _fetch(cid: str, obj_type: str, tag: str) -> tuple[bool, list[dict[str, Any]], str | None]:
        xml_req = build_collection_export_xml(cid, obj_type, target_company, ["*"])
        res = post_fn(xml_req)
        if not res.get("ok") or res.get("root") is None:
            return False, [], res.get("error") or f"{obj_type} export failed"
        items = [element_to_dict(el) for el in res["root"].findall(f"./BODY/DATA/COLLECTION/{tag}")]
        return True, items, None

    ok_c, comp_raw, err_c = _fetch("Sync Company Info", "Company", "COMPANY")
    if not ok_c:
        return {"ok": False, "preserved_previous": True, "error": err_c, "snapshot": load_snapshot(snapshot_path)}

    ok_g, grp_raw, err_g = _fetch("Sync Groups", "Group", "GROUP")
    if not ok_g:
        return {"ok": False, "preserved_previous": True, "error": err_g, "snapshot": load_snapshot(snapshot_path)}

    ok_l, ledg_raw, err_l = _fetch("Sync Ledgers", "Ledger", "LEDGER")
    if not ok_l:
        return {"ok": False, "preserved_previous": True, "error": err_l, "snapshot": load_snapshot(snapshot_path)}

    ok_v, vtyp_raw, err_v = _fetch("Sync VoucherTypes", "VoucherType", "VOUCHERTYPE")
    if not ok_v:
        return {"ok": False, "preserved_previous": True, "error": err_v, "snapshot": load_snapshot(snapshot_path)}

    ok_u, unit_raw, err_u = _fetch("Sync Units", "Unit", "UNIT")
    if not ok_u:
        return {"ok": False, "preserved_previous": True, "error": err_u, "snapshot": load_snapshot(snapshot_path)}

    ok_sg, sg_raw, err_sg = _fetch("Sync StockGroups", "StockGroup", "STOCKGROUP")
    if not ok_sg:
        return {"ok": False, "preserved_previous": True, "error": err_sg, "snapshot": load_snapshot(snapshot_path)}

    ok_si, si_raw, err_si = _fetch("Sync StockItems", "StockItem", "STOCKITEM")
    if not ok_si:
        return {"ok": False, "preserved_previous": True, "error": err_si, "snapshot": load_snapshot(snapshot_path)}

    matched_comp = [c for c in comp_raw if (c.get("NAME") or c.get("@NAME")) == target_company] or comp_raw
    comp_info = matched_comp[0] if matched_comp else {}
    gst_regs = comp_info.get("GSTREGISTRATIONDETAILS.LIST") or []
    if isinstance(gst_regs, dict):
        gst_regs = [gst_regs]
    reg_gstin = ""
    for gr in gst_regs:
        if isinstance(gr, dict):
            reg_gstin = (gr.get("GSTIN") or gr.get("GSTREGISTRATIONNUMBER") or gr.get("PARTYGSTIN") or "").strip()
            if reg_gstin:
                break
    company_gstin = (
        comp_info.get("GSTIN")
        or comp_info.get("PARTYGSTIN")
        or comp_info.get("COMPANYGSTIN")
        or reg_gstin
        or ""
    ).strip()

    groups = [
        {"group_name": (g.get("NAME") or g.get("@NAME") or "").strip(), "parent_group": (g.get("PARENT") or "").strip()}
        for g in grp_raw
        if (g.get("NAME") or g.get("@NAME"))
    ]
    ledgers = [
        {
            "ledger_name": (l.get("NAME") or l.get("@NAME") or "").strip(),
            "parent_group": (l.get("PARENT") or "").strip(),
            "is_billwise_on": l.get("ISBILLWISEON") or "",
            "gstin": l.get("PARTYGSTIN") or l.get("GSTIN") or "",
            "state": l.get("LEDSTATENAME") or l.get("STATENAME") or "",
            "tax_type": l.get("TAXTYPE") or "",
            "gst_duty_head": l.get("GSTDUTYHEAD") or "",
            "affects_stock": (l.get("AFFECTSSTOCK") or "").strip().lower() == "yes",
        }
        for l in ledg_raw
        if (l.get("NAME") or l.get("@NAME"))
    ]
    voucher_types = [
        {
            "voucher_type_name": (v.get("NAME") or v.get("@NAME") or "").strip(),
            "underlying_type": (v.get("PARENT") or "").strip(),
            "is_active": (v.get("ISACTIVE") or "").strip().lower() == "yes",
            "affects_stock": (v.get("AFFECTSSTOCK") or "").strip().lower() == "yes",
        }
        for v in vtyp_raw
        if (v.get("NAME") or v.get("@NAME"))
    ]
    units = [
        {"unit_name": (u.get("NAME") or u.get("@NAME") or "").strip(), "formal_name": u.get("ORIGINALNAME") or u.get("FORMALNAME") or ""}
        for u in unit_raw
        if (u.get("NAME") or u.get("@NAME"))
    ]
    stock_groups = [
        {"stock_group_name": (sg.get("NAME") or sg.get("@NAME") or "").strip(), "parent_group": (sg.get("PARENT") or "").strip()}
        for sg in sg_raw
        if (sg.get("NAME") or sg.get("@NAME"))
    ]
    stock_items = [
        {
            "stock_item_name": (si.get("NAME") or si.get("@NAME") or "").strip(),
            "parent_group": (si.get("PARENT") or "").strip(),
            "base_units": (si.get("BASEUNITS") or "").strip(),
        }
        for si in si_raw
        if (si.get("NAME") or si.get("@NAME"))
    ]

    snapshot = {
        "company_name": target_company,
        "company_guid": comp_info.get("GUID") or "",
        "company_gstin": company_gstin,
        "country": comp_info.get("COUNTRYNAME") or "",
        "state": comp_info.get("STATENAME") or "",
        "starting_from": comp_info.get("STARTINGFROM") or "",
        "books_from": comp_info.get("BOOKSFROM") or "",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "counts": {
            "groups": len(groups),
            "ledgers": len(ledgers),
            "voucher_types": len(voucher_types),
            "units": len(units),
            "stock_groups": len(stock_groups),
            "stock_items": len(stock_items),
        },
        "groups": groups,
        "group_ancestors": build_group_ancestors(groups),
        "ledgers": ledgers,
        "voucher_types": voucher_types,
        "units": units,
        "stock_groups": stock_groups,
        "stock_items": stock_items,
    }

    if save_snapshot:
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = snapshot_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        tmp_path.replace(snapshot_path)

    return {"ok": True, "preserved_previous": False, "error": None, "snapshot": snapshot}
