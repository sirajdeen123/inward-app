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
    pending.update(pending_batches())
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


# ---------------------------------------------------------------- pre-go-live vehicles (28-Nov-2026)
# Most Ships left out on go-live day were vehicles that came before go-live: their Oracle receipt was started or
# posted a few days after go-live. They need no IW. The clerk ticks them (only Ships shipped before go-live), gives
# the arrival date (before go-live) and a reason; the app adds each Ship's receipt from the IRR; the CFA Manager
# approves the batch once. Each Ship is marked Pre-go-live and its exception resolved; never linkable.
PRE_GO_LIVE = "SIT_PRE_GO_LIVE_SETTLE"


def go_live():
    from inward.irrecon.engine import _go_live
    return _go_live()


def irr_receipts(ship_ids) -> dict:
    """Ship -> [(receipt no, [dates])] of its Int Req Intr Rcpt rows in the IRR."""
    from inward.irr.models import IrrTransaction
    out: dict = {}
    for ship, no, day in (IrrTransaction.objects.filter(type_key="INT REQ INTR RCPT", trx_reference__in=list(ship_ids))
                          .values_list("trx_reference", "receipt_no", "trx_date").distinct().order_by("trx_date")):
        d = out.setdefault(ship, {}).setdefault(no, [])
        if day not in d:
            d.append(day)
    return {s: list(v.items()) for s, v in out.items()}


def pending_batches() -> dict:
    """Ship -> the pending pre-go-live request it is in."""
    out = {}
    for r in ApprovalRequest.objects.filter(permission_id=PRE_GO_LIVE, status=ApprovalRequest.Status.PENDING):
        for s in (r.payload or {}).get("ships", []):
            out[s["ship"]] = r
    return out


def pre_go_live_candidates() -> list[dict]:
    """Left-out Ships shipped before go-live, not waiting on any request."""
    gl = go_live()
    ships = list(SitShip.objects.filter(status=SitShip.Status.REMOVED_NEVER_LINKED, pre_go_live=False,
                                        shipment_date__lt=gl).order_by("shipment_date", "ship_id"))
    busy = set(pending_batches()) | set(ApprovalRequest.objects.filter(
        permission_id__in=[BRING_BACK, "SIT_PAPER_TRANSFER"], status=ApprovalRequest.Status.PENDING)
        .values_list("entity_id", flat=True))
    busy |= {str(e.entity_id) for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship").filter(
        pk__in=[int(x) for x in ApprovalRequest.objects.filter(permission_id="EXCEPTION_RESOLVE",
                                                                status=ApprovalRequest.Status.PENDING)
                .values_list("entity_id", flat=True) if str(x).isdigit()])}
    rc = irr_receipts([s.ship_id for s in ships])
    return [{"ship": s, "receipts": rc.get(s.ship_id, []), "pieces": sum((ln.quantity for ln in _lines(s)), 0)}
            for s in ships if s.ship_id not in busy]


def request_pre_go_live(user: User, ship_ids: list[str], arrived_on, reason: str) -> ApprovalRequest:
    from inward.accounts.approvals import submit
    gl = go_live()
    ids = list(dict.fromkeys(x.strip() for x in ship_ids if x and x.strip()))
    reason = " ".join((reason or "").split())
    if not ids:
        raise LeftOutError("Tick the Ships whose vehicle came before go-live.")
    if arrived_on is None:
        raise LeftOutError("Give the date the vehicle(s) arrived (before go-live).")
    if arrived_on >= gl:
        raise LeftOutError(f"The vehicle must have arrived before go-live ({gl:%d-%m-%Y}). A vehicle that came on or "
                           "after go-live needed an IW: bring the Ship back, explain it or make it a paper transfer.")
    if len(reason) < 10:
        raise LeftOutError("Write why (e.g. vehicles unloaded before go-live, receipts posted in Oracle afterwards).")
    ok = {c["ship"].ship_id: c for c in pre_go_live_candidates()}
    bad = [i for i in ids if i not in ok]
    if bad:
        raise LeftOutError(f"Not a left-out Ship shipped before go-live ({gl:%d-%m-%Y}), or already waiting on a "
                           f"request: {', '.join(bad)}.")
    late = [i for i in ids if ok[i]["ship"].shipment_date and ok[i]["ship"].shipment_date > arrived_on]
    if late:
        raise LeftOutError(f"Shipped after the arrival date {arrived_on:%d-%m-%Y}: {', '.join(late)}. Tick them in a "
                           "separate request with their own arrival date.")
    ships = []
    for i in ids:
        c = ok[i]
        s = c["ship"]
        rcs = [f"{no} ({', '.join(d.strftime('%d-%m') for d in days)})" for no, days in c["receipts"]]
        ships.append({"ship": i, "from": f"{s.from_org_code} {s.from_org_name}"[:80],
                      "shipped": s.shipment_date.strftime("%d-%m-%Y") if s.shipment_date else "",
                      "pieces": f"{c['pieces']:g}", "receipts": rcs})
    no_rc = [x["ship"] for x in ships if not x["receipts"]]
    notes = [f"Ship {x['ship']} from {x['from']}, shipped {x['shipped']}, {x['pieces']} pcs - receipt "
             + ("; ".join(x["receipts"]) or "NOT in the IRR") for x in ships]
    if no_rc:
        notes.insert(0, f"No Oracle receipt in the IRR yet for {', '.join(no_rc)}")
    return submit(user, PRE_GO_LIVE, "ship_batch", f"{ids[0]}+{len(ids) - 1}"[:64], reason[:300], payload={
        "iw_no": f"{len(ids)} Ship(s)",
        "track": f"{len(ids)} Ship(s) left out of SIT - pre-go-live vehicles, arrived {arrived_on:%d-%m-%Y} "
                 f"(go-live {gl:%d-%m-%Y})",
        "arrived_on": arrived_on.isoformat(), "ships": ships, "notes": notes})


@transaction.atomic
def apply_pre_go_live(req: ApprovalRequest, approver: User) -> None:
    from datetime import date
    p = req.payload or {}
    who = approver.full_name or approver.username
    arrived = date.fromisoformat(p["arrived_on"]).strftime("%d-%m-%Y") if p.get("arrived_on") else "-"
    done = []
    for x in p.get("ships", []):
        ship = SitShip.objects.select_for_update().filter(pk=x["ship"]).first()
        if ship is None or ship.pre_go_live or ship.status != SitShip.Status.REMOVED_NEVER_LINKED:
            continue                                     # settled meanwhile (back in SIT, brought back, explained)
        ship.pre_go_live, ship.pre_go_live_by = True, approver
        ship.save(update_fields=["pre_go_live", "pre_go_live_by"])
        note = (f"Pre-go-live vehicle (arrived {arrived}) - receipt {'; '.join(x.get('receipts') or []) or 'not in the IRR'}"
                f" posted after go-live; approved by {who}: {req.reason}")
        for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship", entity_id=ship.ship_id):
            e.resolved_at, e.resolved_by, e.resolution_note = timezone.now(), approver, note[:500]
            e.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
        audit.record("SIT_SHIP_PRE_GO_LIVE_SETTLED", "ship", ship.ship_id, user=approver,
                     after={"arrived_on": p.get("arrived_on"), "receipts": x.get("receipts"), "reason": req.reason,
                            "requested_by": str(req.requested_by)})
        done.append(ship.ship_id)
    if not done:
        raise LeftOutError("None of these Ships is still left out of SIT - nothing to settle.")
