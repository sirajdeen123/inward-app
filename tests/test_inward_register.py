"""Inward Register Excel (01-Dec-2026): IWs by arrival date for a period (from - to or a month), with or without the
SED details; the closed date shown even after the period; anybody with Reports access downloads or e-mails it."""
import io
from datetime import date

import pytest
from django.urls import reverse
from openpyxl import load_workbook

from inward.core.models import AuditEvent
from inward.iw import closure, register
from inward.iw.models import Iw, MailMessage
from tests.helpers import verified_client
from tests.test_checklist import world  # noqa: F401  (fixture)
from tests.test_closure import PDF, reconciled  # noqa: F401  (fixture)
from tests.test_erp_recon import at_erp  # noqa: F401  (fixture)
from tests.test_mra import verified  # noqa: F401  (fixture)
from tests.test_sed import unloading as unloading_iw  # noqa: F401  (fixture)
from tests.test_unloading import ready  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


@pytest.fixture
def closed(reconciled):  # noqa: F811
    w, clerk = reconciled, reconciled["clerk"]
    closure.add_scan(clerk, w["iw"].pk, "signed_mra", PDF, "mra.pdf", "application/pdf")
    closure.add_scan(clerk, w["iw"].pk, "lr_scan", PDF, "lr.pdf", "application/pdf")
    closure.close(clerk, w["iw"].pk)
    w["iw"] = Iw.objects.get(pk=w["iw"].pk)
    return w


def test_build_and_workbook(closed):
    iw = closed["iw"]                                   # arrived 25-Sep-2026, closed today (after the period)
    data = register.build(date(2026, 9, 1), date(2026, 9, 30), True)
    assert [r[0] for r in data["register"]] == [iw.iw_no]
    row = data["register"][0]
    assert row[-5] is not None and row[-5].date() > date(2026, 9, 30)          # closed date beyond the period
    assert row[len(register.REG_HEAD) + 3] == 3900.0                         # SED claimable 1500 + 2400
    assert data["ships"][0][2] == "52497520" and data["sed"] and data["unloading"]
    wb = load_workbook(io.BytesIO(register.xlsx(data, "035")))
    assert wb.sheetnames == ["Summary", "IW Register", "Ships", "Unloading", "SED Lines", "Changes & exceptions"]
    ws = wb["IW Register"]
    assert ws["A4"].value == "IW No" and ws["A5"].value == iw.iw_no and ws.freeze_panes == "B5"
    assert "SED claimable Rs" in [c.value for c in ws[4]]

    data = register.build(date(2026, 9, 1), date(2026, 9, 30), False)
    wb = load_workbook(io.BytesIO(register.xlsx(data, "035")))
    assert "SED Lines" not in wb.sheetnames and "SED claimable Rs" not in [c.value for c in wb["IW Register"][4]]
    assert register.build(date(2026, 10, 1), date(2026, 10, 31))["register"] == []


def test_screen_download_and_mail(client, closed, make_user):
    clerk = closed["clerk"]
    c = verified_client(client, clerk)
    page = c.get(reverse("iw:reports") + "?r=register&period=month&month=2026-09&sed=1").content.decode()
    assert "Inward Register" in page and closed["iw"].iw_no in page and "SED claimable Rs" in page
    resp = c.get(reverse("iw:reports") + "?r=register&period=range&from=2026-09-01&to=2026-09-30&xlsx=1")
    assert resp.status_code == 200 and "without SED" in resp["Content-Disposition"]          # box unticked
    assert AuditEvent.objects.filter(action="INWARD_REGISTER_DOWNLOADED", user=clerk).exists()
    resp = c.post(reverse("iw:register_mail"), {"period": "month", "month": "2026-09", "sed": "1",
                                                 "to": "me@example.com, boss@example.com"}, follow=True)
    m = MailMessage.objects.get(purpose=MailMessage.Purpose.INWARD_REGISTER)
    assert m.to == ["me@example.com", "boss@example.com"] and "01-09-2026 to 30-09-2026" in m.subject
    assert m.attachments.get().original_filename == "Inward Register 01-09-2026 to 30-09-2026.xlsx"
    assert "queued for e-mail" in resp.content.decode()
