"""IW vehicle / consignment header (SoT 4, 18.2). Tracks (linked references) arrive with Screen 03."""
from __future__ import annotations

from django.conf import settings
from django.db import models

from inward.core.models import LoadType, Organisation, Transporter

USER = settings.AUTH_USER_MODEL


class Iw(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        OPEN = "OPEN", "Open"
        MATERIAL_LINKED = "MATERIAL_LINKED", "Material linked"
        UNLOADING_IN_PROGRESS = "UNLOADING_IN_PROGRESS", "Unloading in progress"
        PHYSICALLY_VERIFIED = "PHYSICALLY_VERIFIED", "Physically verified"
        MRA_ISSUED = "MRA_ISSUED", "MRA issued"
        ERP_IN_PROGRESS = "ERP_IN_PROGRESS", "ERP in progress"
        RECON_COMPLETE = "RECON_COMPLETE", "Reconciliation complete"
        DOCUMENTS_COMPLETE = "DOCUMENTS_COMPLETE", "Documents complete"
        CLOSED = "CLOSED", "Closed"
        REOPENED = "REOPENED_ACTION_REQUIRED", "Reopened - action required"
        VOID = "VOID", "Void"

    # header may be edited and voided only before the MRA is issued (SoT 4, 18.2)
    EDITABLE = {Status.DRAFT, Status.OPEN, Status.MATERIAL_LINKED, Status.UNLOADING_IN_PROGRESS,
                Status.PHYSICALLY_VERIFIED}

    iw_no = models.CharField(max_length=20, unique=True, null=True, blank=True)
    fy_code = models.CharField(max_length=4, blank=True)
    status = models.CharField(max_length=26, choices=Status.choices, default=Status.DRAFT, db_index=True)
    arrival_at = models.DateTimeField(db_index=True)
    load_type = models.ForeignKey(LoadType, on_delete=models.PROTECT)
    source_org = models.ForeignKey(Organisation, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    vehicle_no = models.CharField(max_length=20)
    vehicle_key = models.CharField(max_length=20, db_index=True)  # normalised for search
    driver_name = models.CharField(max_length=80, blank=True)
    driver_mobile = models.CharField(max_length=15, blank=True)
    transporter = models.ForeignKey(Transporter, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    lr_no = models.CharField(max_length=40, blank=True)
    lr_key = models.CharField(max_length=40, blank=True, db_index=True)
    gate_register_no = models.CharField(max_length=30, blank=True, db_index=True)  # security gate register (before MRA)
    remarks = models.TextField(blank=True)
    created_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    void_reason = models.TextField(blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)  # physical verification confirmed (SoT 7.2)
    verified_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    sed_declaration = models.JSONField(default=dict, blank=True)  # NIL / SED declaration at verification (16-Oct-2026)
    # co-loaded truck (22-Oct-2026): the first IW of the truck; null for the lead and for a normal IW
    coload_lead = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="coload_members")
    coload_charge_each = models.BooleanField(default=False)   # on the lead: unloading charged separately on each IW
    # outbound transhipment (6-Nov-2026): the source confirmed the Transporter ID update in the E-way bill(s)
    ewb_confirmed_at = models.DateTimeField(null=True, blank=True)
    ewb_confirmed_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    ewb_confirm_note = models.CharField(max_length=200, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "iw"
        ordering = ["-arrival_at", "-id"]

    def __str__(self) -> str:
        return self.iw_no or f"Draft #{self.pk}"

    @property
    def is_editable(self) -> bool:
        return self.status in self.EDITABLE


# ---------------------------------------------------------------- Screen 03: linked references (tracks)

class OutboundSource(models.TextChoices):
    """Where an outbound Ship's SKU rows come from (decision 16-Oct-2026). The Despatch Detail Report has no
    Ship ID yet (requested from the ERP team), so the clerk may also use the destination depot's SIT report
    (rows picked by Ship ID) or type the rows from the Ship document."""
    DESPATCH = "DESPATCH", "Despatch Detail Report"
    DEST_SIT = "DEST_SIT", "Destination depot SIT"
    MANUAL = "MANUAL", "Manual entry"


class TrackStatus(models.TextChoices):
    LINKED = "LINKED", "Linked"
    ROWS_ASSIGNED = "ROWS_ASSIGNED", "Rows assigned"
    VERIFIED = "VERIFIED", "Verified"
    MRA_DONE = "MRA_DONE", "MRA done"


class ShipLink(models.Model):
    """An inbound SIT Ship on this IW. Baseline quantities are frozen at link time (SoT 5.1, R-12)."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="ship_links")
    ship = models.ForeignKey("sit.SitShip", on_delete=models.PROTECT, related_name="links")
    baseline_import = models.ForeignKey("sit.SitImport", on_delete=models.PROTECT, related_name="+")
    is_split = models.BooleanField(default=False)
    split_reason = models.TextField(blank=True)
    lscrr_no = models.CharField(max_length=40, blank=True)
    lscrr_applied = models.BooleanField(null=True, blank=True)  # Direct Factory: required before Stock Receipt No
    gross_kg = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)  # from the Ship document
    status = models.CharField(max_length=14, choices=TrackStatus.choices, default=TrackStatus.LINKED)
    linked_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_ship_link"
        constraints = [models.UniqueConstraint(fields=["iw", "ship"], name="uq_iw_ship_link")]


class ShipLinkLine(models.Model):
    """Expected quantity per SKU for this IW (whole SIT pending, or this vehicle's allocation when split)."""
    link = models.ForeignKey(ShipLink, on_delete=models.CASCADE, related_name="lines")
    sku = models.CharField(max_length=16)
    floor_sku = models.CharField(max_length=8)
    description = models.CharField(max_length=200)
    business_line = models.CharField(max_length=40, blank=True)
    uom = models.CharField(max_length=4, blank=True)
    measure_family = models.CharField(max_length=3, blank=True)
    is_empty_packing = models.BooleanField(default=False)
    pack_size = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    sit_quantity = models.DecimalField(max_digits=18, decimal_places=3)  # pending in SIT at link time
    quantity = models.DecimalField(max_digits=18, decimal_places=3)      # expected on this vehicle
    measure = models.DecimalField(max_digits=18, decimal_places=6)

    class Meta:
        db_table = "iw_ship_link_line"
        constraints = [models.UniqueConstraint(fields=["link", "sku"], name="uq_ship_link_sku")]


class ColourBankItem(models.Model):
    """Colour Bank machine: non-SIT asset, ends at MRA while the ERP-tracked flag is OFF (SoT 5.5)."""
    class Direction(models.TextChoices):
        INBOUND = "IN", "Inbound"
        OUTBOUND = "OUT", "Outbound"

    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="colour_bank_items")
    direction = models.CharField(max_length=3, choices=Direction.choices, default=Direction.INBOUND)
    challan_no = models.CharField(max_length=40)
    description = models.CharField(max_length=160, blank=True)
    serial_no = models.CharField(max_length=60, blank=True)
    asset_no = models.CharField(max_length=60, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=14, choices=TrackStatus.choices, default=TrackStatus.LINKED)
    linked_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_colour_bank_item"


class NonStockRef(models.Model):
    """Gift / promotional items that do not affect system stock (SoT 5.6)."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="non_stock_refs")
    sender = models.ForeignKey("core.Sender", on_delete=models.PROTECT, related_name="+")
    document_no = models.CharField(max_length=40)
    status = models.CharField(max_length=14, choices=TrackStatus.choices, default=TrackStatus.LINKED)
    linked_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_non_stock_ref"


class NonStockLine(models.Model):
    ref = models.ForeignKey(NonStockRef, on_delete=models.CASCADE, related_name="lines")
    description = models.CharField(max_length=160)
    unit = models.CharField(max_length=20, default="Nos")
    quantity = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        db_table = "iw_non_stock_line"


class OutboundShip(models.Model):
    """Outbound transhipment Ship (not in SIT). The clerk ticks Despatch Detail Report rows until they tally
    with the LTR and KG (and packages, if entered) on the Ship document (SoT 5.3, revised 15-Oct-2026)."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="outbound_ships")
    ship_id = models.CharField(max_length=20)
    destination = models.ForeignKey(Organisation, on_delete=models.PROTECT, related_name="+")
    doc_nop = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)  # optional extra check
    doc_ltr = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    doc_kg = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    gross_kg = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)  # from the Ship document
    ewb_no = models.CharField(max_length=12, blank=True)   # E-way bill No of this Ship (6-Nov-2026)
    source = models.CharField(max_length=10, choices=OutboundSource.choices, default=OutboundSource.DESPATCH)
    status = models.CharField(max_length=14, choices=TrackStatus.choices, default=TrackStatus.LINKED)
    tallied_at = models.DateTimeField(null=True, blank=True)  # rows saved and totals matched
    linked_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_outbound_ship"
        constraints = [models.UniqueConstraint(fields=["iw", "ship_id"], name="uq_iw_outbound_ship")]


class DespatchReport(models.Model):
    """Outbound rows source. DESPATCH reports are shared by the IW's Ships (rows are ticked); a DEST_SIT or
    MANUAL report belongs to one Ship and its rows are assigned to that Ship directly."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="despatch_reports")
    kind = models.CharField(max_length=10, choices=OutboundSource.choices, default=OutboundSource.DESPATCH)
    ship = models.ForeignKey(OutboundShip, null=True, blank=True, on_delete=models.CASCADE, related_name="own_reports")
    document = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    filename = models.CharField(max_length=260)
    window_from = models.DateField(null=True, blank=True)
    window_to = models.DateField(null=True, blank=True)
    uploaded_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_despatch_report"


class DespatchRow(models.Model):
    report = models.ForeignKey(DespatchReport, on_delete=models.CASCADE, related_name="rows")
    row_no = models.PositiveIntegerField()
    to_org_code = models.CharField(max_length=10)
    to_org_name = models.CharField(max_length=120, blank=True)
    sku = models.CharField(max_length=16)
    floor_sku = models.CharField(max_length=8)
    description = models.CharField(max_length=200)
    business_line = models.CharField(max_length=40, blank=True)
    uom = models.CharField(max_length=4, blank=True)
    nop = models.DecimalField(max_digits=14, decimal_places=3)
    pack_size = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    ltr = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    kg = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    fingerprint = models.CharField(max_length=120, db_index=True)
    outbound_ship = models.ForeignKey(OutboundShip, null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="rows")
    reuse_acknowledged = models.BooleanField(default=False)

    class Meta:
        db_table = "iw_despatch_row"
        ordering = ["report_id", "row_no"]


class VendorConsignment(models.Model):
    """Vendor challan on an IW. Unique key Vendor Code + Challan No; IRR later matches only the PO Stock
    Receipt No (SoT 5.4, 8.5)."""
    class Source(models.TextChoices):
        PORTAL = "PORTAL", "Vendor portal report"
        MANUAL = "MANUAL", "Entered manually"

    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="vendor_consignments")
    vendor = models.ForeignKey("core.Vendor", on_delete=models.PROTECT, related_name="+")
    po_no = models.CharField(max_length=30)
    challan_no = models.CharField(max_length=60)
    challan_key = models.CharField(max_length=60, db_index=True)
    source = models.CharField(max_length=6, choices=Source.choices)
    warehouse = models.CharField(max_length=12, choices=[("RETAIL", "Retail warehouse"),
                                                        ("INDUSTRIAL", "Industrial warehouse")])  # chosen by the clerk
    gross_kg = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)  # from the challan
    portal_document = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT,
                                        related_name="+")
    status = models.CharField(max_length=14, choices=TrackStatus.choices, default=TrackStatus.LINKED)
    linked_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_vendor_consignment"


class VendorLine(models.Model):
    consignment = models.ForeignKey(VendorConsignment, on_delete=models.CASCADE, related_name="lines")
    sku = models.CharField(max_length=16)
    floor_sku = models.CharField(max_length=8)
    description = models.CharField(max_length=200)
    uom = models.CharField(max_length=4, blank=True)
    measure_family = models.CharField(max_length=3, blank=True)
    nop = models.DecimalField(max_digits=14, decimal_places=3)
    ltr = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    kg = models.DecimalField(max_digits=18, decimal_places=3, default=0)

    class Meta:
        db_table = "iw_vendor_line"


class ChecklistSnapshot(models.Model):
    """A generated unloading checklist (SoT 7.1, iw_package_snapshot). Frozen once generated; regenerating
    creates a new revision so a printed checklist never changes afterwards."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="checklists")
    revision = models.PositiveIntegerField()
    content = models.JSONField()                 # sheets -> groups -> lines, with the packaging used
    content_hash = models.CharField(max_length=64)  # of the material it was built from (to detect changes)
    generated_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    generated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_checklist"
        ordering = ["-revision"]
        constraints = [models.UniqueConstraint(fields=["iw", "revision"], name="uq_iw_checklist_revision")]


# ---------------------------------------------------------------- Screen 04: SED (SoT 7.2)


class SedLine(models.Model):
    """Short / Excess / Damage of one SKU of one linked reference, in pieces. Physical verification records
    exceptions only: every checklist line without an SED line was received as per the document (16-Oct-2026)."""

    class Source(models.TextChoices):
        SHIP = "SHIP", "Inbound Ship"
        VENDOR = "VENDOR", "Vendor challan"
        OUTBOUND = "OUTBOUND", "Outbound Ship"

    class DamageKind(models.TextChoices):
        MATERIAL = "MATERIAL", "Material damaged"
        CONTAINER = "CONTAINER", "Container only (material usable after decanting)"

    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="sed_lines")
    source = models.CharField(max_length=10, choices=Source.choices)
    source_key = models.CharField(max_length=30)  # "SHIP:<link pk>" / "VENDOR:<consignment pk>" / "OUTBOUND:<ship pk>"
    source_label = models.CharField(max_length=120)
    ship_link = models.ForeignKey(ShipLink, null=True, blank=True, on_delete=models.CASCADE, related_name="sed_lines")
    vendor_consignment = models.ForeignKey(VendorConsignment, null=True, blank=True, on_delete=models.CASCADE,
                                           related_name="sed_lines")
    outbound_ship = models.ForeignKey(OutboundShip, null=True, blank=True, on_delete=models.CASCADE,
                                      related_name="sed_lines")
    sku = models.CharField(max_length=16)
    floor_sku = models.CharField(max_length=8)
    description = models.CharField(max_length=200, blank=True)
    is_extra = models.BooleanField(default=False)  # SKU not on the document (wrong item received): excess only
    doc_pieces = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    short_qty = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    excess_qty = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    damage_qty = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    damage_kind = models.CharField(max_length=10, choices=DamageKind.choices, blank=True)
    damage_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    container_type = models.CharField(max_length=10, blank=True)  # CARTON / DRUM (container-only damage)
    container_count = models.PositiveIntegerField(null=True, blank=True)
    container_rate = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # snapshot
    short_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)   # Rs
    damage_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # Rs
    excess_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # Rs, information only
    # 22-Oct-2026: the clerk enters the rate; value = rate x pieces (damage to containers: x containers)
    short_rate = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    damage_rate = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    excess_rate = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    short_remarks = models.CharField(max_length=300, blank=True)
    excess_remarks = models.CharField(max_length=300, blank=True)
    damage_remarks = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "iw_sed_line"
        ordering = ["source_key", "floor_sku", "sku"]
        constraints = [models.UniqueConstraint(fields=["iw", "source_key", "sku"], name="uq_sed_source_sku")]

    @property
    def claimable(self):
        """Short + Damage only; the excess value is shown for information (decision 18-Oct-2026)."""
        return (self.short_value or 0) + (self.damage_value or 0)


