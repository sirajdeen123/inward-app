"""Critical exceptions: resolve them (28-Nov-2026, IW-2627-000079 could not close).

A Ship that drops out of one SIT report while not linked raises SHIP_REMOVED_NEVER_LINKED. When the Ship is back in
a later SIT report, or is linked to an IW, that exception is resolved automatically (the Ship was not processed
without a vehicle). Every other critical exception is explained on the Critical exceptions screen: the supervisor
writes what happened, the CFA Manager approves (EXCEPTION_RESOLVE); the CFA Manager may resolve directly."""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from inward.accounts.models import ApprovalRequest, User
from inward.core import audit
from inward.core.models import ExceptionEvent

RESOLVE = "EXCEPTION_RESOLVE"
NEVER_LINKED = "SIT_SHIP_REMOVED_NEVER_LINKED"


class ExceptionError(Exception):
    pass


def open_critical():
    return ExceptionEvent.objects.filter(severity="CRITICAL", resolved_at__isnull=True)


def auto_resolve_ship(ship_ids, note: str) -> int:
    """Resolve the open 'removed but never linked' exceptions of these Ships (system, audited)."""
    n = 0
    for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship", entity_id__in=list(ship_ids)):
        e.resolved_at, e.resolution_note = timezone.now(), note[:500]
        e.save(update_fields=["resolved_at", "resolution_note"])
        audit.record("EXCEPTION_AUTO_RESOLVED", "exception", e.pk, after={"code": e.code, "ship": e.entity_id,
                                                                           "note": e.resolution_note})
        n += 1
    return n


def _pending_ids() -> set[str]:
    return set(ApprovalRequest.objects.filter(permission_id=RESOLVE, entity_type="exception",
                                              status=ApprovalRequest.Status.PENDING).values_list("entity_id", flat=True))


def rows(resolved: bool = False, limit: int = 100) -> list[dict]:
    """The screen: each exception with what the app knows of its Ship / IW."""
    from inward.iw.models import Iw, ShipLink
    from inward.sit.models import SitLine, SitShip
    qs = (ExceptionEvent.objects.filter(severity="CRITICAL").exclude(resolved_at=None).select_related("resolved_by")
          .order_by("-resolved_at")[:limit] if resolved else open_critical().order_by("created_at"))
    qs = list(qs)
    ships = {e.entity_id for e in qs if e.entity_type == "ship"}
    info = {s.ship_id: s for s in SitShip.objects.filter(ship_id__in=ships)}
    links = {l.ship_id: l.iw for l in ShipLink.objects.filter(ship_id__in=ships).select_related("iw")}
    lines: dict = {}
    for ln in SitLine.objects.filter(ship_id__in=ships).order_by("sit_import_id"):
        lines.setdefault(ln.ship_id, {})[ln.sku] = ln.quantity        # the last SIT report that had the Ship
    iws = {str(i.pk): i for i in Iw.objects.filter(pk__in=[int(e.entity_id) for e in qs if e.entity_type == "iw"
                                                           and e.entity_id.isdigit()])}
    pending = _pending_ids()
    out = []
    for e in qs:
        s = info.get(e.entity_id) if e.entity_type == "ship" else None
        iw = links.get(e.entity_id) if e.entity_type == "ship" else iws.get(e.entity_id)
        out.append({"e": e, "what": f"Ship {e.entity_id}" if e.entity_type == "ship" else
                    (iw.iw_no if iw else f"{e.entity_type} {e.entity_id}"), "ship": s, "iw": iw,
                    "lines": sorted(lines.get(e.entity_id, {}).items()), "pending": str(e.pk) in pending})
    return out


def request_resolve(user: User, pk: int, note: str) -> ApprovalRequest:
    from inward.accounts.approvals import submit
    e = ExceptionEvent.objects.get(pk=pk)
    if e.resolved_at:
        raise ExceptionError("This exception is already resolved.")
    note = " ".join((note or "").split())
    if len(note) < 10:
        raise ExceptionError("Write what happened (e.g. received in Oracle on receipt 44671 with IW-2627-000079).")
    if str(e.pk) in _pending_ids():
        raise ExceptionError("A resolution of this exception is already waiting for the CFA Manager.")
    what = f"Ship {e.entity_id}" if e.entity_type == "ship" else f"{e.entity_type} {e.entity_id}"
    return submit(user, RESOLVE, "exception", e.pk, note[:300], payload={
        "iw_no": what, "track": f"{what}: {e.message[:200]}",
        "notes": [f"Raised {timezone.localtime(e.created_at):%d-%m-%Y %H:%M} ({e.code})"]})


@transaction.atomic
def apply_resolve(req: ApprovalRequest, approver: User) -> None:
    e = ExceptionEvent.objects.select_for_update().get(pk=int(req.entity_id))
    if e.resolved_at:
        raise ExceptionError("This exception is already resolved.")
    e.resolved_at, e.resolved_by, e.resolution_note = timezone.now(), approver, req.reason[:500]
    e.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
    if e.code == NEVER_LINKED and e.entity_type == "ship":
        from inward.sit.leftout import explained
        explained(e.entity_id, approver, req.reason)
    audit.record("EXCEPTION_RESOLVED", "exception", e.pk, user=approver,
                 after={"code": e.code, "entity": f"{e.entity_type} {e.entity_id}", "note": req.reason,
                        "requested_by": str(req.requested_by)})
