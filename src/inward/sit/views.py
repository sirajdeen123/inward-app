from __future__ import annotations

import tempfile
from pathlib import Path

from django.contrib import messages
from django.core.paginator import Paginator
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from inward.core.models import BusinessLineWarehouse
from inward.importers.common import ImportFailed
from inward.sit import services
from inward.sit.models import SitChangeEvent, SitImport, SitLine, SitShip
from inward.web.views import PreviewForm, needs

EVENT_LABELS = {
    "NEW_SHIP": "New Ship", "SKU_REDUCED": "Quantity reduced (partial processing)",
    "SKU_REMOVED": "SKU processed", "SHIP_REMOVED_PROCESSED": "Ship fully processed",
    "SHIP_REMOVED_NO_RECEIPT": "Removed - Stock Receipt No not entered",
    "SHIP_REMOVED_NEVER_LINKED": "Removed - never linked to an IW",
    "SHIP_OUT_OF_WINDOW": "Outside report window",
    "QTY_INCREASED": "Quantity increased", "SKU_ADDED": "SKU added to existing Ship",
}


class UploadForm(PreviewForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["kind"]


def _decorate(events):
    for e in events:
        e.label = EVENT_LABELS.get(e.event, e.event)
    return events


@needs("SEARCH_REPORTS")
def sit_home(request):
    latest = SitImport.objects.select_related("batch", "batch__uploaded_by").first()
    counts = dict(SitShip.objects.values_list("status").annotate(n=Count("ship_id")))
    events = []
    if latest:
        events = _decorate(list(latest.events.all()[:300]))
    return render(request, "sit/home.html", {
        "latest": latest, "events": events, "upload_form": UploadForm(),
        "status_counts": [(s.label, counts.get(s.value, 0), s.value) for s in SitShip.Status],
        "pre_go_live": SitShip.objects.filter(pre_go_live=True).count(),
        "left_out": SitShip.objects.filter(status=SitShip.Status.REMOVED_NEVER_LINKED, pre_go_live=False).count(),
    })


@require_POST
@needs("IMPORT_RECONCILE")
def sit_fetch(request):
    try:
        result = services.fetch_from_gmail(request.user)
    except ImportFailed as exc:
        messages.error(request, f"Import rejected: {exc}")
        return redirect("sit:home")
    except Exception as exc:  # noqa: BLE001 - mail server problems are shown to the user, not a 500 page
        messages.error(request, f"Could not read Gmail: {exc}")
        return redirect("sit:home")
    if result.found:
        messages.info(request, f"Latest SIT e-mail: '{result.subject}' received {result.received_at:%d-%b-%Y %I:%M %p}.")
    for imp in result.imported:
        messages.success(request, "Imported: " + services.describe(imp))
    for text in result.messages:
        messages.warning(request, text)
    return redirect("sit:home")


@require_POST
@needs("IMPORT_RECONCILE")
def sit_upload(request):
    form = UploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for errors in form.errors.values():
            for e in errors:
                messages.error(request, e)
        return redirect("sit:home")
    upload = form.cleaned_data["file"]
    with tempfile.NamedTemporaryFile(delete=False, suffix=Path(upload.name).suffix.lower()) as tmp:
        for chunk in upload.chunks():
            tmp.write(chunk)
    path = Path(tmp.name)
    try:
        imp = services.import_sit_file(path, source="MANUAL", user=request.user, original_name=upload.name)
        messages.success(request, f"Imported {upload.name}: " + services.describe(imp))
    except (services.SitImportRejected, ImportFailed) as exc:
        messages.warning(request, str(exc))
    finally:
        path.unlink(missing_ok=True)
    return redirect("sit:home")


def ship_totals(lines) -> dict:
    """SKU count, pieces, LTR and KG of a Ship; LTR and KG are never added together."""
    def blank():
        return {"skus": 0, "pcs": Decimal(0), "ltr": Decimal(0), "kg": Decimal(0)}
    total, by_wh, empty = blank(), {}, blank()
    for ln in lines:
        buckets = [empty] if ln.is_empty_packing else [total, by_wh.setdefault(ln.warehouse, blank())]
        for b in buckets:
            b["skus"] += 1
            b["pcs"] += ln.quantity
            if ln.measure_family == "LTR":
                b["ltr"] += ln.measure
            elif ln.measure_family == "KG":
                b["kg"] += ln.measure
    return {"total": total, "warehouses": sorted(by_wh.items()), "empty": empty}


@needs("SEARCH_REPORTS")
def ship_list(request):
    qs = SitShip.objects.all()
    q = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    if q:
        qs = qs.filter(Q(ship_id__icontains=q) | Q(from_org_code__iexact=q) | Q(from_org_name__icontains=q))
    if status:
        qs = qs.filter(status=status)
    if request.GET.get("pre_go_live") == "1":
        qs = qs.filter(pre_go_live=True)
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    rows = (SitLine.objects.filter(ship_id__in=[s.ship_id for s in page],
                                   sit_import_id__in={s.last_seen_id for s in page}, is_empty_packing=False)
            .values("ship_id", "sit_import_id")
            .annotate(skus=Count("id"), pcs=Sum("quantity"),
                      ltr=Sum("measure", filter=Q(measure_family="LTR")),
                      kg=Sum("measure", filter=Q(measure_family="KG"))))
    sizes = {(r["ship_id"], r["sit_import_id"]): r for r in rows}
    for s in page:
        s.size = sizes.get((s.ship_id, s.last_seen_id), {})
    return render(request, "sit/ships.html", {"page": page, "q": q, "status": status,
                                              "statuses": SitShip.Status.choices,
                                              "pre_go_live_filter": request.GET.get("pre_go_live") == "1"})


@require_POST
@needs("IMPORT_RECONCILE")
def mark_pre_go_live(request):
    ids = request.POST.getlist("ship_id")
    n = services.mark_pre_go_live(request.user, ids)
    messages.success(request, f"{n} Ship(s) marked Pre-go-live.")
    return redirect(request.POST.get("back") or "sit:ships")


@needs("SEARCH_REPORTS")
def ship_detail(request, ship_id):
    ship = get_object_or_404(SitShip, pk=ship_id)
    warehouse = dict(BusinessLineWarehouse.objects.values_list("business_line", "warehouse"))
    lines = list(ship.last_seen.lines.filter(ship_id=ship_id).order_by("business_line", "pack_size", "sku"))
    for ln in lines:
        ln.warehouse = warehouse.get(ln.business_line, "UNMAPPED") if not ln.is_empty_packing else "EMPTY PACKING"
    lines.sort(key=lambda ln: (ln.is_empty_packing, ln.warehouse, ln.pack_size or 0, ln.sku))
    still_in_sit = ship.status in (SitShip.Status.IN_SIT, SitShip.Status.PARTIAL)
    events = _decorate(list(SitChangeEvent.objects.filter(ship_id=ship_id).select_related("sit_import")
                            .order_by("-sit_import_id", "sku")))
    from inward.sit import paper
    can, direct = _paper_modes(request.user)
    pt = getattr(ship, "paper_transfer", None)
    lcan, ldirect = _late_modes(request.user)
    return render(request, "sit/ship_detail.html", {"ship": ship, "lines": lines, "events": events,
                                                    "still_in_sit": still_in_sit, "totals": ship_totals(lines),
                                                    "paper_can": can and paper.can_mark(ship), "paper_direct": direct,
                                                    "paper_pending": paper.pending_requests().get(ship.ship_id),
                                                    "pt": pt, "pt_proof": paper.proof(pt) if pt else None,
                                                    "late_can": lcan and _late_offer(ship), "late_direct": ldirect,
                                                    "late_pending": _late_pending().get(ship.ship_id),
                                                    "late": getattr(ship, "late_add", None)})


@needs("SEARCH_REPORTS")
def import_list(request):
    page = Paginator(SitImport.objects.select_related("batch", "batch__uploaded_by"), 30).get_page(request.GET.get("page"))
    return render(request, "sit/imports.html", {"page": page})


@needs("SEARCH_REPORTS")
def import_detail(request, pk):
    imp = get_object_or_404(SitImport.objects.select_related("batch"), pk=pk)
    return render(request, "sit/import_detail.html", {"imp": imp, "events": _decorate(list(imp.events.all())),
                                                      "issues": imp.issues.all()})


@needs("SEARCH_REPORTS")
def left_out(request):
    """Ships left out of the SIT without an IW (28-Nov-2026): bring back (CFA Manager approves) or explain."""
    from inward.accounts.services import modes_for
    from inward.core.exceptions import RESOLVE
    from inward.sit import leftout
    back = modes_for(request.user, leftout.BRING_BACK)
    expl = modes_for(request.user, RESOLVE)
    pre = modes_for(request.user, leftout.PRE_GO_LIVE)
    from inward.sit import paper
    can, direct = _paper_modes(request.user)
    rows = leftout.rows()
    pend = paper.pending_requests()
    lcan, ldirect = _late_modes(request.user)
    lpend = _late_pending()
    for x in rows:
        x["paper_can"] = can and paper.can_mark(x["ship"])
        x["paper_pending"] = pend.get(x["ship"].ship_id)
        x["late_can"] = lcan and _late_offer(x["ship"])
        x["late_pending"] = lpend.get(x["ship"].ship_id)
    return render(request, "sit/left_out.html", {
        "rows": rows, "can_back": bool(back & {"REQUEST", "APPROVE"}), "back_direct": "APPROVE" in back,
        "can_explain": bool(expl & {"REQUEST", "APPROVE"}), "explain_direct": "APPROVE" in expl,
        "paper_direct": direct, "late_direct": ldirect, "pre": leftout.pre_go_live_candidates(), "go_live": leftout.go_live(),
        "can_pre": bool(pre & {"REQUEST", "APPROVE"}), "pre_direct": "APPROVE" in pre})


@require_POST
@needs("SIT_PRE_GO_LIVE_SETTLE", modes=("REQUEST", "APPROVE"))
def pre_go_live_settle(request):
    from datetime import date
    from inward.accounts.services import PermissionDenied
    from inward.sit import leftout
    try:
        try:
            arrived = date.fromisoformat(request.POST.get("arrived_on", ""))
        except ValueError:
            arrived = None
        ids = request.POST.getlist("ship_id")
        req = leftout.request_pre_go_live(request.user, ids, arrived, request.POST.get("reason", ""))
        if req.status == req.Status.APPROVED:
            messages.success(request, f"{len(ids)} Ship(s) settled as pre-go-live vehicles.")
        else:
            messages.success(request, f"Pre-go-live settlement of {len(ids)} Ship(s) requested. The CFA Manager "
                                      "approves it once (Approvals).")
    except (leftout.LeftOutError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect("sit:left_out")


@require_POST
@needs("SIT_BRING_BACK", modes=("REQUEST", "APPROVE"))
def bring_back(request, ship_id):
    from inward.accounts.services import PermissionDenied
    from inward.sit import leftout
    try:
        req = leftout.request_bring_back(request.user, ship_id, request.POST.get("vehicle", ""),
                                         request.POST.get("lr", ""), request.POST.get("reason", ""))
        if req.status == req.Status.APPROVED:
            messages.success(request, f"Ship {ship_id} brought back - it can now be linked to the IW.")
        else:
            messages.success(request, f"Bring-back of Ship {ship_id} requested. The CFA Manager must approve it "
                                      "(Approvals).")
    except (leftout.LeftOutError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect("sit:left_out")


def _late_modes(user):
    from inward.accounts.services import modes_for
    m = modes_for(user, "IW_LATE_SHIP")
    return bool(m & {"REQUEST", "APPROVE"}), "APPROVE" in m


def _late_pending() -> dict:
    from inward.accounts.models import ApprovalRequest
    return {r.entity_id: r for r in ApprovalRequest.objects.filter(permission_id="IW_LATE_SHIP",
                                                                     status=ApprovalRequest.Status.PENDING)
            .select_related("requested_by")}


def _late_offer(ship) -> bool:
    from inward.iw.lateship import SHIP_OK
    from inward.iw.models import ShipLink
    return (ship.status in SHIP_OK and not ship.pre_go_live and not hasattr(ship, "late_add")
            and not hasattr(ship, "paper_transfer") and not ShipLink.objects.filter(ship=ship).exists())


@require_POST
@needs("IW_LATE_SHIP", modes=("REQUEST", "APPROVE"))
def late_ship(request, ship_id):
    from inward.accounts.services import PermissionDenied
    from inward.iw import lateship
    from inward.iw.services import IwError
    P = request.POST
    try:
        req = lateship.request(request.user, ship_id, P.get("iw_no", ""), P.get("reason", ""), P.get("gross_kg", ""),
                               P.get("packages", ""), P.get("declared") == "1", P.get("unloading", ""),
                               P.get("extra_tonnage", ""), P.get("payment_mode", ""), P.get("payment_ref", ""))
        iw_no = req.payload["iw_no"].split(" +")[0]
        if req.status == req.Status.APPROVED:
            messages.success(request, f"Ship {ship_id} added to {iw_no}. Issue the new MRA revision now - it goes to "
                                      "the source again.")
            return redirect("iw:mra", pk=req.payload["iw_pk"])
        messages.success(request, f"Adding Ship {ship_id} to {iw_no} requested. The CFA Manager must approve it "
                                  "(Approvals).")
    except (IwError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect(P.get("back") or "sit:left_out")


def _paper_modes(user):
    from inward.accounts.services import modes_for
    from inward.sit import paper
    m = modes_for(user, paper.PERM)
    return bool(m & {"REQUEST", "APPROVE"}), "APPROVE" in m


@needs("SEARCH_REPORTS")
def paper_list(request):
    """Paper transfers - no material (28-Nov-2026): the register with the IRR proof of both Oracle legs."""
    from inward.sit import paper
    can, direct = _paper_modes(request.user)
    rows = paper.register()
    return render(request, "sit/paper.html", {"rows": rows, "can": can, "direct": direct, "days": paper.return_days(),
                                              "pending": list(paper.pending_requests().values()),
                                              "open": sum(1 for p in rows if not p.ok)})


@require_POST
@needs("SIT_PAPER_TRANSFER", modes=("REQUEST", "APPROVE"))
def paper_request(request, ship_id):
    from inward.accounts.services import PermissionDenied
    from inward.sit import paper
    try:
        req = paper.request(request.user, ship_id, request.POST.get("reason", ""), request.POST.get("asked_by", ""),
                            request.POST.get("declared") == "1", request.FILES.get("evidence"))
        if req.status == req.Status.APPROVED:
            messages.success(request, f"Ship {ship_id} is now a paper transfer - never linked to an IW. Record the "
                                      "Oracle receipt and the return to the source on Paper transfers.")
        else:
            messages.success(request, f"Paper transfer of Ship {ship_id} requested. The CFA Manager must approve it "
                                      "(Approvals).")
    except (paper.PaperError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect(request.POST.get("back") or "sit:paper")


@require_POST
@needs("SIT_PAPER_TRANSFER", modes=("REQUEST", "APPROVE"))
def paper_legs(request, pk):
    from inward.accounts.services import PermissionDenied
    from inward.sit import paper
    try:
        pt = paper.record_legs(request.user, pk, request.POST.get("receipt_no", ""), request.POST.get("return_ship", ""))
        pr = paper.proof(pt)
        messages.success(request, f"{pt.number}: {pr.state}.")
    except (paper.PaperError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect("sit:paper")


@needs("SEARCH_REPORTS")
def paper_evidence(request, doc_pk):
    from django.http import HttpResponse
    from inward.core import documents
    from inward.core.models import Document
    doc = get_object_or_404(Document, pk=doc_pk, doc_type="PAPER_TRANSFER_EVIDENCE")
    resp = HttpResponse(documents.read(doc), content_type=doc.content_type)
    inline = doc.content_type.startswith("image/") or doc.content_type == "application/pdf"
    resp["Content-Disposition"] = f'{"inline" if inline else "attachment"}; filename="{doc.original_filename}"'
    return resp
