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
