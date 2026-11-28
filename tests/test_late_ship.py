"""A Ship missed on its IW, found after the MRA (28-Nov-2026, Ship 54464268 came with IW-2627-000081): added with the
CFA Manager's approval when the Oracle receipt equals the SIT; the IW is reopened and takes MRA R02. At the MRA, Ships
of the same source still pending must be linked or confirmed 'not on this vehicle'."""
from decimal import Decimal

import pytest
from django.urls import reverse

from inward.accounts.approvals import decide_and_apply
from inward.accounts.models import ApprovalRequest
from inward.core.models import AuditEvent
from inward.iw import closure, lateship, mra
from inward.iw.models import ErpReceipt, Iw, LateShip
from inward.iw.services import IwError
from inward.sit import services as sit
from tests.helpers import sit_html, verified_client
from tests.test_checklist import world  # noqa: F401  (fixture)
from tests.test_closure import PDF, reconciled  # noqa: F401  (fixture)
from tests.test_erp_recon import at_erp, irr_rows  # noqa: F401  (fixture)
from tests.test_mra import verified  # noqa: F401  (fixture)
from tests.test_sed import unloading as unloading_iw  # noqa: F401  (fixture)
from tests.test_unloading import ready  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db
MISSED = ("'390:Hindupur - Mfg", "52497999", "20-SEP-2026")


def _missed_in_sit(tmp):
    sit.import_sit_file(sit_html(tmp / "s2.xls", [
        (*MISSED, "F00XG90991003600", "EASY CLEAN . W1 BASE-.-3.6 L", "RETAIL", "L", "3.6", "40"),
        (*MISSED, "F002980000020000", "WEATHERCOAT GLOW WHITE-WHITE-20 L", "RETAIL", "L", "20", "10")]),
        source="MANUAL")


def test_missed_ship_added_to_closed_iw(client, reconciled, make_user):  # noqa: F811
    w, clerk = reconciled, reconciled["clerk"]
    cfa = make_user("cfa_late", "CFA_MANAGER")
    closure.add_scan(clerk, w["iw"].pk, "signed_mra", PDF, "mra.pdf", "application/pdf")
    closure.add_scan(clerk, w["iw"].pk, "lr_scan", PDF, "lr.pdf", "application/pdf")
    closure.close(clerk, w["iw"].pk)
    _missed_in_sit(w["tmp"])
    iw_no = Iw.objects.get(pk=w["iw"].pk).iw_no
    _, _, blockers, _ = lateship.check("52497999", iw_no)
    assert any("not in the IRR yet" in b for b in blockers)
    irr_rows([("Int Req Intr Rcpt", "42700 / 52497999", "F00XG90991003600", 40, "144", None, "Receipt", ""),
              ("Int Req Intr Rcpt", "42700 / 52497999", "F002980000020000", 9, "180", None, "Receipt", "")])
    _, _, blockers, _ = lateship.check("52497999", iw_no)
    assert any("SIT 10, received in Oracle 9" in b for b in blockers)          # not received in full: refused
    irr_rows([("Int Req Intr Rcpt", "42700 / 52497999", "F002980000020000", 1, "20", None, "Receipt", "")])

    c = verified_client(client, clerk)
    page = c.get(reverse("sit:ship", args=["52497999"])).content.decode()
    assert "Came with an IW - missed on it" in page
    form = {"iw_no": iw_no, "reason": "Came on the same vehicle TN60E8139, missed at unloading", "gross_kg": "800",
            "packages": "20", "declared": "1", "unloading": "COLLECTED", "extra_tonnage": "", "payment_mode": "CASH"}
    assert "received in full" in c.post(reverse("sit:late_ship", args=["52497999"]), {**form, "declared": ""},
                                        follow=True).content.decode()
    resp = c.post(reverse("sit:late_ship", args=["52497999"]), form, follow=True).content.decode()
    assert "The CFA Manager must approve it" in resp
    req = ApprovalRequest.objects.get(permission_id=lateship.PERM)
    assert "additional Rs" in " ".join(req.payload["notes"]) and req.payload["extra_tonnage"] == "0.800"
    rec_before = Iw.objects.get(pk=w["iw"].pk).unloading
    decide_and_apply(cfa, req.pk, True)

    iw = Iw.objects.get(pk=w["iw"].pk)
    late = LateShip.objects.get()
    assert iw.status == Iw.Status.PHYSICALLY_VERIFIED and late.mra_before == "R01" and late.iw_status_before == "CLOSED"
    assert iw.closures.first().reopened_at and "52497999" in iw.closures.first().reopen_reason
    link = iw.ship_links.get(ship_id="52497999")
    assert sorted(link.lines.values_list("sku", "quantity")) == [("F002980000020000", Decimal(10)),
                                                                ("F00XG90991003600", Decimal(40))]
    assert ErpReceipt.objects.get(ship_link=link).receipt_no == "42700"
    assert iw.package_counts.filter(group="LATE52497999", count=20).exists()
    rec = iw.unloading
    extra = (Decimal("0.8") * rec.rate).quantize(Decimal("0.01"))
    assert rec.tonnage == rec_before.tonnage + Decimal("0.8") and rec.charge == rec_before.charge + extra
    assert rec.paid_amount == rec_before.paid_amount + extra
    assert AuditEvent.objects.filter(action="IW_LATE_SHIP_ADDED", iw_id=iw.pk).exists()
    assert [x.pk for x in lateship.open_list()] == [late.pk]

    page = c.get(reverse("iw:mra", args=[iw.pk])).content.decode()
    assert "Ship 52497999 added - came on this vehicle, missed on R01" in page
    rev, created = mra.issue(clerk, iw.pk, lateship.mra_reason(iw), reconfirm=True)
    assert created and rev.label == "R02" and "52497999" in rev.reason
    assert lateship.open_list() == []


def test_mra_asks_about_same_source_ships(verified, make_user):  # noqa: F811
    w, clerk = verified, verified["clerk"]
    _missed_in_sit(w["tmp"])
    b = mra.blockers(Iw.objects.get(pk=w["iw"].pk))
    assert any("Ship 52497999" in x and "still pending" in x for x in b)
    with pytest.raises(IwError):
        mra.issue(clerk, w["iw"].pk, reconfirm=True)
    assert lateship.confirm_not_on_vehicle(clerk, w["iw"].pk, ["52497999"]) == 1
    assert not any("52497999" in x for x in mra.blockers(Iw.objects.get(pk=w["iw"].pk)))
    rev, created = mra.issue(clerk, w["iw"].pk, reconfirm=True)
    assert created


def test_refused_before_mra_and_other_source(verified, make_user):  # noqa: F811
    w = verified
    _missed_in_sit(w["tmp"])
    iw_no = Iw.objects.get(pk=w["iw"].pk).iw_no
    _, _, blockers, _ = lateship.check("52497999", iw_no)
    assert any("before the MRA, simply link" in b for b in blockers)