class SedPhoto(models.Model):
    """Damage evidence: original kept as taken (SHA-256) plus a compressed preview (SoT 7.2)."""
    line = models.ForeignKey(SedLine, on_delete=models.CASCADE, related_name="photos")
    original = models.ForeignKey("core.Document", on_delete=models.PROTECT, related_name="+")
    preview = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    uploaded_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_sed_photo"
        ordering = ["uploaded_at"]


# ---------------------------------------------------------------- Screen 04: package counts and unloading (SoT 6, 7.5)


class PackageCount(models.Model):
    """Document package counts per warehouse for the MRA, pre-filled from the checklist and confirmed by the clerk."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="package_counts")
    warehouse = models.CharField(max_length=10)  # RETAIL / INDUSTRIAL / OUTBOUND / OTHER
    group = models.CharField(max_length=20)      # package group code, LOOSE, COLOUR_BANK, NON_STOCK
    label = models.CharField(max_length=60)
    unit = models.CharField(max_length=10, default="packages")  # packages / pieces / units
    count = models.DecimalField(max_digits=14, decimal_places=3)
    checklist_count = models.DecimalField(max_digits=14, decimal_places=3, null=True, blank=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "iw_package_count"
        ordering = ["warehouse", "sort_order"]
        constraints = [models.UniqueConstraint(fields=["iw", "warehouse", "group"], name="uq_iw_package_count")]


class UnloadingRecord(models.Model):
    """Unloading charge = tonnage x effective rate (snapshotted), and its settlement (SoT 6, 7.5)."""

    class Status(models.TextChoices):
        PAID = "PAID", "Paid"
        PART_PAID = "PART_PAID", "Part paid"
        OUTSTANDING = "OUTSTANDING", "Outstanding - transporter ledger"
        EXEMPT_REQUESTED = "EXEMPT_REQ", "Exempt / Nil - awaiting CFA Manager"
        EXEMPT = "EXEMPT", "Exempt / Nil"

    class Mode(models.TextChoices):
        CASH = "CASH", "Cash"
        UPI = "UPI", "UPI"
        BANK = "BANK", "Bank transfer"
        OTHER = "OTHER", "Other"

    SETTLED = {Status.PAID, Status.PART_PAID, Status.OUTSTANDING, Status.EXEMPT}  # G04-ULC passes

    iw = models.OneToOneField(Iw, on_delete=models.CASCADE, related_name="unloading")
    tonnage = models.DecimalField(max_digits=10, decimal_places=3)
    tonnage_from_weights = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)  # suggestion
    rate = models.DecimalField(max_digits=14, decimal_places=2)
    rate_effective_from = models.DateField()
    charge = models.DecimalField(max_digits=14, decimal_places=2)
    status = models.CharField(max_length=12, choices=Status.choices)
    paid_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    payment_mode = models.CharField(max_length=6, choices=Mode.choices, blank=True)
    payment_ref = models.CharField(max_length=60, blank=True)
    exempt_reason = models.TextField(blank=True)
    exempt_request = models.ForeignKey("accounts.ApprovalRequest", null=True, blank=True, on_delete=models.PROTECT,
                                       related_name="+")
    recorded_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    recorded_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "iw_unloading"

    @property
    def outstanding(self):
        if self.status in (self.Status.EXEMPT, self.Status.EXEMPT_REQUESTED):
            return 0
        return self.charge - self.paid_amount


class TransporterLedgerEntry(models.Model):
    """Transporter unloading ledger: CHARGE = outstanding unloading of an IW (debit), RECEIPT = money received
    later (credit). It runs independently of IW closure (SoT 7.5)."""

    class Kind(models.TextChoices):
        CHARGE = "CHARGE", "Unloading outstanding"
        RECEIPT = "RECEIPT", "Receipt"

    transporter = models.ForeignKey(Transporter, on_delete=models.PROTECT, related_name="ledger")
    iw = models.OneToOneField(Iw, null=True, blank=True, on_delete=models.PROTECT, related_name="ledger_charge")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    entry_date = models.DateField()
    payment_mode = models.CharField(max_length=6, blank=True)
    reference = models.CharField(max_length=60, blank=True)
    remarks = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "transporter_ledger"
        ordering = ["entry_date", "id"]


# ---------------------------------------------------------------- Screen 04: MRA (SoT 7.3, 7.4)


class MraRevision(models.Model):
    """Materials Receipt Acknowledgment, versioned R01, R02 ...: the frozen content, the PDF (MRA driver and
    depot copies plus SED memos) and who issued it. A new revision is made only when the content changes."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="mras")
    revision = models.PositiveIntegerField()
    content = models.JSONField()
    content_hash = models.CharField(max_length=64)
    pdf = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    reason = models.TextField(blank=True)  # why R02+ was issued
    issued_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_mra"
        ordering = ["-revision"]
        constraints = [models.UniqueConstraint(fields=["iw", "revision"], name="uq_iw_mra_revision")]

    @property
    def label(self) -> str:
        return f"R{self.revision:02d}"


