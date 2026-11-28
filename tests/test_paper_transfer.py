"""Paper transfers - no material (28-Nov-2026): a stock transfer the source cancelled is received in Oracle and sent
back on paper; the Ship is never linked to an IW, no alarm when it leaves the SIT, the IRR proves both legs."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from inward.accounts.approvals import decide_and_apply
from inward.accounts.models import ApprovalRequest
from inward.core import exceptions as ex
from inward.core.models import AuditEvent, ExceptionEvent, ImportBatch, NotificationRecipient
from inward.iw.models import MailMessage
from inward.sit import paper, services
from inward.sit.models import PaperTransfer, SitShip
from tests.helpers import sit_html, verified_client
from tests.test_sit import _rows

pytestmark = pytest.mark.django_db
SHIP = "52252922"          # Ship C of the SIT fixture: one SKU F00Z00021G001000 x 50
SKU = "F00Z00021G001000"


@pytest.fixture(autouse=True)
def _docs(settings, tmp_path):
    settings.DOCUMENT_ROOT = tmp_path / "docs"
    settings.INWARD = {**settings.INWARD, "MODE": "LIVE"}


@pytest.fixture
def people(seeded, make_user):
    NotificationRecipient.objects.filter(role_label="CFA Manager").update(email="cfa@x.com")
    for label, mail in (("Clerk", "clerk@x.com"), ("Godown", "godown@x.com")):
        NotificationRecipient.objects.filter(role_label=label).update(email=mail)
    return {"clerk": make_user("clerk_pt", "DEPOT_CLERK"), "cfa": make_user("cfa_pt", "CFA_MANAGER")}


def _file(name="request.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4 source asks to receive and send back", content_type="application/pdf")


def _form(**kw):
    return {"reason": "037 cancelled the consignment, asked to receive in Oracle and transfer back",
            "asked_by": "Madurai depot manager", "declared": "1", "evidence": _file(), **kw}


def _irr(rows):
    from inward.irr.models import IrrTransaction
    b = ImportBatch.objects.create(kind="IRR", source="MANUAL", filename="irr.xls", sha256=str(len(rows)) * 8)
    for t, kw in rows:
        IrrTransaction.objects.create(batch=b, type=t.title(), type_key=t, trx_number=kw.pop("trx"),
                                      trx_date=date(2026, 6, 28), sku=SKU, **kw)


def test_mark_while_in_sit_then_ship_leaves_quietly(client, tmp_path, people):
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows()), source="MANUAL")
    c = verified_client(client, people["clerk"])
    page = c.get(reverse("sit:ship", args=[SHIP])).content.decode()
    assert "Paper transfer - no material" in page and "Request paper transfer" in page
    url = reverse("sit:paper_request", args=[SHIP])
    assert "Confirm that no vehicle" in c.post(url, _form(declared=""), follow=True).content.decode()
    assert "evidence must be a PDF" in c.post(url, _form(evidence=_file("x.exe")), follow=True).content.decode()
    assert "Paper transfer of Ship 52252922 requested" in c.post(url, _form(), follow=True).content.decode()
    req = ApprovalRequest.objects.get(permission_id=paper.PERM)
    appr = verified_client(client, people["cfa"]).get(reverse("accounts:approvals")).content.decode()
    assert "Evidence: request.pdf" in appr and "Madurai depot manager" in appr
    decide_and_apply(people["cfa"], req.pk, True)
    pt = PaperTransfer.objects.get()
    ship = SitShip.objects.get(pk=SHIP)
    assert ship.status == SitShip.Status.PAPER_TRANSFER and pt.number.startswith("PT-") and pt.requested_by == people["clerk"]
    m = MailMessage.objects.get(purpose=MailMessage.Purpose.SIT_PAPER)
    assert m.to == ["cfa@x.com"] and pt.number in m.subject and "FANDECK" in m.html_body

    # never linkable
    from inward.core.models import LoadType, Organisation
    from inward.domain.fy import IST
    from inward.iw import linking
    from inward.iw import services as iws
    from datetime import datetime
    iw = iws.create(people["clerk"], iws.IwData(arrival_at=datetime(2026, 6, 27, 9, 0, tzinfo=IST),
                                                load_type=LoadType.objects.get(code="INTER_DEPOT"),
                                                source_org=Organisation.objects.get(code="279"), vehicle_no="TN40X3224"))
    assert any("no longer pending" in b for b in linking.ship_candidate(iw, SHIP).blockers)

    # the next SIT report without it: no exception, no left-out mail, still a paper transfer; same with it again
    services.import_sit_file(sit_html(tmp_path / "2.xls", _rows(include_c=False), system_date="27-JUN-2026"),
                             source="MANUAL")
    assert not ExceptionEvent.objects.filter(code=ex.NEVER_LINKED).exists()
    assert not MailMessage.objects.filter(purpose=MailMessage.Purpose.SIT_LEFT_OUT).exists()
    assert SitShip.objects.get(pk=SHIP).status == SitShip.Status.PAPER_TRANSFER


def test_from_left_out_irr_proof_and_overdue(client, tmp_path, people):
    from inward.irrecon.engine import run
    from inward.irrecon.models import IrrMatch
    from inward.iw.reports import daily_escalation
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows()), source="MANUAL")
    services.import_sit_file(sit_html(tmp_path / "2.xls", _rows(include_c=False), system_date="27-JUN-2026"),
                             source="MANUAL")
    assert SitShip.objects.get(pk=SHIP).status == SitShip.Status.REMOVED_NEVER_LINKED
    c = verified_client(client, people["cfa"])
    assert "Make it a paper transfer" in c.get(reverse("sit:left_out")).content.decode()
    c.post(reverse("sit:paper_request", args=[SHIP]), _form(back=reverse("sit:left_out")))
    pt = PaperTransfer.objects.get()
    e = ExceptionEvent.objects.get(code=ex.NEVER_LINKED, entity_id=SHIP)
    assert e.resolved_by == people["cfa"] and pt.number in e.resolution_note
    assert SitShip.objects.get(pk=SHIP).status == SitShip.Status.PAPER_TRANSFER

    pr = paper.proof(pt)
    assert not pr.ok and pr.state == "Record the Oracle receipt / return" and not pr.overdue
    PaperTransfer.objects.filter(pk=pt.pk).update(approved_at=timezone.now() - timedelta(days=4))
    pt.refresh_from_db()
    assert paper.proof(pt).overdue
    d = daily_escalation()
    assert [p.pt.pk for p in d["paper"]] == [pt.pk]
    from inward.iw.ops import my_actions
    assert any("1 paper transfer(s) not yet proved in the IRR - 1 overdue" in a.text for _, a in my_actions(people["clerk"]))

    cl = verified_client(client, people["clerk"])
    assert "not this Ship" in cl.post(reverse("sit:paper_legs", args=[pt.pk]), {"return_ship": SHIP},
                                      follow=True).content.decode()
    cl.post(reverse("sit:paper_legs", args=[pt.pk]), {"receipt_no": "45001", "return_ship": "60001"})
    pt.refresh_from_db()
    assert (pt.receipt_no, pt.return_ship, pt.legs_by) == ("45001", "60001", people["clerk"])
    assert paper.proof(pt).state == "Not proved in the IRR"

    _irr([("INT REQ INTR RCPT", {"trx": "9001", "receipt_no": "45001", "trx_reference": SHIP, "no_of_pack": Decimal(30)}),
          ("INT REQ INTR RCPT", {"trx": "9002", "receipt_no": "45001", "trx_reference": SHIP, "no_of_pack": Decimal(20)}),
          ("INTERNAL ORDER PICK", {"trx": "9100", "transaction_type": "Issue", "no_of_pack": Decimal(-50),
                                   "source_subinv": "035RTL", "dest_subinv": "035OUT"}),
          ("INTERNAL ORDER PICK", {"trx": "9101", "transaction_type": "Receipt", "no_of_pack": Decimal(-50),
                                   "source_subinv": "035OUT", "dest_subinv": "035OUT"}),
          ("INT ORDER INTR SHIP", {"trx": "9200", "shipping_id": "60001", "no_of_pack": Decimal(-40)})])
    pr = paper.refresh(pt)
    assert pr.receipt_ok and not pr.return_ok and "differ" in " ".join(pr.notes)
    from inward.irr.models import IrrTransaction
    IrrTransaction.objects.filter(trx_number="9200").update(no_of_pack=Decimal(-50))
    pr = paper.refresh(pt)
    pt.refresh_from_db()
    assert pr.ok and pr.state == "Reconciled - net zero" and pt.reconciled_at
    assert AuditEvent.objects.filter(action="SIT_PAPER_TRANSFER_RECONCILED", entity_id=SHIP).exists()
    assert daily_escalation()["paper"] == []
    page = cl.get(reverse("sit:paper")).content.decode()
    assert "Reconciled - net zero" in page and "45001" in page
    assert cl.get(reverse("sit:paper_evidence", args=[pt.evidence_id])).status_code == 200

    run()
    rc = IrrMatch.objects.get(row__trx_number="9001")
    sh = IrrMatch.objects.get(row__trx_number="9200")
    assert rc.link == pt.number and "Paper transfer" in rc.note and rc.status == "INFO"
    assert sh.link == pt.number and "return to the source" in sh.note


def test_refused_when_linked_or_twice(tmp_path, people):
    services.import_sit_file(sit_html(tmp_path / "1.xls", _rows()), source="MANUAL")
    clerk = people["clerk"]
    paper.request(clerk, SHIP, _form()["reason"], "Madurai DM", True, _file())
    with pytest.raises(paper.PaperError, match="already waiting"):
        paper.request(clerk, SHIP, _form()["reason"], "Madurai DM", True, _file())
    with pytest.raises(paper.PaperError, match="is mandatory"):
        paper.request(clerk, "52497520", _form()["reason"], "Madurai DM", True, None)
    with pytest.raises(paper.PaperError, match="not in the imported SIT"):
        paper.request(clerk, "99999999", _form()["reason"], "Madurai DM", True, _file())
