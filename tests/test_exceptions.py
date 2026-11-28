"""Critical exceptions (28-Nov-2026, IW-2627-000079): a Ship back in SIT is resolved automatically; others are
explained on the Critical exceptions screen, the CFA Manager approves."""
import pytest
from django.urls import reverse

from inward.accounts.approvals import decide_and_apply
from inward.accounts.models import ApprovalRequest
from inward.core import exceptions as ex
from inward.core.models import AuditEvent, ExceptionEvent
from inward.sit import services
from tests.helpers import sit_html, verified_client
from tests.test_sit import _rows

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _docs(settings, tmp_path):
    settings.DOCUMENT_ROOT = tmp_path / "docs"
    settings.INWARD = {**settings.INWARD, "MODE": "LIVE"}


def test_ship_back_in_sit_resolves_itself(tmp_path, seeded):
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows(), system_date="26-JUN-2026"), source="MANUAL")
    services.import_sit_file(sit_html(tmp_path / "2.xls", _rows(include_c=False), system_date="27-JUN-2026"),
                             source="MANUAL")
    e = ExceptionEvent.objects.get(code=ex.NEVER_LINKED, entity_id="52252922")
    assert e.resolved_at is None
    services.import_sit_file(sit_html(tmp_path / "3.xls", _rows(), system_date="28-JUN-2026"), source="MANUAL")
    e.refresh_from_db()
    assert e.resolved_at and e.resolution_note == "Ship back in the SIT report of 28-06-2026" and e.resolved_by is None
    assert AuditEvent.objects.filter(action="EXCEPTION_AUTO_RESOLVED", entity_id=str(e.pk)).exists()


def test_screen_request_and_approve(client, tmp_path, seeded, make_user):
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows()), source="MANUAL")
    services.import_sit_file(sit_html(tmp_path / "2.xls", _rows(include_c=False), system_date="27-JUN-2026"),
                             source="MANUAL")
    sup, cfa = make_user("sup_ex", "SYSTEM_SUPERVISOR"), make_user("cfa_ex", "CFA_MANAGER")
    e = ExceptionEvent.objects.get(code=ex.NEVER_LINKED)
    c = verified_client(client, sup)
    page = c.get(reverse("web:exceptions")).content.decode()
    assert "Ship 52252922" in page and "Request resolution" in page and "RDC - WB-Sreerampore" in page
    resp = c.post(reverse("web:exception_resolve", args=[e.pk]), {"note": "short"}, follow=True)
    assert "Write what happened" in resp.content.decode()
    resp = c.post(reverse("web:exception_resolve", args=[e.pk]),
                  {"note": "Received in Oracle on receipt 44001 by the godown without a vehicle IW"}, follow=True)
    assert "waiting for the CFA Manager" in resp.content.decode()
    req = ApprovalRequest.objects.get(permission_id=ex.RESOLVE)
    assert "Ship 52252922" in verified_client(client, cfa).get(reverse("accounts:approvals")).content.decode()
    decide_and_apply(cfa, req.pk, True)
    e.refresh_from_db()
    assert e.resolved_by == cfa and "receipt 44001" in e.resolution_note
    assert "Nothing open" in client.get(reverse("web:exceptions")).content.decode()


def _left_out(tmp_path):
    from inward.core.models import NotificationRecipient
    for label, mail in (("Clerk", "clerk@x.com"), ("Godown", "godown@x.com"), ("CFA Manager", "cfa@x.com")):
        NotificationRecipient.objects.filter(role_label=label).update(email=mail)
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows()), source="MANUAL")
    services.import_sit_file(sit_html(tmp_path / "2.xls", _rows(include_c=False), system_date="27-JUN-2026"),
                             source="MANUAL")


def test_left_out_alert_bring_back_and_link(client, tmp_path, seeded, make_user):
    from datetime import datetime

    from inward.core.models import LoadType, Organisation
    from inward.domain.fy import IST
    from inward.iw import linking
    from inward.iw import services as iws
    from inward.iw.models import MailMessage
    from inward.sit import leftout
    from inward.sit.models import SitShip
    clerk, cfa = make_user("clerk_lo", "DEPOT_CLERK"), make_user("cfa_lo", "CFA_MANAGER")
    _left_out(tmp_path)
    m = MailMessage.objects.get(purpose=MailMessage.Purpose.SIT_LEFT_OUT)
    assert sorted(m.to) == ["clerk@x.com", "godown@x.com"] and m.cc == ["cfa@x.com"] and "52252922" in m.subject
    assert "FANDECK" in m.html_body and "Bring back to link" in m.html_body

    c = verified_client(client, clerk)
    assert "left out of SIT without an IW" in c.get(reverse("sit:home")).content.decode()
    page = c.get(reverse("sit:left_out")).content.decode()
    assert "Ship 52252922" in page and "Request bring-back" in page
    resp = c.post(reverse("sit:bring_back", args=["52252922"]),
                  {"vehicle": "TN40X3224", "lr": "63462", "reason": "Vehicle reached today, Ship missing from SIT"},
                  follow=True)
    assert "bring-back waiting for the CFA Manager" in resp.content.decode()
    req = ApprovalRequest.objects.get(permission_id=leftout.BRING_BACK)
    decide_and_apply(cfa, req.pk, True)
    assert SitShip.objects.get(pk="52252922").status == SitShip.Status.BROUGHT_BACK
    e = ExceptionEvent.objects.get(code=ex.NEVER_LINKED)
    assert e.resolved_by == cfa and "Brought back to link" in e.resolution_note and "TN40X3224" in e.resolution_note

    iw = iws.create(clerk, iws.IwData(arrival_at=datetime(2026, 6, 27, 9, 0, tzinfo=IST),
                                      load_type=LoadType.objects.get(code="INTER_DEPOT"),
                                      source_org=Organisation.objects.get(code="279"), vehicle_no="TN40X3224"))
    cand = linking.ship_candidate(iw, "52252922")
    assert not cand.blockers and cand.lines


def test_left_out_explained(tmp_path, seeded, make_user):
    from inward.sit.models import SitShip
    cfa = make_user("cfa_lo2", "CFA_MANAGER")
    _left_out(tmp_path)
    e = ExceptionEvent.objects.get(code=ex.NEVER_LINKED)
    ex.request_resolve(cfa, e.pk, "Received in Oracle on receipt 44001 without a vehicle - checked with HO")
    assert SitShip.objects.get(pk="52252922").status == SitShip.Status.LEFT_OUT_EXPLAINED
    from inward.sit import leftout
    with pytest.raises(leftout.LeftOutError):
        leftout.request_bring_back(cfa, "52252922", "TN01", "", "trying to bring it back anyway")
