"""Paper transfers - no material moved (decision 28-Nov-2026).

A source depot raises a stock transfer to us and then cancels it: the Ship is in our SIT, but no vehicle and no
material will ever come. The source asks us to receive it in Oracle and transfer it back to them - paper only.
Such a Ship must never be linked to an IW (no MRA, no unloading, no IW number), yet both Oracle legs must be proved:

1. the clerk / supervisor marks the Ship (still in SIT, or left out of SIT) with the reason, who at the source asked,
   the source's request as evidence (mail / PDF / screenshot - mandatory) and the declaration that no vehicle and no
   material for it came to the depot; the CFA Manager approves (SIT_PAPER_TRANSFER); the CFA Manager is mailed;
2. the Ship becomes 'Paper transfer - no material': never linkable, no alarm when it leaves the SIT;
3. the clerk records our Oracle paper receipt no and the return transfer to the source (its Shipping ID);
4. the IRR proves it: the receipt (Int Req Intr Rcpt of this Ship) has the SIT SKUs and quantities, and the return
   (Int Order Intr Ship of the return Shipping ID) sends the same back - 'Paper transfer reconciled - net zero';
   not proved within 3 days of the approval (feature flag paper_transfer_return_days): red on the register, the
   Operations page and the 09:30 daily report.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from inward.accounts.models import ApprovalRequest, User
from inward.core import audit, documents
from inward.core.exceptions import NEVER_LINKED, open_critical
from inward.sit.models import PaperTransfer, SitLine, SitShip

PERM = "SIT_PAPER_TRANSFER"
PURPOSE = "SIT_PAPER_TRANSFER"
RECEIPT = "INT REQ INTR RCPT"
SHIP = "INT ORDER INTR SHIP"
EVIDENCE_MAX = 10 * 1024 * 1024
EVIDENCE_TYPES = {".pdf": "application/pdf", ".eml": "message/rfc822", ".msg": "application/vnd.ms-outlook",
                  ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
MARKABLE = (SitShip.Status.IN_SIT, SitShip.Status.PARTIAL, SitShip.Status.REMOVED_NEVER_LINKED,
            SitShip.Status.LEFT_OUT_EXPLAINED)
ZERO = Decimal(0)


class PaperError(Exception):
    pass


def return_days() -> int:
    from inward.core.models import FeatureFlag
    f = FeatureFlag.objects.filter(key="paper_transfer_return_days").first()
    try:
        return max(int((f.value or {}).get("value")), 0) if f else 3
    except (TypeError, ValueError):
        return 3


def _lines(ship: SitShip) -> list[SitLine]:
    return list(SitLine.objects.filter(sit_import_id=ship.last_seen_id, ship_id=ship.ship_id)
                .order_by("business_line", "pack_size", "sku"))


def _clean(x: str) -> str:
    return " ".join((x or "").split())


def _blocker(ship: SitShip | None, ship_id: str) -> str:
    from inward.iw.models import ShipLink
    if ship is None:
        return f"Ship {ship_id} is not in the imported SIT."
    if ship.pre_go_live:
        return f"Ship {ship_id} is marked Pre-go-live."
    if hasattr(ship, "paper_transfer"):
        return f"Ship {ship_id} is already paper transfer {ship.paper_transfer.number}."
    if ship.status not in MARKABLE:
        return f"Ship {ship_id} is {ship.get_status_display()} - it cannot be a paper transfer."
    link = ShipLink.objects.filter(ship_id=ship_id).select_related("iw").first()
    if link:
        return (f"Ship {ship_id} is linked to {link.iw.iw_no} - material came with a vehicle. Unlink it first if that "
                "was a mistake.")
    return ""


def can_mark(ship: SitShip) -> bool:
    return not _blocker(ship, ship.ship_id)


def request(user: User, ship_id: str, reason: str, asked_by: str, declared: bool, upload) -> ApprovalRequest:
    """The clerk / supervisor asks; the CFA Manager approves (a CFA Manager's own request applies at once)."""
    from inward.accounts.approvals import submit
    ship = SitShip.objects.filter(pk=ship_id).first()
    why = _blocker(ship, ship_id)
    if why:
        raise PaperError(why)
    reason, asked_by = _clean(reason), _clean(asked_by)
    if len(reason) < 10:
        raise PaperError("Write why it is a paper transfer (e.g. source cancelled the consignment, asked to receive "
                         "and transfer back).")
    if len(asked_by) < 3:
        raise PaperError("Give who at the source asked for it (name / e-mail).")
    if not declared:
        raise PaperError("Confirm that no vehicle and no material for this Ship came to the depot.")
    if upload is None:
        raise PaperError("Attach the source's request (their mail as PDF / EML, or a screenshot) - it is mandatory.")
    name = upload.name or "evidence"
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in EVIDENCE_TYPES:
        raise PaperError("The evidence must be a PDF, EML / MSG mail or a picture (PNG / JPG).")
    data = upload.read()
    if not data or len(data) > EVIDENCE_MAX:
        raise PaperError("The evidence file is empty or larger than 10 MB.")
    if ApprovalRequest.objects.filter(permission_id=PERM, entity_type="ship", entity_id=ship_id,
                                      status=ApprovalRequest.Status.PENDING).exists():
        raise PaperError(f"Ship {ship_id}: a paper transfer request is already waiting for the CFA Manager.")
    doc = documents.store(data, filename=name[:200], content_type=EVIDENCE_TYPES[ext],
                          doc_type="PAPER_TRANSFER_EVIDENCE", user=user, links=[("ship", ship_id, "EVIDENCE")])
    lines = _lines(ship)
    pieces = sum((ln.quantity for ln in lines), ZERO)
    return submit(user, PERM, "ship", ship_id, reason[:300], payload={
        "iw_no": f"Ship {ship_id}",
        "track": f"Ship {ship_id} from {ship.from_org_code} {ship.from_org_name} - paper transfer, no material "
                 f"(never linked to an IW)",
        "asked_by": asked_by[:120], "evidence": str(doc.pk), "requested_at": timezone.now().isoformat(),
        "link_url": f"/sit/paper/evidence/{doc.pk}/", "link_label": f"Evidence: {doc.original_filename}",
        "notes": [f"Asked by {asked_by}", "Declared: no vehicle and no material for this Ship came to the depot",
                  f"SIT: {len(lines)} SKU(s), {pieces:g} pieces - now {ship.get_status_display()}"]})


@transaction.atomic
def apply(req: ApprovalRequest, approver: User) -> PaperTransfer:
    from inward.core.models import Document
    ship = SitShip.objects.select_for_update().get(pk=req.entity_id)
    why = _blocker(ship, ship.ship_id)
    if why:
        raise PaperError(why)
    p = req.payload or {}
    requested_at = timezone.now()
    try:
        from datetime import datetime
        requested_at = datetime.fromisoformat(p.get("requested_at")) if p.get("requested_at") else requested_at
    except ValueError:
        pass
    pt = PaperTransfer.objects.create(ship=ship, reason=req.reason[:300], asked_by=p.get("asked_by", "")[:120],
                                      evidence=Document.objects.get(pk=p["evidence"]), requested_by=req.requested_by,
                                      requested_at=requested_at, approved_by=approver)
    before = ship.status
    ship.status = SitShip.Status.PAPER_TRANSFER
    ship.save(update_fields=["status"])
    who = approver.full_name or approver.username
    note = f"Paper transfer {pt.number} - no material, approved by {who} on {timezone.localdate():%d-%m-%Y}: {req.reason}"
    for e in open_critical().filter(code=NEVER_LINKED, entity_type="ship", entity_id=ship.ship_id):
        e.resolved_at, e.resolved_by, e.resolution_note = timezone.now(), approver, note[:500]
        e.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
    audit.record("SIT_PAPER_TRANSFER_APPROVED", "ship", ship.ship_id, user=approver,
                 before={"status": before},
                 after={"number": pt.number, "reason": req.reason, "asked_by": pt.asked_by, "evidence": str(pt.evidence_id),
                        "requested_by": str(req.requested_by)})
    _mail(pt.pk)                                  # queued with the approval; the worker sends it
    return pt


def _mail(pk: int) -> None:
    from inward.iw import comms
    from inward.iw.models import MailMessage
    from inward.iw.reports import _system_user
    pt = PaperTransfer.objects.select_related("ship", "approved_by", "requested_by", "evidence").get(pk=pk)
    to, cc, _ = comms.internal(PURPOSE)
    to = list(dict.fromkeys(to))
    cc = [a for a in dict.fromkeys(cc) if a not in to]
    sender = _system_user() or pt.approved_by
    if not to and not cc:
        return
    lines = _lines(pt.ship)
    subject = (f"Paper transfer {pt.number} - Ship {pt.ship.ship_id} from {pt.ship.from_org_code} - no material - "
               f"Depot {comms._branding(None)['depot_code']}")
    comms._queue(None, MailMessage.Purpose.SIT_PAPER, None, f"PAPER {pt.number}", to or cc, cc if to else [], subject,
                 "sit/mail/paper.html", {"pt": pt, "lines": lines, "pieces": sum((ln.quantity for ln in lines), ZERO),
                                         "days": return_days()}, [], sender)


@transaction.atomic
def record_legs(user: User, pk: int, receipt_no: str, return_ship: str) -> PaperTransfer:
    from inward.accounts.services import modes_for
    if not modes_for(user, PERM) & {"REQUEST", "APPROVE"}:
        from inward.accounts.services import PermissionDenied
        raise PermissionDenied("Recording the Oracle legs needs the paper transfer permission.")
    pt = PaperTransfer.objects.select_for_update().select_related("ship").get(pk=pk)
    receipt_no, return_ship = _clean(receipt_no).replace(" ", ""), _clean(return_ship).replace(" ", "")
    if not receipt_no and not return_ship:
        raise PaperError("Enter the Oracle receipt no and / or the return Shipping ID.")
    if return_ship and return_ship == pt.ship.ship_id:
        raise PaperError("The return Shipping ID is the new transfer back to the source, not this Ship.")
    from inward.iw.models import ErpReceipt
    if receipt_no and ErpReceipt.objects.filter(receipt_no=receipt_no).exists():
        raise PaperError(f"Receipt {receipt_no} is entered on an IW - it cannot be a paper receipt.")
    other = PaperTransfer.objects.exclude(pk=pk)
    if receipt_no and other.filter(receipt_no=receipt_no).exists():
        raise PaperError(f"Receipt {receipt_no} is already on another paper transfer.")
    if return_ship and other.filter(return_ship=return_ship).exists():
        raise PaperError(f"Shipping ID {return_ship} is already on another paper transfer.")
    before = {"receipt_no": pt.receipt_no, "return_ship": pt.return_ship}
    pt.receipt_no = receipt_no or pt.receipt_no
    pt.return_ship = return_ship or pt.return_ship
    pt.legs_by, pt.legs_at, pt.reconciled_at = user, timezone.now(), None
    pt.save(update_fields=["receipt_no", "return_ship", "legs_by", "legs_at", "reconciled_at"])
    audit.record("SIT_PAPER_TRANSFER_LEGS", "ship", pt.ship_id, user=user, before=before,
                 after={"number": pt.number, "receipt_no": pt.receipt_no, "return_ship": pt.return_ship})
    refresh(pt)
    return pt


# ---------------------------------------------------------------- proof from the IRR

@dataclass
class Proof:
    pt: PaperTransfer
    lines: list[dict] = field(default_factory=list)   # sku, description, sit, received, returned
    receipts: list[str] = field(default_factory=list)  # receipt numbers found for this Ship in the IRR
    receipt_ok: bool = False
    return_ok: bool = False
    notes: list[str] = field(default_factory=list)
    overdue: bool = False
    age_days: int = 0

    @property
    def ok(self) -> bool:
        return self.receipt_ok and self.return_ok

    @property
    def state(self) -> str:
        if self.ok:
            return "Reconciled - net zero"
        if not self.pt.receipt_no or not self.pt.return_ship:
            return "Record the Oracle receipt / return"
        return "Waiting for the IRR" if not self.overdue else "Not proved in the IRR"


def proof(pt: PaperTransfer) -> Proof:
    from inward.irr.models import IrrTransaction
    out = Proof(pt)
    sit = {ln.sku: ln for ln in _lines(pt.ship)}
    got, back = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    desc = {s: ln.description for s, ln in sit.items()}
    rc = IrrTransaction.objects.filter(type_key=RECEIPT)
    rows = list(rc.filter(trx_reference=pt.ship_id)) + (
        list(rc.filter(receipt_no=pt.receipt_no).exclude(trx_reference=pt.ship_id)) if pt.receipt_no else [])
    for r in rows:
        got[r.sku] += abs(r.no_of_pack)
        desc.setdefault(r.sku, r.item_description)
        if r.receipt_no and r.receipt_no not in out.receipts:
            out.receipts.append(r.receipt_no)
        if r.trx_reference and r.trx_reference != pt.ship_id:
            out.notes.append(f"Receipt {r.receipt_no} belongs to Ship {r.trx_reference} in the IRR, not {pt.ship_id}.")
    if pt.return_ship:
        for r in IrrTransaction.objects.filter(type_key=SHIP, shipping_id=pt.return_ship):
            back[r.sku] += abs(r.no_of_pack)
            desc.setdefault(r.sku, r.item_description)
    skus = sorted(set(sit) | set(got) | set(back))
    for s in skus:
        q = sit[s].quantity if s in sit else ZERO
        out.lines.append({"sku": s, "description": desc.get(s, ""), "sit": q, "received": got.get(s, ZERO),
                          "returned": back.get(s, ZERO)})
    out.receipt_ok = bool(rows) and all(x["received"] == x["sit"] for x in out.lines) and not any(
        "belongs to" in n for n in out.notes)
    if pt.receipt_no and out.receipts and pt.receipt_no not in out.receipts:
        out.notes.append(f"The IRR has this Ship on receipt {', '.join(out.receipts)}, not {pt.receipt_no}.")
        out.receipt_ok = False
    out.return_ok = bool(pt.return_ship) and bool(back) and all(x["returned"] == x["sit"] for x in out.lines)
    if rows and not out.receipt_ok and not out.notes:
        out.notes.append("The IRR receipt quantities differ from the SIT.")
    if pt.return_ship and back and not out.return_ok:
        out.notes.append(f"Return {pt.return_ship}: the quantities sent back differ from what was received.")
    if pt.return_ship and not back:
        out.notes.append(f"Return Shipping ID {pt.return_ship} is not in the IRR yet.")
    if not rows:
        out.notes.append("The paper receipt of this Ship is not in the IRR yet.")
    out.age_days = (timezone.now() - pt.approved_at).days
    out.overdue = not out.ok and timezone.now() - pt.approved_at > timedelta(days=return_days())
    return out


def refresh(pt: PaperTransfer) -> Proof:
    """Proof, and the reconciled time stored (audited) the first time both legs are found."""
    pr = proof(pt)
    if pr.ok and not pt.reconciled_at:
        pt.reconciled_at = timezone.now()
        pt.save(update_fields=["reconciled_at"])
        audit.record("SIT_PAPER_TRANSFER_RECONCILED", "ship", pt.ship_id,
                     after={"number": pt.number, "receipt_no": pt.receipt_no, "return_ship": pt.return_ship})
    elif not pr.ok and pt.reconciled_at:
        pt.reconciled_at = None
        pt.save(update_fields=["reconciled_at"])
    return pr


def register(include_done: bool = True) -> list[Proof]:
    qs = PaperTransfer.objects.select_related("ship", "ship__last_seen", "evidence", "approved_by", "requested_by")
    out = [refresh(pt) for pt in qs]
    return [p for p in out if include_done or not p.ok]


def open_list() -> list[Proof]:
    return register(include_done=False)


def irr_maps() -> tuple[dict, dict, dict]:
    """For the IRR engine: (Ship -> PT no, receipt no -> PT no, return Shipping ID -> PT no)."""
    ships, receipts, returns = {}, {}, {}
    for pt in PaperTransfer.objects.all():
        ships[pt.ship_id] = pt.number
        if pt.receipt_no:
            receipts[pt.receipt_no] = pt.number
        if pt.return_ship:
            returns[pt.return_ship] = pt.number
    return ships, receipts, returns


def pending_requests() -> dict[str, ApprovalRequest]:
    return {r.entity_id: r for r in ApprovalRequest.objects.filter(permission_id=PERM,
                                                                     status=ApprovalRequest.Status.PENDING)
            .select_related("requested_by")}
