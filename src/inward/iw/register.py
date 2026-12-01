"""Inward Register - Excel for a period (decision 01-Dec-2026).

IWs whose ARRIVAL date falls in the period (from - to, or a month); their closed date is shown even when it is after
the period. Sheets: Summary, IW Register, Ships, Unloading, Changes & exceptions, and - when asked - SED Lines (the
SED columns of the IW Register too). Anybody with Reports access may run it; every download / mail is audited.
"""
from __future__ import annotations

import io
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.utils import timezone

from inward.iw.models import (
    ErpReceipt, Iw, IwClosure, LateShip, MraRevision, SedApproval, SedLine, SedPhoto, SedTrx,
    ShipLink, ShipLinkLine, UnloadingRecord,
)

ZERO = Decimal(0)
CHANGES = {"IW_CORRECTION_REOPENED": "Corrected after the MRA (before ERP)", "IW_REOPENED": "Reopened after closing",
           "IW_LATE_SHIP_ADDED": "Missed Ship added after the MRA", "RECON_MEASURE_ACCEPTED": "Weight / litre difference accepted",
           "IW_VOIDED": "Voided", "MAIL_PENDING_RELEASED": "Released with MRA mail pending",
           "EWB_MRA_RELEASED": "MRA issued without the E-way bill update mail"}


def _bounds(d1: date, d2: date):
    tz = timezone.get_current_timezone()
    return datetime.combine(d1, time.min, tz), datetime.combine(d2 + timedelta(days=1), time.min, tz)


def _loc(dt):
    return timezone.localtime(dt).replace(tzinfo=None) if dt else None


def _days(a, b):
    return round((b - a).total_seconds() / 86400, 1) if a and b else None


def _f(d):
    return float(d) if d is not None else None


