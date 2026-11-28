"""Ships left out of the SIT without an IW (decision 28-Nov-2026; pre-go-live Ships are not concerned).

A Ship that drops out of a SIT report while not linked to any IW stays in the app as 'Left out of SIT':
- the Clerk and the Godown are mailed at once, Cc the CFA Manager (Notification e-mails: SIT_LEFT_OUT), and it is on
  the Operations page, the SIT screen and the 09:30 daily report until it is settled;
- back in a later SIT report: In SIT again, the exception is resolved automatically;
- the vehicle came (or comes): the clerk asks to bring it back, the CFA Manager approves (SIT_BRING_BACK) - the Ship
  can then be linked with its last SIT quantities; the IRR reconciliation still proves the receipt;
- no vehicle will come (received in Oracle, cancelled, moved): the supervisor explains, the CFA Manager approves on
  Critical exceptions - 'Left out - explained', never linkable, kept on record."""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from inward.accounts.models import ApprovalRequest, User
from inward.core import audit
from inward.core.exceptions import NEVER_LINKED, open_critical
from inward.sit.models import SitLine, SitShip

BRING_BACK = "SIT_BRING_BACK"
PURPOSE = "SIT_LEFT_OUT"


class LeftOutError(Exception):
    pass


def _lines(ship: SitShip) -> list[SitLine]:
    return list(SitLine.objects.filter(sit_import_id=ship.last_seen_id, ship_id=ship.ship_id)
                .order_by("business_line", "pack_size", "sku"))


def alert(ship_ids: list[str], system_date, user: User | None = None) -> None:
    """One mail for the Ships left out of this SIT report (called by the SIT import)."""
    from inward.iw import comms
    from inward.iw.models import MailMessage
    from inward.iw.reports import _system_user
    ships = list(SitShip.objects.filter(ship_id__in=ship_ids, pre_go_live=False).order_by("ship_id"))
    if not ships:
        return
    to, cc, _ = comms.internal(PURPOSE)
    to = list(dict.fromkeys(to))                       # Clerk and Godown may share one address
    cc = [a for a in dict.fromkeys(cc) if a not in to]
    sender = user if getattr(user, "is_authenticated", False) else _system_user()
    if (not to and not cc) or sender is None:
        return
    rows = [{"ship": s, "lines": _lines(s), "pieces": sum((ln.quantity for ln in _lines(s)), 0)} for s in ships]
    day = f"{system_date:%d-%m-%Y}" if system_date else timezone.localdate().strftime("%d-%m-%Y")
    subject = (f"Ship{'s' if len(ships) > 1 else ''} left out of SIT without an IW - "
               f"{', '.join(s.ship_id for s in ships[:5])}{' ...' if len(ships) > 5 else ''} - SIT {day} - "
               f"Depot {comms._branding(None)['depot_code']}")
    comms._queue(None, MailMessage.Purpose.SIT_LEFT_OUT, None, f"SIT-LEFT {day}", to or cc, cc if to else [], subject,
                 "sit/mail/left_out.html", {"rows": rows, "day": day},
                 [], sender)


def rows() -> list[dict]:
    """The 'Left out of SIT' screen: open ones first, then brought back (not linked yet), then explained."""
    from inward.iw.models import ShipLink
    order = [SitShip.Status.REMOVED_NEVER_LINKED, SitShip.Status.BROUGHT_BACK, SitShip.Status.LEFT_OUT_EXPLAINED]
    ships = list(SitShip.objects.filter(status__in=order, pre_go_live=False).select_related("last_seen"))
    ids = [s.ship_id for s in ships]
    exc = {}
    for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship", entity_id__in=ids):
        exc.setdefault(e.entity_id, e)
    from inward.core.models import ExceptionEvent
    done = {}
    for e in (ExceptionEvent.objects.filter(code=NEVER_LINKED, entity_type="ship", entity_id__in=ids)
              .exclude(resolved_at=None).select_related("resolved_by").order_by("resolved_at")):
        done[e.entity_id] = e
    left_at = {}
    for e in ExceptionEvent.objects.filter(code=NEVER_LINKED, entity_type="ship", entity_id__in=ids).order_by("created_at"):
        left_at.setdefault(e.entity_id, e.created_at)
    links = {l.ship_id: l.iw for l in ShipLink.objects.filter(ship_id__in=ids).select_related("iw")}
    pending = {r.entity_id: r for r in ApprovalRequest.objects.filter(
        permission_id__in=[BRING_BACK, "EXCEPTION_RESOLVE"], status=ApprovalRequest.Status.PENDING)}
    out = []
    for s in sorted(ships, key=lambda s: (order.index(s.status), s.ship_id)):
        e = exc.get(s.ship_id)
        lines = _lines(s)
        out.append({"ship": s, "lines": lines, "pieces": sum((ln.quantity for ln in lines), 0), "exception": e,
                    "settled": done.get(s.ship_id), "left_at": left_at.get(s.ship_id), "iw": links.get(s.ship_id),
                    "pending": pending.get(s.ship_id) or (pending.get(str(e.pk)) if e else None)})
    return out