# ---------------------------------------------------------------- Screen 04: communications (SoT 7.6 - 7.8, 14.2)


class MailMessage(models.Model):
    """Application mail queue with SENT evidence. PENDING (in the app queue) -> QUEUED (accepted by Gmail SMTP)
    -> SENT (found in Gmail 'Sent Mail'; .eml stored). FAILED = rejected / sign-in failure;
    FAILED_UNCONFIRMED = not seen in Sent Mail in time, retried up to 3 times."""

    class Purpose(models.TextChoices):
        MRA = "MRA", "MRA to source"
        SED_NOTIFY = "SED_NOTIFY", "Internal SED notification"
        SED_APPROVAL = "SED_APPROVAL", "SED approval request"
        SED_REMINDER = "SED_REMINDER", "SED approval reminder"
        IRR_RECON = "IRR_RECON", "IRR Reconciliation Report"
        DAILY_ESCALATION = "DAILY_ESC", "Daily escalation report"
        DAILY_UNLOADING = "DAILY_UNL", "Daily unloading collection"
        SED_REPORT = "SED_REPORT", "SED report"
        MONTHLY_MIS = "MONTHLY_MIS", "Monthly MIS"
        DAMAGE_APPROVAL = "IDR_APPR", "Internal damage approval request"
        DAMAGE_REMINDER = "IDR_REMIND", "Internal damage approval reminder"
        IRR_EXCEPTIONS = "IRR_EXC", "IRR reconciliation exceptions"
        RMA_APPROVAL = "RMA_APPR", "Material return approval pending"
        RMA_DAILY = "RMA_DAILY", "Material returns daily report"
        PACKAGING_CHANGE = "PKG_CHANGE", "SKU packaging changes"
        EWB_TRANSPORTER = "EWB_TRANS", "E-way bill Transporter ID update request"
        SIT_LEFT_OUT = "SIT_LEFT", "Ship left out of SIT without an IW"
        SIT_PAPER = "SIT_PAPER", "Paper transfer approved (no material)"
        INWARD_REGISTER = "INW_REG", "Inward Register (Excel) sent by a user"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Waiting to send"
        QUEUED = "QUEUED", "Handed to Gmail"
        SENT = "SENT", "Sent (confirmed)"
        FAILED = "FAILED", "Failed"
        FAILED_UNCONFIRMED = "FAILED_UNCONF", "Not confirmed - retrying"

    iw = models.ForeignKey(Iw, null=True, blank=True, on_delete=models.PROTECT, related_name="mails")  # null: reports
    mra = models.ForeignKey("MraRevision", null=True, blank=True, on_delete=models.PROTECT, related_name="mails")
    purpose = models.CharField(max_length=14, choices=Purpose.choices)
    stamp = models.CharField(max_length=80, unique=True, null=True)
    message_id = models.CharField(max_length=200, blank=True)
    to = models.JSONField(default=list)
    cc = models.JSONField(default=list)
    subject = models.CharField(max_length=250)
    html_body = models.TextField()
    attachments = models.ManyToManyField("core.Document", blank=True, related_name="+")
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    eml = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "mail_message"
        ordering = ["created_at", "id"]