def build(d1: date, d2: date, with_sed: bool = True) -> dict:
    start, end = _bounds(d1, d2)
    iws = list(Iw.objects.filter(arrival_at__gte=start, arrival_at__lt=end).exclude(status=Iw.Status.DRAFT)
               .select_related("load_type", "source_org", "transporter", "created_by", "coload_lead")
               .order_by("arrival_at", "id"))
    ids = [i.pk for i in iws]
    links = defaultdict(list)
    for lk in ShipLink.objects.filter(iw_id__in=ids).select_related("ship").order_by("id"):
        links[lk.iw_id].append(lk)
    lines = defaultdict(list)
    for ln in ShipLinkLine.objects.filter(link__iw_id__in=ids):
        lines[ln.link_id].append(ln)
    receipts = defaultdict(list)
    for r in ErpReceipt.objects.filter(iw_id__in=ids).order_by("entered_at"):
        receipts[r.iw_id].append(r)
    mras = defaultdict(list)
    for m in MraRevision.objects.filter(iw_id__in=ids).order_by("revision").prefetch_related("mails"):
        mras[m.iw_id].append(m)
    closed = {}
    for c in IwClosure.objects.filter(iw_id__in=ids).order_by("closed_at"):
        closed[c.iw_id] = c                                    # the latest closure
    recon = {}
    from inward.iw.models import ReconRun
    for r in ReconRun.objects.filter(iw_id__in=ids).order_by("run_at"):
        recon[r.iw_id] = r
    sed = defaultdict(list)
    for s in SedLine.objects.filter(iw_id__in=ids).order_by("source_key", "floor_sku", "sku"):
        sed[s.iw_id].append(s)
    photos = Counter(SedPhoto.objects.filter(line__iw_id__in=ids).values_list("line_id", flat=True))
    approvals = {}
    for a in SedApproval.objects.filter(iw_id__in=ids).order_by("created_at"):
        approvals[a.iw_id] = a
    trx = defaultdict(list)
    for t in SedTrx.objects.filter(iw_id__in=ids):
        trx[(t.iw_id, t.source_key, t.kind)].append(t.trx_no)
    from inward.iw.coload import charge_iw
    unl = {u.iw_id: u for u in UnloadingRecord.objects.filter(iw_id__in=ids + [i.coload_lead_id for i in iws
                                                                               if i.coload_lead_id])}
    late = {x.link_id for x in LateShip.objects.filter(iw_id__in=ids)}

    reg, ships, unloading, sed_rows = [], [], [], []
    by_type, by_source = Counter(), Counter()
    for iw in iws:
        arr = _loc(iw.arrival_at)
        pcs = ltr = kg = gross = ZERO
        for lk in links[iw.pk]:
            ls = lines[lk.pk]
            p = sum((x.quantity for x in ls), ZERO)
            lt = sum((x.measure for x in ls if x.measure_family == "LTR"), ZERO)
            k = sum((x.measure for x in ls if x.measure_family == "KG"), ZERO)
            pcs, ltr, kg, gross = pcs + p, ltr + lt, kg + k, gross + (lk.gross_kg or ZERO)
            rc = [r.receipt_no for r in receipts[iw.pk] if r.ship_link_id == lk.pk]
            res = next((x["status"] for x in (recon[iw.pk].results if iw.pk in recon else [])
                        if x.get("track") == f"Ship {lk.ship_id}"), "")
            sd = lk.ship.shipment_date
            ships.append([iw.iw_no, arr, lk.ship_id, f"{lk.ship.from_org_code} {lk.ship.from_org_name}".strip(), sd,
                          (arr.date() - sd).days if sd else None, "Yes" if lk.is_split else "", _f(lk.gross_kg),
                          len(ls), _f(p), _f(lt), _f(k), lk.lscrr_no, ", ".join(rc), res,
                          "Yes" if lk.pk in late else ""])
        ms = mras[iw.pk]
        first, last = (ms[0], ms[-1]) if ms else (None, None)
        sent = [m.sent_at for r in ms for m in r.mails.all() if m.purpose == "MRA" and m.sent_at]
        c = closed.get(iw.pk)
        closed_at = _loc(c.closed_at) if c and not c.reopened_at else None
        lead = charge_iw(iw)
        u = unl.get(lead.pk)
        rr = recon.get(iw.pk)
        if rr:
            bad = [f"{x['track']}: {x['status']}" for x in rr.results if x["status"] != "FULL"]
            irr = "All FULL" if not bad else "; ".join(bad)
        else:
            irr = ""
        refs = Counter()
        refs["Ship"] = len(links[iw.pk])
        refs["Vendor challan"] = iw.vendor_consignments.count()
        refs["Colour Bank"] = iw.colour_bank_items.count()
        refs["Non-Stock"] = iw.non_stock_refs.count()
        refs["Outbound Ship"] = iw.outbound_ships.count()
        row = [iw.iw_no, arr.date(), arr.time(), iw.get_status_display(), str(iw.load_type),
               iw.source_org_id or "", iw.source_org.name if iw.source_org else "", iw.vehicle_no, iw.driver_name,
               str(iw.transporter or ""), iw.lr_no, iw.gate_register_no,
               (iw.coload_lead.iw_no if iw.coload_lead else ", ".join(m.iw_no for m in iw.coload_members.all())),
               ", ".join(f"{n} {k}" for k, n in refs.items() if n), ", ".join(lk.ship_id for lk in links[iw.pk]),
               _f(pcs), _f(ltr), _f(kg), _f(gross), _f(sum((p.count for p in iw.package_counts.all()), ZERO)),
               *((_f(u.tonnage), _f(u.charge), _f(u.paid_amount), _f(u.outstanding)) if u and lead.pk == iw.pk
                 else (None, None, None, None)),
               (u.get_status_display() if lead.pk == iw.pk else f"Charged on {lead.iw_no} (co-loaded)") if u else ""]
        if with_sed:
            ss = sed[iw.pk]
            ap = approvals.get(iw.pk)
            row += [_f(sum((s.short_qty for s in ss), ZERO)), _f(sum((s.excess_qty for s in ss), ZERO)),
                    _f(sum((s.damage_qty for s in ss), ZERO)), _f(sum((s.claimable for s in ss), ZERO)),
                    sum(photos[s.pk] for s in ss), ap.get_status_display() if ap else ("NIL SED" if iw.verified_at and not ss else "")]
        row += [_loc(iw.verified_at), last.label if last else "", _loc(first.issued_at) if first else None,
                _loc(last.issued_at) if last and last is not first else None, _loc(min(sent)) if sent else None,
                ", ".join(r.receipt_no for r in receipts[iw.pk]), irr, closed_at,
                _days(iw.arrival_at, first.issued_at) if first else None,
                _days(iw.arrival_at, c.closed_at) if closed_at else None,
                iw.created_by.full_name or iw.created_by.username, iw.remarks or iw.void_reason]
        reg.append(row)
        by_type[str(iw.load_type)] += 1
        by_source[f"{iw.source_org_id or '-'} {iw.source_org.name if iw.source_org else ''}".strip()] += 1
        if u and lead.pk == iw.pk:
            members = ", ".join(m.iw_no for m in iw.coload_members.all())
            unloading.append([iw.iw_no, arr, str(iw.transporter or ""), iw.vehicle_no, members, _f(u.tonnage),
                              _f(u.rate), _f(u.charge), u.get_status_display(), _f(u.paid_amount), u.get_payment_mode_display()
                              if u.payment_mode else "", u.payment_ref, _f(u.outstanding), u.exempt_reason,
                              u.recorded_by.full_name or u.recorded_by.username, _loc(u.recorded_at)])
        if with_sed:
            ap = approvals.get(iw.pk)
            for s in sed[iw.pk]:
                kinds = [k for k, q in (("SHORT", s.short_qty), ("EXCESS", s.excess_qty), ("DAMAGE", s.damage_qty)) if q]
                sed_rows.append([iw.iw_no, arr, iw.source_org_id or "", s.source_label, s.sku, s.floor_sku, s.description,
                                 _f(s.doc_pieces), _f(s.short_qty), _f(s.excess_qty), _f(s.damage_qty),
                                 s.get_damage_kind_display() if s.damage_qty else "", _f(s.short_value or 0),
                                 _f(s.damage_value or 0), _f(s.claimable), _f(s.excess_value or 0),
                                 " / ".join(x for x in (s.short_remarks, s.excess_remarks, s.damage_remarks) if x),
                                 photos[s.pk], ", ".join(t for k in kinds for t in trx[(iw.pk, s.source_key, k)]),
                                 ap.get_status_display() if ap else ""])

    from inward.core.models import AuditEvent
    changes = []
    for e in AuditEvent.objects.filter(iw_id__in=ids, action__in=list(CHANGES) + ["MRA_GENERATED"]).order_by("occurred_at"):
        a = e.after or {}
        if e.action == "MRA_GENERATED":
            if a.get("revision", "R01") == "R01":
                continue
            what, note = f"MRA {a.get('revision')} issued", a.get("reason", "")
        else:
            what = CHANGES[e.action]
            note = a.get("reason") or a.get("note") or (e.before or {}).get("void_reason", "") or ""
            if e.action == "IW_LATE_SHIP_ADDED":
                note = f"Ship {a.get('ship')} (receipt {a.get('receipt_no')}): {a.get('reason', '')}"
        iw_no = next((i.iw_no for i in iws if i.pk == e.iw_id), "")
        changes.append([iw_no, _loc(e.occurred_at), what, str(note)[:500], str(e.user or "system")])
    closed_n = sum(1 for r in reg if r[-5])
    voided = sum(1 for i in iws if i.status == Iw.Status.VOID)
    close_days = [r[-3] for r in reg if r[-3] is not None]
    summary = {"iws": len(iws), "closed": closed_n, "open": len(iws) - closed_n - voided, "voided": voided,
               "pieces": sum((r[REG_HEAD.index("Pieces")] or 0) for r in reg),
               "tonnage": sum((u[5] or 0) for u in unloading),
               "charge": sum((u[7] or 0) for u in unloading), "paid": sum((u[9] or 0) for u in unloading),
               "claim": sum((r[len(REG_HEAD) + 3] or 0) for r in reg) if with_sed else None,
               "avg_close": round(sum(close_days) / len(close_days), 1) if close_days else None,
               "by_type": by_type.most_common(), "by_source": by_source.most_common()}
    return {"from": d1, "to": d2, "with_sed": with_sed, "register": reg, "ships": ships, "unloading": unloading,
            "sed": sed_rows, "changes": changes, "summary": summary}