def open_count() -> int:
    return SitShip.objects.filter(status=SitShip.Status.REMOVED_NEVER_LINKED, pre_go_live=False).count()


def request_bring_back(user: User, ship_id: str, vehicle: str, lr: str, reason: str) -> ApprovalRequest:
    from inward.accounts.approvals import submit
    ship = SitShip.objects.filter(pk=ship_id).first()
    if ship is None or ship.status != SitShip.Status.REMOVED_NEVER_LINKED or ship.pre_go_live:
        raise LeftOutError(f"Ship {ship_id} is not left out of SIT.")
    vehicle, lr, reason = (" ".join((x or "").split()) for x in (vehicle, lr, reason))
    if not vehicle:
        raise LeftOutError("Give the vehicle number that brought (or brings) this Ship.")
    if len(reason) < 10:
        raise LeftOutError("Write why the Ship must be linked although it left the SIT.")
    if ApprovalRequest.objects.filter(permission_id=BRING_BACK, entity_type="ship", entity_id=ship_id,
                                      status=ApprovalRequest.Status.PENDING).exists():
        raise LeftOutError(f"Ship {ship_id}: a bring-back request is already waiting for the CFA Manager.")
    lines = _lines(ship)
    return submit(user, BRING_BACK, "ship", ship_id, reason[:300], payload={
        "iw_no": f"Ship {ship_id}", "track": f"Ship {ship_id} from {ship.from_org_code} {ship.from_org_name} - left out of "
                                            f"SIT, bring back to link",
        "vehicle": vehicle[:20], "lr": lr[:40],
        "notes": [f"Vehicle {vehicle}" + (f", LR {lr}" if lr else ""),
                  f"Last SIT: {len(lines)} SKU(s), {sum((ln.quantity for ln in lines), 0):g} pieces"
                  + (f", shipped {ship.shipment_date:%d-%m-%Y}" if ship.shipment_date else "")]})


@transaction.atomic
def apply_bring_back(req: ApprovalRequest, approver: User) -> None:
    ship = SitShip.objects.select_for_update().get(pk=req.entity_id)
    if ship.status != SitShip.Status.REMOVED_NEVER_LINKED:
        raise LeftOutError(f"Ship {ship.ship_id} is no longer left out ({ship.get_status_display()}).")
    ship.status = SitShip.Status.BROUGHT_BACK
    ship.save(update_fields=["status"])
    who = approver.full_name or approver.username
    note = (f"Brought back to link - approved by {who} on {timezone.localdate():%d-%m-%Y} "
            f"(vehicle {req.payload.get('vehicle', '')}): {req.reason}")
    for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship", entity_id=ship.ship_id):
        e.resolved_at, e.resolved_by, e.resolution_note = timezone.now(), approver, note[:500]
        e.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
    audit.record("SIT_SHIP_BROUGHT_BACK", "ship", ship.ship_id, user=approver,
                 after={"reason": req.reason, "vehicle": req.payload.get("vehicle"), "lr": req.payload.get("lr"),
                        "requested_by": str(req.requested_by)})


def explained(ship_id: str, approver: User, note: str) -> None:
    """The exception of a left-out Ship resolved on Critical exceptions: 'Left out - explained', never linkable."""
    n = SitShip.objects.filter(pk=ship_id, status=SitShip.Status.REMOVED_NEVER_LINKED).update(
        status=SitShip.Status.LEFT_OUT_EXPLAINED)
    if n:
        audit.record("SIT_SHIP_LEFT_OUT_EXPLAINED", "ship", ship_id, user=approver, after={"note": note})
