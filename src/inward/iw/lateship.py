"""A Ship missed on its IW, found after the MRA (decision 28-Nov-2026).

Ship 54464268 (136 Bangalore-2A) came on vehicle TN544068 with IW-2627-000081, was received in Oracle in full
(receipt 44692), but the clerk missed it on the IW: MRA R01 went to the source without it and it was left out of SIT.

Adding it (IW_LATE_SHIP - the clerk / supervisor asks, the CFA Manager approves once):
- only when the Oracle receipt of the Ship is in the IRR and equals the SIT per SKU (received in full - no short,
  excess or damage; a missed Ship with a difference goes through a full correction);
- same source, shipped before the vehicle arrived, not linked anywhere, not a paper transfer / pre-go-live;
- on approval: the Ship is linked with its SIT quantities ('added after MRA'), its receipt recorded, its packages
  added to the package counts, its left-out exception resolved; a closed IW is reopened; the IW goes back to
  'Physically verified' so MRA R02 is issued (the reason printed) and mailed to the source again, then closes again;
- unloading: either left as already recorded, or the additional charge collected for the missed Ship (its tonnage
  at the rate of the recorded charge) is added to the unloading record as paid.

At every MRA the app lists Ships of the same source still pending (in SIT or left out), shipped before the vehicle
arrived and not linked: the clerk links them or confirms 'not on this vehicle' before the MRA can be issued.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from inward.accounts.models import ApprovalRequest, User
from inward.accounts.services import require
from inward.core import audit
from inward.iw.models import ErpReceipt, Iw, LateShip, MraShipCheck, PackageCount, ShipLink, ShipLinkLine
from inward.domain.normalize import clean_text
from inward.iw.services import IwError
from inward.sit.models import SitLine, SitShip

PERM = "IW_LATE_SHIP"
S = Iw.Status
AFTER_MRA = {S.MRA_ISSUED, S.ERP_IN_PROGRESS, S.RECON_COMPLETE, S.DOCUMENTS_COMPLETE, S.CLOSED, S.REOPENED}
SHIP_OK = {SitShip.Status.IN_SIT, SitShip.Status.PARTIAL, SitShip.Status.REMOVED_NEVER_LINKED,
           SitShip.Status.BROUGHT_BACK, SitShip.Status.LEFT_OUT_EXPLAINED}
PENDING_SHIP = {SitShip.Status.IN_SIT, SitShip.Status.PARTIAL, SitShip.Status.BROUGHT_BACK,
                SitShip.Status.REMOVED_NEVER_LINKED}
ZERO = Decimal(0)


def _lines(ship: SitShip) -> list[SitLine]:
    return list(SitLine.objects.filter(sit_import_id=ship.last_seen_id, ship_id=ship.ship_id)
                .order_by("business_line", "pack_size", "sku"))


def _n(d: Decimal) -> str:
    return format(Decimal(d).normalize(), "f")


def _dec(value, what: str) -> Decimal:
    try:
        d = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise IwError(f"{what}: enter a number.") from None
    if d <= 0:
        raise IwError(f"{what} must be more than zero.")
    return d


def irr_receipt(ship: SitShip) -> tuple[list[str], dict, list[str]]:
    """(receipt numbers, SKU -> quantity received, problems) from the IRR's Int Req Intr Rcpt rows of the Ship."""
    from inward.irr.models import IrrTransaction
    nos, got = [], defaultdict(lambda: ZERO)
    for r in IrrTransaction.objects.filter(type_key="INT REQ INTR RCPT", trx_reference=ship.ship_id):
        got[r.sku] += abs(r.no_of_pack)
        if r.receipt_no and r.receipt_no not in nos:
            nos.append(r.receipt_no)
    sit = {ln.sku: ln.quantity for ln in _lines(ship)}
    problems = []
    if not nos:
        problems.append(f"The Oracle receipt of Ship {ship.ship_id} is not in the IRR yet - import the latest IRR first.")
    else:
        for sku in sorted(set(sit) | set(got)):
            if sit.get(sku, ZERO) != got.get(sku, ZERO):
                problems.append(f"{sku}: SIT {_n(sit.get(sku, ZERO))}, received in Oracle {_n(got.get(sku, ZERO))}")
        if len(nos) > 1:
            problems.append(f"Ship {ship.ship_id} has more than one receipt in the IRR ({', '.join(nos)}).")
    return nos, dict(got), problems


def _iw(iw_no: str) -> Iw:
    no = clean_text(iw_no).upper()
    if no.isdigit():
        no = f"IW-{Iw.objects.order_by('-id').values_list('iw_no', flat=True).first()[3:7]}-{int(no):06d}"
    iw = Iw.objects.select_related("load_type", "source_org").filter(iw_no=no).first()
    if iw is None:
        raise IwError(f"IW {iw_no} not found (e.g. IW-2627-000081).")
    return iw