REG_HEAD = ["IW No", "Arrival date", "Arrival time", "Status", "Load type", "Source code", "Source name", "Vehicle",
            "Driver", "Transporter", "LR No", "Gate register No", "Co-loaded with", "References", "Ship IDs",
            "Pieces", "Litres", "Kg", "Gross kg (documents)", "Packages", "Tonnage", "Unloading charge Rs", "Paid Rs",
            "Outstanding Rs", "Unloading position"]
SED_HEAD = ["Short pcs", "Excess pcs", "Damage pcs", "SED claimable Rs", "Damage photos", "SED approval"]
TAIL_HEAD = ["Physically verified", "MRA (latest)", "MRA R01 issued", "Latest MRA issued", "MRA mail sent",
             "Oracle receipts", "IRR result", "Closed on", "Days arrival to MRA", "Days arrival to closed",
             "Created by", "Remarks / void reason"]
SHIP_HEAD = ["IW No", "Arrival", "Ship ID", "Source", "Shipment date", "Days shipped to arrived", "Split vehicle",
             "Gross kg", "SKUs", "Pieces", "Litres", "Kg", "LSCCR No", "Oracle receipts", "IRR result",
             "Added after MRA"]
UNL_HEAD = ["IW No", "Arrival", "Transporter", "Vehicle", "Co-loaded IWs", "Tonnage", "Rate Rs / t", "Charge Rs",
            "Payment position", "Paid Rs", "Mode", "Payment reference", "Outstanding Rs", "Exempt reason",
            "Recorded by", "Recorded at"]