class EwbEvent(models.Model):
    """Outbound transhipment E-way bill (6-Nov-2026): the Transporter ID update request mailed to the source, its
    reminders, and an MRA release without it (CFA Manager approval). `ships` is the Ship ID -> E-way bill No set it
    covered - a Ship added or changed later needs a new request (or release)."""
    class Kind(models.TextChoices):
        REQUEST = "REQUEST", "Update request mailed"
        REMINDER = "REMINDER", "Reminder mailed"
        RELEASE = "RELEASE", "MRA released without the mail"

    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="ewb_events")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    ships = models.JSONField(default=dict)
    mail = models.ForeignKey("MailMessage", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    reason = models.CharField(max_length=300, blank=True)
    by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_ewb_event"
        ordering = ["-at", "-id"]


class SedApproval(models.Model):
    """Depot Manager approval of an IW's SED (SoT 7.8): tracked and shown, never blocking."""

    class Status(models.TextChoices):
        REQUESTED = "REQUESTED", "Approval requested"
        APPROVED = "APPROVED", "Approved - mail on file"
        REJECTED = "REJECTED", "Rejected - correction needed"
        MANUAL_PENDING = "MANUAL_PENDING", "Manual evidence - awaiting check"
        MANUAL_ACCEPTED = "MANUAL_OK", "Approved - manual evidence accepted"

    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="sed_approvals")
    mra = models.ForeignKey("MraRevision", on_delete=models.PROTECT, related_name="sed_approvals")
    request_mail = models.ForeignKey(MailMessage, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.REQUESTED)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_text = models.TextField(blank=True)  # first line / reason from the reply
    reply_from = models.CharField(max_length=256, blank=True)
    evidence = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    evidence_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    accepted_by = models.ForeignKey(USER, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    reminded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sed_approval"
        ordering = ["-created_at"]


class InboundMail(models.Model):
    """Inbox messages already processed (SED approval replies), so a reply is never applied twice."""
    message_id = models.CharField(max_length=250, unique=True)
    subject = models.CharField(max_length=250)
    sender = models.CharField(max_length=256)
    received_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=200)
    approval = models.ForeignKey(SedApproval, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    eml = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inbound_mail"


class MailRelease(models.Model):
    """Mail-Pending Release (SoT 7.7): CFA Manager lets the IW go to ERP while a mandatory mail is still unsent."""
    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="mail_releases")
    reason = models.TextField()
    pending = models.JSONField(default=list)  # stamps of the mails still unsent at release
    released_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    released_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "mail_release"


