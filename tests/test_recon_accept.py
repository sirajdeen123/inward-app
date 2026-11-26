"""IRR reconciliation: accept a weight / litre difference when every count matches (26-Nov-2026, IW-2627-000076)."""
from datetime import datetime

import pytest
from django.urls import reverse

from inward.accounts.approvals import decide_and_apply
from inward.accounts.models import ApprovalRequest
from inward.core.models import LoadType, Vendor
from inward.domain.fy import IST
from inward.iw import erp, recon, services, vendor
from inward.iw.models import Iw, ReconAcceptance
from inward.iw.services import IwError
from tests.helpers import verified_client
from tests.test_erp_recon import irr_rows

pytestmark = pytest.mark.django_db
ROLL = "F00FH903P0001000"


def _iw(clerk, pieces="300", qty="12000"):
    iw = services.create(clerk, services.IwData(arrival_at=datetime(2026, 9, 25, 9, 0, tzinfo=IST),
                                                load_type=LoadType.objects.get(code="VENDOR"), source_org=None,
                                                vehicle_no="TN40AC5468"))
    Vendor.objects.get_or_create(code="U47", defaults={"name": "STP LIMITED"})
    cons = vendor.add_manual(clerk, iw.pk, vendor_code="U47", vendor_name="", po_no="243377", challan_no="864-01087-26IV",
                             lines=[(ROLL, "HS - PROSHIELD-3P036-1 L", "L", pieces, qty)], warehouse="INDUSTRIAL")
    Iw.objects.filter(pk=iw.pk).update(status=Iw.Status.MRA_ISSUED)
    erp.add_receipt(clerk, iw.pk, f"VENDOR:{cons.pk}", "PO", "44675")
    return Iw.objects.get(pk=iw.pk)


def test_accept_measure_difference(client, seeded, make_user, settings, tmp_path):
    settings.DOCUMENT_ROOT = tmp_path
    clerk, cfa = make_user("clerk_acc", "DEPOT_CLERK"), make_user("cfa_acc", "CFA_MANAGER")
    iw = _iw(clerk)
    irr_rows([("Po Receipt", "44675 / 864-01087-26IV", ROLL, 300, "300", None, "Receipt", "")])
    r = recon.reconcile(iw)[0]
    assert r.status == "REVIEW" and r.measure_only and "LTR 300 vs 12000" in r.notes[0]
    track = r.track

    c = verified_client(client, clerk)
    page = c.get(reverse("iw:erp", args=[iw.pk])).content.decode()
    assert "accept the weight / litre difference" in page
    with pytest.raises(IwError, match="Write why"):
        recon.request_accept(clerk, iw.pk, track, "short")
    resp = c.post(reverse("iw:recon_accept", args=[iw.pk]), {"track": track,
                  "reason": "Roll material ~40 kg per roll; Oracle item master shows 1 L, HO ERP team correcting"},
                  follow=True)
    assert "The CFA Manager must approve" in resp.content.decode()
    assert "acceptance waiting for the CFA Manager" in resp.content.decode()
    with pytest.raises(IwError, match="already waiting"):
        recon.request_accept(clerk, iw.pk, track, "Roll material, Oracle item master wrong")
    req = ApprovalRequest.objects.get(permission_id=recon.ACCEPT)
    assert "LTR 300 vs 12000" in verified_client(client, cfa).get(reverse("accounts:approvals")).content.decode()
    decide_and_apply(cfa, req.pk, True)

    iw.refresh_from_db()
    r = recon.reconcile(iw)[0]
    assert r.status == "FULL" and r.accepted and "accepted by" in r.notes[0] and "HO ERP team" in r.notes[0]
    assert iw.status == Iw.Status.RECON_COMPLETE and iw.recon_runs.first().all_ok
    assert ReconAcceptance.objects.get().counts == {ROLL: ["300", "300"]}

    # a later count difference is never covered by the acceptance
    irr_rows([("Po Receipt", "44675 / 864-01087-26IV", ROLL, -2, "-2", None, "Receipt", "")])
    assert recon.reconcile(iw)[0].status == "PARTIAL"


def test_count_difference_cannot_be_accepted(seeded, make_user, settings, tmp_path):
    settings.DOCUMENT_ROOT = tmp_path
    cfa = make_user("cfa_acc2", "CFA_MANAGER")
    iw = _iw(cfa)
    irr_rows([("Po Receipt", "44675 / 864-01087-26IV", ROLL, 298, "298", None, "Receipt", "")])
    track = recon.reconcile(iw)[0].track
    with pytest.raises(IwError, match="only a weight / litre difference"):
        recon.request_accept(cfa, iw.pk, track, "Roll material, Oracle item master wrong")
    irr_rows([("Po Receipt", "44675 / 864-01087-26IV", ROLL, 2, "2", None, "Receipt", "")])   # now 300 = 300
    req = recon.request_accept(cfa, iw.pk, track, "Roll material, Oracle item master wrong")   # own: applies directly
    assert req.status == ApprovalRequest.Status.APPROVED and recon.reconcile(iw)[0].status == "FULL"
