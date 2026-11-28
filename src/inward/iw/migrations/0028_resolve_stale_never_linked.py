"""28-Nov-2026: 'Ship removed from SIT but never linked' exceptions whose Ship came back in a later SIT report or is
linked to an IW are resolved (IW-2627-000079 could not close: Ship 54435424 dropped out of one SIT report, came back
and was linked). From now on this happens automatically at the SIT import / when linking."""
from django.db import migrations
from django.utils import timezone


def forward(apps, schema_editor):
    Exc = apps.get_model("core", "ExceptionEvent")
    Audit = apps.get_model("core", "AuditEvent")
    ShipLink = apps.get_model("iw", "ShipLink")
    Event = apps.get_model("sit", "SitChangeEvent")
    for e in Exc.objects.filter(code="SIT_SHIP_REMOVED_NEVER_LINKED", entity_type="ship", resolved_at__isnull=True):
        link = ShipLink.objects.filter(ship_id=e.entity_id).select_related("iw").first()
        back = (Event.objects.filter(ship_id=e.entity_id, event="NEW_SHIP", sit_import__batch__uploaded_at__gt=e.created_at)
                .select_related("sit_import").order_by("id").first())
        if link is None and back is None:
            continue
        parts = []
        if back:
            day = back.sit_import.system_date
            parts.append(f"Ship back in the SIT report of {day:%d-%m-%Y}" if day else "Ship back in a later SIT report")
        if link:
            parts.append(f"linked to {link.iw.iw_no}")
        e.resolved_at, e.resolution_note = timezone.now(), " - ".join(parts)
        e.save(update_fields=["resolved_at", "resolution_note"])
        Audit.objects.create(action="EXCEPTION_AUTO_RESOLVED", entity_type="exception", entity_id=str(e.pk),
                             after={"code": e.code, "ship": e.entity_id, "note": e.resolution_note}, context={})


class Migration(migrations.Migration):
    dependencies = [("iw", "0027_recon_acceptance"), ("core", "0010_master_upload"), ("sit", "0002_back_dated")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