# ---------------------------------------------------------------- Screen 05: ERP receipts and SED TRX (SoT 8.1)


class ErpReceipt(models.Model):
    """Stock Receipt No (one Ship -> many receipts), Excess Receipt No (LSCRR Ships) or PO Receipt No (vendor).
    Entering a receipt only means 'ERP receipt recorded - IRR verification pending'."""

    class Kind(models.TextChoices):
        NORMAL = "NORMAL", "Stock Receipt"
        EXCESS = "EXCESS", "Excess Receipt"
        PO = "PO", "PO Receipt"

    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="receipts")
    kind = models.CharField(max_length=6, choices=Kind.choices)
    ship_link = models.ForeignKey(ShipLink, null=True, blank=True, on_delete=models.PROTECT, related_name="receipts")
    vendor_consignment = models.ForeignKey(VendorConsignment, null=True, blank=True, on_delete=models.PROTECT,
                                           related_name="receipts")
    receipt_no = models.CharField(max_length=40, db_index=True)
    entered_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    entered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "erp_receipt"
        ordering = ["entered_at", "id"]
        constraints = [models.UniqueConstraint(fields=["kind", "receipt_no"], name="uq_erp_receipt_no")]


class SedTrx(models.Model):
    """Oracle TRX No(s) entered for an SED memo: one memo (reference + Short / Excess / Damage) -> many TRX."""

    class Kind(models.TextChoices):
        SHORT = "SHORT", "Short"
        EXCESS = "EXCESS", "Excess"
        DAMAGE = "DAMAGE", "Damage"

    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="sed_trx")
    source_key = models.CharField(max_length=30)   # as on SedLine: SHIP:<pk> / VENDOR:<pk>
    source_label = models.CharField(max_length=120)
    kind = models.CharField(max_length=6, choices=Kind.choices)
    trx_no = models.CharField(max_length=40, db_index=True)
    entered_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    entered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sed_trx"
        ordering = ["source_key", "kind", "id"]
        constraints = [models.UniqueConstraint(fields=["trx_no"], name="uq_sed_trx_no")]