def check(ship_id: str, iw_no: str) -> tuple[SitShip, Iw, list[str], str]:
    """(ship, iw, blockers, receipt no)."""
    ship = SitShip.objects.filter(pk=(ship_id or "").strip()).first()
    if ship is None:
        raise IwError(f"Ship {ship_id} is not in the imported SIT.")
    iw = _iw(iw_no)
    out = []
    if iw.status not in AFTER_MRA:
        out.append(f"{iw.iw_no} is {iw.get_status_display()} - before the MRA, simply link the Ship on the IW.")
    if not iw.load_type.has_inbound_sit:
        out.append(f"Load type '{iw.load_type}' does not carry inbound SIT Ships.")
    if ship.status not in SHIP_OK or ship.pre_go_live:
        out.append(f"Ship {ship.ship_id} is {ship.get_status_display()}{' (pre-go-live)' if ship.pre_go_live else ''}.")
    if hasattr(ship, "late_add"):
        out.append(f"Ship {ship.ship_id} was already added to {ship.late_add.iw.iw_no}.")
    link = ShipLink.objects.filter(ship=ship).select_related("iw").first()
    if link:
        out.append(f"Ship {ship.ship_id} is already linked to {link.iw.iw_no}.")
    if iw.source_org_id and ship.from_org_code != iw.source_org_id:
        out.append(f"Ship {ship.ship_id} is from {ship.from_org_code} {ship.from_org_name}, {iw.iw_no} from "
                   f"{iw.source_org_id} - not the same source.")
    if ship.shipment_date and ship.shipment_date > timezone.localtime(iw.arrival_at).date():
        out.append(f"Ship {ship.ship_id} was shipped {ship.shipment_date:%d-%m-%Y}, after {iw.iw_no} arrived.")
    nos, _, problems = irr_receipt(ship)
    out += problems
    if nos and ErpReceipt.objects.filter(receipt_no__in=nos).exists():
        out.append(f"Receipt {', '.join(nos)} is already entered on an IW.")
    if ApprovalRequest.objects.filter(permission_id=PERM, entity_type="ship", entity_id=ship.ship_id,
                                      status=ApprovalRequest.Status.PENDING).exists():
        out.append(f"Ship {ship.ship_id}: a request to add it is already waiting for the CFA Manager.")
    return ship, iw, out, (nos[0] if nos else "")


def _charge_record(iw: Iw):
    from inward.iw.coload import charge_iw
    from inward.iw.models import UnloadingRecord
    lead = charge_iw(iw)
    return lead, UnloadingRecord.objects.filter(iw=lead).first()


def request(user: User, ship_id: str, iw_no: str, reason: str, gross_kg, packages, declared: bool,
            unloading: str, extra_tonnage="", payment_mode: str = "", payment_ref: str = "") -> ApprovalRequest:
    from inward.accounts.approvals import submit
    from inward.iw.models import UnloadingRecord
    ship, iw, blockers, receipt = check(ship_id, iw_no)
    if blockers:
        raise IwError(" ".join(blockers))
    reason = clean_text(reason)
    if len(reason) < 10:
        raise IwError("Write how it was missed (e.g. came on the same vehicle TN544068, missed at unloading).")
    if not declared:
        raise IwError("Confirm with the godown that this Ship was received in full - no short, excess or damage.")
    kg = _dec(gross_kg, "Gross weight (kg) of the Ship")
    if kg > 60000:
        raise IwError("Gross weight must be in kg, at most 60,000.")
    pkgs = _dec(packages, "Packages of the Ship")
    payload = {"iw_no": f"{iw.iw_no} + Ship {ship.ship_id}", "iw_pk": iw.pk, "receipt_no": receipt,
               "gross_kg": str(kg), "packages": str(pkgs), "unloading": unloading}
    lead, rec = _charge_record(iw)
    if unloading == LateShip.Unloading.COLLECTED:
        if rec is None or rec.status in (UnloadingRecord.Status.EXEMPT, UnloadingRecord.Status.EXEMPT_REQUESTED):
            raise IwError(f"The unloading of {lead.iw_no} is not recorded or is Exempt - an additional charge cannot "
                          "be added; choose 'Left as already recorded'.")
        t = _dec(extra_tonnage or (kg / 1000), "Additional tonnage").quantize(Decimal("0.001"))
        if payment_mode not in UnloadingRecord.Mode.values:
            raise IwError("Choose how the additional charge was paid (cash, UPI, bank transfer or other).")
        payload.update({"extra_tonnage": str(t), "extra_charge": str((t * rec.rate).quantize(Decimal("0.01"))),
                        "rate": str(rec.rate), "charge_iw": lead.iw_no, "payment_mode": payment_mode,
                        "payment_ref": clean_text(payment_ref)[:60]})
    elif unloading != LateShip.Unloading.AS_RECORDED:
        raise IwError("Choose the unloading: left as already recorded, or the additional charge collected.")
    lines = _lines(ship)
    pieces = sum((ln.quantity for ln in lines), ZERO)
    last = iw.mras.first()
    payload.update({
        "track": f"Ship {ship.ship_id} from {ship.from_org_code} {ship.from_org_name} - came with {iw.iw_no} "
                 f"(vehicle {iw.vehicle_no}), missed on the IW; MRA {last.label if last else '-'} went without it",
        "notes": [f"Oracle receipt {receipt}: {len(lines)} SKU(s), {_n(pieces)} pieces = the SIT (received in full)",
                  f"Gross {_n(kg)} kg, {_n(pkgs)} package(s) - added to the package counts",
                  (f"Unloading: additional Rs {payload['extra_charge']} collected ({payload['extra_tonnage']} t x Rs "
                   f"{payload['rate']}) on {payload['charge_iw']}" if unloading == LateShip.Unloading.COLLECTED
                   else "Unloading: left as already recorded"),
                  f"{iw.iw_no} is {iw.get_status_display()}" + (" - it is reopened" if iw.status == S.CLOSED else "")
                  + "; MRA R" + f"{(last.revision + 1) if last else 1:02d} then goes to the source again"]})
    return submit(user, PERM, "ship", ship.ship_id, reason[:300], payload=payload)