SEDL_HEAD = ["IW No", "Arrival", "Source", "Reference", "SKU", "Floor SKU", "Description", "Doc pcs", "Short", "Excess",
             "Damage", "Damage kind", "Short Rs", "Damage Rs", "Claimable Rs", "Excess Rs (not claimable)", "Remarks",
             "Photos", "Oracle TRX", "SED approval"]
CHG_HEAD = ["IW No", "When", "What", "Reason / note", "By"]


def xlsx(data: dict, depot: str = "") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    bold, head_fill = Font(bold=True), PatternFill("solid", fgColor="DDE7F0")
    title = f"Inward Register - Depot {depot} - arrivals {data['from']:%d-%m-%Y} to {data['to']:%d-%m-%Y}"
    note = ("IWs by ARRIVAL date in the period; the closed date is shown even when it is after the period. "
            f"Generated {timezone.localtime():%d-%m-%Y %I:%M %p}" + ("" if data["with_sed"] else " - without SED details"))
    wb = Workbook()

    def sheet(ws, head, rows, totals=()):
        ws.append([title])
        ws.append([note])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append([])
        ws.append(head)
        for c in ws[4]:
            c.font, c.fill, c.alignment = bold, head_fill, Alignment(wrap_text=True, vertical="top")
        for r in rows:
            ws.append(r)
        if rows and totals:
            ws.append([("Total" if i == 0 else (f"=SUM({get_column_letter(i + 1)}5:{get_column_letter(i + 1)}{4 + len(rows)})"
                                                if i in totals else None)) for i in range(len(head))])
            for c in ws[ws.max_row]:
                c.font = bold
        ws.freeze_panes = "B5"
        ws.auto_filter.ref = f"A4:{get_column_letter(len(head))}{4 + len(rows)}"
        for i, h in enumerate(head, start=1):
            width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows[:300] if len(r) >= i and r[i - 1] is not None])
            ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 45)
        for row in ws.iter_rows(min_row=5):
            for c in row:
                if isinstance(c.value, datetime):
                    c.number_format = "dd-mm-yyyy hh:mm AM/PM"
                elif isinstance(c.value, date):
                    c.number_format = "dd-mm-yyyy"
                elif isinstance(c.value, time):
                    c.number_format = "hh:mm AM/PM"

    s = data["summary"]
    ws = wb.active
    ws.title = "Summary"
    rows = [["IWs arrived", s["iws"]], ["Closed", s["closed"]], ["Not closed yet", s["open"]], ["Voided", s["voided"]],
            ["Pieces received (linked Ships)", s["pieces"]], ["Unloading tonnage", s["tonnage"]],
            ["Unloading charge Rs", s["charge"]], ["Unloading paid Rs", s["paid"]]]
    if data["with_sed"]:
        rows.append(["SED claimable Rs", s["claim"]])
    rows += [["Average days arrival to closed", s["avg_close"]], [], ["By load type", "IWs"]]
    rows += [list(x) for x in s["by_type"]] + [[], ["By source", "IWs"]] + [list(x) for x in s["by_source"]]
    sheet(ws, ["Item", "Value"], rows)
    head = REG_HEAD + (SED_HEAD if data["with_sed"] else []) + TAIL_HEAD
    money = [head.index(h) for h in ("Pieces", "Litres", "Kg", "Gross kg (documents)", "Packages", "Tonnage",
                                       "Unloading charge Rs", "Paid Rs", "Outstanding Rs")]
    if data["with_sed"]:
        money += [head.index(h) for h in ("Short pcs", "Excess pcs", "Damage pcs", "SED claimable Rs", "Damage photos")]
    sheet(wb.create_sheet("IW Register"), head, data["register"], money)
    sheet(wb.create_sheet("Ships"), SHIP_HEAD, data["ships"], (7, 8, 9, 10, 11))
    sheet(wb.create_sheet("Unloading"), UNL_HEAD, data["unloading"], (5, 7, 9, 12))
    if data["with_sed"]:
        sheet(wb.create_sheet("SED Lines"), SEDL_HEAD, data["sed"], (8, 9, 10, 12, 13, 14, 15, 17))
    sheet(wb.create_sheet("Changes & exceptions"), CHG_HEAD, data["changes"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def filename(data: dict) -> str:
    return (f"Inward Register {data['from']:%d-%m-%Y} to {data['to']:%d-%m-%Y}"
            + ("" if data["with_sed"] else " (without SED)") + ".xlsx")