class ReconRun(models.Model):
    """One clerk-started reconciliation of an IW against the accumulated IRR (SoT 8.2 - 8.6)."""
    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="recon_runs")
    run_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    run_at = models.DateTimeField(auto_now_add=True)
    all_ok = models.BooleanField()
    results = models.JSONField(default=list)
    irr_batch_id = models.IntegerField(null=True, blank=True)  # latest IRR import included

    class Meta:
        db_table = "recon_run"
        ordering = ["-run_at", "-id"]


class ReconAcceptance(models.Model):
    """A weight / litre difference accepted by the CFA Manager (26-Nov-2026, IW-2627-000076: roll material that
    Oracle's item master holds as a 1 L pack). Only when every SKU's count matches the IRR exactly; the result then
    counts as FULL with the acceptance printed. It applies only while the counts stay as accepted."""
    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="recon_acceptances")
    track = models.CharField(max_length=160)
    counts = models.JSONField(default=dict)        # sku -> [expected, IRR] pieces at acceptance
    measures = models.JSONField(default=dict)      # sku -> [family, expected, IRR] at acceptance (information)
    reason = models.CharField(max_length=300)
    requested_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    approved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "recon_acceptance"
        ordering = ["-approved_at", "-id"]


# ---------------------------------------------------------------- Screen 05: closure (SoT 8.7)


