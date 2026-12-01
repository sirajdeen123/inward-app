"""Damage photos go to the source with the MRA mail (01-Dec-2026): one PDF with each damaged line and its photos,
or the loose photos where no PDF can be made."""
import pytest

from inward.core import pdf
from inward.core.models import EmailStatus, OrganisationEmail
from inward.iw import comms
from tests.test_checklist import world  # noqa: F401  (fixture)
from tests.test_comms import issued  # noqa: F401  (fixture)
from tests.test_mra import verified  # noqa: F401  (fixture)
from tests.test_sed import unloading as unloading_iw  # noqa: F401  (fixture)
from tests.test_unloading import ready  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


def _send(w):
    OrganisationEmail.objects.create(organisation_id="390", email="h@example.com", kind="TO", status=EmailStatus.VERIFIED)
    return comms.send_mra(w["clerk"], w["iw"].pk)[0]


def test_photo_pdf_attached_to_mra_mail(issued, monkeypatch):  # noqa: F811
    seen = {}

    def fake(html, stylesheet="inward/mra.css", fit=False):
        seen["html"] = html
        return b"%PDF-1.7 photos"
    monkeypatch.setattr(pdf, "html_to_pdf", fake)
    m = _send(issued)
    names = sorted(d.original_filename for d in m.attachments.all())
    assert names == sorted([issued["rev"].pdf.original_filename, f"{issued['iw'].iw_no} R01 damage photos.pdf"])
    assert "DAMAGE PHOTOS" in seen["html"] and "drum leaking" in seen["html"] and "data:image/jpeg;base64," in seen["html"]
    assert "1 photo of the damaged material in the attached PDF" in m.html_body


def test_loose_photos_when_no_pdf(issued, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pdf, "html_to_pdf", lambda *a, **k: None)
    m = _send(issued)
    types = sorted(d.content_type for d in m.attachments.all())
    assert types == ["application/pdf", "image/jpeg"] and "1 photo of the damaged material attached" in m.html_body