@transaction.atomic
def apply(req: ApprovalRequest, approver: User) -> LateShip:
    from inward.core.models import BusinessLineWarehouse
    from inward.iw.models import UnloadingRecord
    from inward.iw.unloading import WAREHOUSE_ORDER
    p = req.payload or {}
    iw = Iw.objects.select_for_update().get(pk=p["iw_pk"])
    ship, _, blockers, receipt = check(req.entity_id, iw.iw_no)
    blockers = [b for b in blockers if "already waiting" not in b]
    if blockers:
        raise IwError(" ".join(blockers))
    last = iw.mras.first()
    before = iw.status
    if iw.status == S.CLOSED:
        c = iw.closures.first()
        if c:
            c.reopened_at, c.reopen_reason = timezone.now(), f"Missed Ship {ship.ship_id} added: {req.reason}"[:500]
            c.save(update_fields=["reopened_at", "reopen_reason"])
    link = ShipLink.objects.create(iw=iw, ship=ship, baseline_import=ship.last_seen, gross_kg=Decimal(p["gross_kg"]),
                                   linked_by=req.requested_by)
    from inward.domain.units import MeasureFamily, expected_measure
    wh = dict(BusinessLineWarehouse.objects.values_list("business_line", "warehouse"))
    by_wh = defaultdict(lambda: ZERO)
    lines = _lines(ship)
    for ln in lines:
        fam = MeasureFamily(ln.measure_family) if ln.measure_family else None
        ShipLinkLine.objects.create(link=link, sku=ln.sku, floor_sku=ln.floor_sku, description=ln.description,
                                    business_line=ln.business_line, uom=ln.uom, measure_family=ln.measure_family,
                                    is_empty_packing=ln.is_empty_packing, pack_size=ln.pack_size,
                                    sit_quantity=ln.quantity, quantity=ln.quantity,
                                    measure=expected_measure(ln.pack_size, ln.quantity, fam))
        w = wh.get(ln.business_line, "")
        by_wh[w if w in WAREHOUSE_ORDER else "OTHER"] += ln.quantity
    ErpReceipt.objects.create(iw=iw, kind=ErpReceipt.Kind.NORMAL, ship_link=link, receipt_no=receipt,
                              entered_by=req.requested_by)
    main = max(by_wh, key=by_wh.get) if by_wh else "OTHER"
    PackageCount.objects.update_or_create(iw=iw, warehouse=main, group=f"LATE{ship.ship_id}"[:20], defaults={
        "label": f"Ship {ship.ship_id} - added after MRA"[:60], "unit": "packages", "count": Decimal(p["packages"]),
        "sort_order": 90})
    extra = None
    if p.get("unloading") == LateShip.Unloading.COLLECTED:
        lead, rec = _charge_record(iw)
        rec = UnloadingRecord.objects.select_for_update().get(pk=rec.pk)
        snap = {"tonnage": str(rec.tonnage), "charge": str(rec.charge), "paid": str(rec.paid_amount)}
        extra = Decimal(p["extra_charge"])
        rec.tonnage += Decimal(p["extra_tonnage"])
        rec.charge += extra
        rec.paid_amount += extra
        rec.version += 1
        rec.save(update_fields=["tonnage", "charge", "paid_amount", "version", "updated_at"])
        audit.record("UNLOADING_LATE_SHIP_CHARGE", "iw", lead.pk, user=approver, iw_id=lead.pk, before=snap,
                     after={"tonnage": str(rec.tonnage), "charge": str(rec.charge), "paid": str(rec.paid_amount),
                            "added": str(extra), "ship": ship.ship_id, "for": iw.iw_no,
                            "mode": p.get("payment_mode"), "ref": p.get("payment_ref")})
    late = LateShip.objects.create(
        iw=iw, ship=ship, link=link, reason=req.reason[:300], receipt_no=receipt, gross_kg=Decimal(p["gross_kg"]),
        packages=Decimal(p["packages"]), unloading=p.get("unloading"),
        extra_tonnage=Decimal(p["extra_tonnage"]) if extra is not None else None, extra_charge=extra,
        payment_mode=p.get("payment_mode", ""), payment_ref=p.get("payment_ref", ""),
        mra_before=last.label if last else "", iw_status_before=before, requested_by=req.requested_by,
        approved_by=approver)
    if ship.status != SitShip.Status.IN_SIT and ship.status != SitShip.Status.PARTIAL:
        ship.status = SitShip.Status.PROCESSED
        ship.save(update_fields=["status"])
    from inward.core.exceptions import NEVER_LINKED, open_critical
    who = approver.full_name or approver.username
    for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship", entity_id=ship.ship_id):
        e.resolved_at, e.resolved_by = timezone.now(), approver
        e.resolution_note = f"Missed on {iw.iw_no} - added after the MRA, approved by {who}: {req.reason}"[:500]
        e.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
    iw.status = S.PHYSICALLY_VERIFIED          # MRA R02+ is issued from here and mailed to the source again
    iw.version += 1
    iw.save(update_fields=["status", "version", "updated_at"])
    audit.record("IW_LATE_SHIP_ADDED", "iw", iw.pk, user=approver, iw_id=iw.pk, before={"status": before},
                 after={"ship": ship.ship_id, "receipt_no": receipt, "reason": req.reason, "mra_before": late.mra_before,
                        "packages": p["packages"], "gross_kg": p["gross_kg"], "unloading": late.unloading,
                        "extra_charge": str(extra) if extra is not None else None,
                        "requested_by": str(req.requested_by)})
    return late