class IwClosure(models.Model):
    """A closure snapshot: the gates as they stood and the Final IRR Reconciliation Report. A reopened IW gets a
    new snapshot when it is closed again; earlier ones are never overwritten."""
    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="closures")
    number = models.PositiveIntegerField()
    gates = models.JSONField()
    recon = models.JSONField()
    report = models.ForeignKey("core.Document", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    closed_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    closed_at = models.DateTimeField(auto_now_add=True)
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopen_reason = models.TextField(blank=True)

    class Meta:
        db_table = "iw_closure"
        ordering = ["-number"]
        constraints = [models.UniqueConstraint(fields=["iw", "number"], name="uq_iw_closure_number")]


class ReportRun(models.Model):
    """A scheduled report sent for a period (e.g. DAILY_ESC 2026-10-16, MONTHLY_MIS 2026-09): sent once only."""
    kind = models.CharField(max_length=14)
    period = models.CharField(max_length=10)
    mail = models.ForeignKey(MailMessage, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    skipped = models.CharField(max_length=200, blank=True)  # e.g. no recipient e-mail set
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "report_run"
        constraints = [models.UniqueConstraint(fields=["kind", "period"], name="uq_report_period")]


class LateShip(models.Model):
    """A Ship that came on the vehicle of an IW but was missed on it - found after the MRA (28-Nov-2026, Ship 54464268
    came with IW-2627-000081). Added with the CFA Manager's approval when the Oracle receipt equals the SIT (received
    in full); the IW then takes MRA R02+, mailed to the source again, and closes again."""

    class Unloading(models.TextChoices):
        AS_RECORDED = "AS_RECORDED", "Left as already recorded"
        COLLECTED = "COLLECTED", "Additional charge collected"

    iw = models.ForeignKey(Iw, on_delete=models.PROTECT, related_name="late_ships")
    ship = models.OneToOneField("sit.SitShip", on_delete=models.PROTECT, related_name="late_add")
    link = models.OneToOneField(ShipLink, null=True, blank=True, on_delete=models.PROTECT, related_name="late_add")
    reason = models.CharField(max_length=300)
    receipt_no = models.CharField(max_length=40)
    gross_kg = models.DecimalField(max_digits=12, decimal_places=3)
    packages = models.DecimalField(max_digits=14, decimal_places=3)
    unloading = models.CharField(max_length=12, choices=Unloading.choices)
    extra_tonnage = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    extra_charge = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    payment_mode = models.CharField(max_length=6, blank=True)
    payment_ref = models.CharField(max_length=60, blank=True)
    mra_before = models.CharField(max_length=8, blank=True)   # R01 - the MRA the Ship was missing from
    iw_status_before = models.CharField(max_length=32, blank=True)
    requested_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    approved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_late_ship"
        ordering = ["-approved_at"]


class MraShipCheck(models.Model):
    """At the MRA: a Ship of the same source still in SIT, confirmed by the clerk as not on this vehicle."""
    iw = models.ForeignKey(Iw, on_delete=models.CASCADE, related_name="ship_checks")
    ship = models.ForeignKey("sit.SitShip", on_delete=models.PROTECT, related_name="+")
    confirmed_by = models.ForeignKey(USER, on_delete=models.PROTECT, related_name="+")
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "iw_mra_ship_check"
        constraints = [models.UniqueConstraint(fields=["iw", "ship"], name="uq_iw_mra_ship_check")]
