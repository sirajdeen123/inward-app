"""Left out of SIT - pre-go-live vehicles (28-Nov-2026): shipped and arrived before go-live, Oracle receipt posted
after it; settled in one batch, the CFA Manager approves once."""
from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from inward.accounts.approvals import decide_and_apply
from inward.accounts.models import ApprovalRequest
from inward.core import exceptions as ex
from inward.core.models import AuditEvent, DepotOperator, ExceptionEvent, ImportBatch
from inward.sit import leftout, services
from inward.sit.models import SitShip
from tests.helpers import sit_html, verified_client
from tests.test_sit import _rows

pytestmark = pytest.mark.django_db
SHIP = "52252922"          # shipped 20-May-2026


@pytest.fixture(autouse=True)
def _docs(settings, tmp_path):
    settings.DOCUMENT_ROOT = tmp_path / "docs"
    settings.INWARD = {**settings.INWARD, "MODE": "LIVE"}


@pytest.fixture
def left(tmp_path, seeded):
    DepotOperator.objects.update(effective_from=date(2026, 6, 1))
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows()), source="MANUAL")
    services.import_sit_file(sit_html(tmp_path / "2.xls", _rows(include_c=False), system_date="27-JUN-2026"),
                             source="MANUAL")
    from inward.irr.models import IrrTransaction
    b = ImportBatch.objects.create(kind="IRR", source="MANUAL", filename="irr.xls", sha256="a" * 64)
    for trx, day in (("9001", date(2026, 5, 30)), ("9002", date(2026, 6, 3))):
        IrrTransaction.objects.create(batch=b, type="Int Req Intr Rcpt", type_key="INT REQ INTR RCPT", trx_number=trx,
                                      trx_date=day, receipt_no="44322", trx_reference=SHIP, sku="F00Z00021G001000",
                                      no_of_pack=Decimal(25))
    assert SitShip.objects.get(pk=SHIP).status == SitShip.Status.REMOVED_NEVER_LINKED


def test_batch_request_and_approve(client, left, make_user):
    clerk, cfa = make_user("clerk_pg", "DEPOT_CLERK"), make_user("cfa_pg", "CFA_MANAGER")
    c = verified_client(client, clerk)
    page = c.get(reverse("sit:left_out")).content.decode()
    assert "Pre-go-live vehicles (1)" in page and "44322" in page and "Request pre-go-live settlement" in page
    url = reverse("sit:pre_go_live_settle")
    form = {"ship_id": [SHIP], "arrived_on": "2026-05-28", "reason": "Vehicle unloaded before go-live, receipt later"}
    assert "must have arrived before go-live" in c.post(url, {**form, "arrived_on": "2026-06-02"},
                                                        follow=True).content.decode()
    assert "Shipped after the arrival date" in c.post(url, {**form, "arrived_on": "2026-05-10"},
                                                      follow=True).content.decode()
    resp = c.post(url, form, follow=True).content.decode()
    assert "requested" in resp and "pre-go-live vehicle waiting for the CFA Manager" in resp
    assert "Pre-go-live vehicles (" not in resp                     # no longer offered while waiting
    req = ApprovalRequest.objects.get(permission_id=leftout.PRE_GO_LIVE)
    appr = verified_client(client, cfa).get(reverse("accounts:approvals")).content.decode()
    assert "44322 (30-05, 03-06)" in appr and "1 Ship(s)" in appr
    decide_and_apply(cfa, req.pk, True)
    ship = SitShip.objects.get(pk=SHIP)
    assert ship.pre_go_live and ship.pre_go_live_by == cfa
    e = ExceptionEvent.objects.get(code=ex.NEVER_LINKED, entity_id=SHIP)
    assert e.resolved_by == cfa and "Pre-go-live vehicle (arrived 28-05-2026) - receipt 44322" in e.resolution_note
    assert AuditEvent.objects.filter(action="SIT_SHIP_PRE_GO_LIVE_SETTLED", entity_id=SHIP).exists()
    assert leftout.open_count() == 0 and not leftout.pre_go_live_candidates()


def test_after_go_live_ship_not_offered(left, make_user):
    DepotOperator.objects.update(effective_from=date(2026, 5, 1))     # the Ship was shipped after this go-live
    assert leftout.pre_go_live_candidates() == []
    with pytest.raises(leftout.LeftOutError, match="Not a left-out Ship shipped before go-live"):
        leftout.request_pre_go_live(make_user("cfa_pg2", "CFA_MANAGER"), [SHIP], date(2026, 4, 20),
                                    "Vehicle unloaded before go-live, receipt later")