def mra_reason(iw: Iw) -> str:
    """Suggested 'what changed' for the next MRA revision while a missed Ship waits for it."""
    late = [x for x in open_list() if x.iw_id == iw.pk]
    return "; ".join(f"Ship {x.ship_id} added - came on this vehicle, missed on {x.mra_before or 'the MRA'}"
                     for x in late)[:250]


def open_list() -> list[LateShip]:
    """Missed Ships added whose IW has not issued a new MRA yet."""
    out = []
    for x in LateShip.objects.select_related("iw", "ship", "approved_by"):
        if not x.iw.mras.filter(issued_at__gt=x.approved_at).exists():
            out.append(x)
    return out


# ---------------------------------------------------------------- the check at the MRA

def same_source_pending(iw: Iw) -> list[SitShip]:
    """Ships of the IW's source still pending (in SIT or left out), shipped before the vehicle arrived, linked to no
    IW and not yet confirmed 'not on this vehicle'."""
    if not iw.source_org_id or not iw.load_type.has_inbound_sit:
        return []
    day = timezone.localtime(iw.arrival_at).date()
    done = set(MraShipCheck.objects.filter(iw=iw).values_list("ship_id", flat=True))
    linked = set(ShipLink.objects.values_list("ship_id", flat=True))
    qs = SitShip.objects.filter(from_org_code=iw.source_org_id, status__in=PENDING_SHIP, pre_go_live=False,
                                shipment_date__lte=day).order_by("shipment_date", "ship_id")
    return [s for s in qs if s.ship_id not in linked and s.ship_id not in done]


@transaction.atomic
def confirm_not_on_vehicle(user: User, iw_pk: int, ship_ids: list[str]) -> int:
    require(user, "MRA_ISSUE")
    iw = Iw.objects.select_for_update().get(pk=iw_pk)
    allowed = {s.ship_id for s in same_source_pending(iw)}
    ids = [i for i in dict.fromkeys(ship_ids) if i in allowed]
    if not ids:
        raise IwError("Tick the Ships that did not come on this vehicle.")
    for i in ids:
        MraShipCheck.objects.create(iw=iw, ship_id=i, confirmed_by=user)
    audit.record("MRA_SHIPS_NOT_ON_VEHICLE", "iw", iw.pk, user=user, iw_id=iw.pk, after={"ships": ids})
    return len(ids)
