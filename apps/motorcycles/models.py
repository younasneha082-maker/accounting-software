from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class MotorcycleBrand(models.Model):
    name = models.CharField(max_length=100, unique=True)
    manufacturer = models.CharField(max_length=150, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "motorcycle_brands"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class MotorcycleModel(models.Model):
    brand = models.ForeignKey(MotorcycleBrand, on_delete=models.PROTECT, related_name="models")
    name = models.CharField(max_length=120)
    engine_cc = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "motorcycle_models"
        ordering = ["brand__name", "name"]
        constraints = [
            models.UniqueConstraint(fields=["brand", "name"], name="uq_mc_model_brand_name"),
        ]

    def __str__(self) -> str:
        return f"{self.brand.name} {self.name}"


class MotorcycleVariant(models.Model):
    model = models.ForeignKey(MotorcycleModel, on_delete=models.PROTECT, related_name="variants")
    name = models.CharField(max_length=120)
    model_year = models.PositiveSmallIntegerField()
    default_color = models.CharField(max_length=50, blank=True)
    specs = models.JSONField(default=dict, blank=True)
    default_selling_price = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "motorcycle_variants"
        ordering = ["model__brand__name", "model__name", "-model_year", "name", "default_color"]
        constraints = [
            models.UniqueConstraint(
                fields=["model", "name", "model_year", "default_color"],
                name="uq_mc_variant_unique",
            ),
            models.CheckConstraint(
                condition=Q(default_selling_price__gte=0), name="ck_mc_variant_price_non_neg"
            ),
        ]

    def __str__(self) -> str:
        base = f"{self.model} {self.name} ({self.model_year})"
        return f"{base} — {self.default_color}" if self.default_color else base


class Motorcycle(models.Model):
    """Individually tracked physical motorcycle unit (Specific Identification costing)."""

    class Status(models.TextChoices):
        IN_STOCK = "IN_STOCK", "In Stock"
        RESERVED = "RESERVED", "Reserved"
        SOLD = "SOLD", "Sold"
        RETURNED = "RETURNED", "Returned"
        DAMAGED = "DAMAGED", "Damaged"

    internal_id = models.CharField(max_length=30, unique=True)
    variant = models.ForeignKey(
        MotorcycleVariant, on_delete=models.PROTECT, related_name="units"
    )
    color = models.CharField(max_length=50)
    chassis_number = models.CharField(max_length=60, unique=True)
    engine_number = models.CharField(max_length=60, unique=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.IN_STOCK)

    # Acquisition details (freight/delivery/registration excluded per confirmed rule)
    supplier = models.ForeignKey(
        "parties.Supplier",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="supplied_motorcycles",
    )
    purchase_date = models.DateField()
    grn_line = models.ForeignKey(
        "purchasing.GRNLine",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="received_motorcycles",
    )
    opening_batch = models.ForeignKey(
        "opening.OpeningBalanceBatch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="opening_motorcycles",
    )
    acquisition_cost = models.DecimalField(max_digits=18, decimal_places=2)

    # Sale details
    sold_customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="purchased_motorcycles",
    )
    sold_invoice_line = models.ForeignKey(
        "sales.SalesInvoiceLine",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="motorcycle_units",
    )
    sold_date = models.DateField(null=True, blank=True)
    selling_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)

    # Registration & Warranty (MOT-20, MOT-21)
    registration_number = models.CharField(max_length=40, blank=True)
    registration_doc_ref = models.CharField(max_length=120, blank=True)
    warranty_provider = models.CharField(max_length=120, blank=True)
    warranty_start_date = models.DateField(null=True, blank=True)
    warranty_end_date = models.DateField(null=True, blank=True)

    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "motorcycles"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(acquisition_cost__gte=0), name="ck_mc_acq_cost_non_neg"
            ),
            models.CheckConstraint(
                condition=Q(selling_price__isnull=True) | Q(selling_price__gte=0),
                name="ck_mc_sell_price_non_neg",
            ),
            models.CheckConstraint(
                condition=Q(warranty_end_date__isnull=True)
                | Q(warranty_start_date__isnull=True)
                | Q(warranty_end_date__gte=F("warranty_start_date")),
                name="ck_mc_warranty_dates",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "variant"], name="idx_mc_status_variant"),
            models.Index(
                fields=["warranty_end_date"],
                condition=Q(warranty_end_date__isnull=False),
                name="idx_mc_warranty_end",
            ),
        ]

    def save(self, *args, **kwargs):
        self.internal_id = self.internal_id.strip().upper()
        self.chassis_number = self.chassis_number.strip().upper()
        self.engine_number = self.engine_number.strip().upper()
        super().save(*args, **kwargs)

    @property
    def gross_profit(self):
        if self.selling_price is None:
            return None
        return self.selling_price - self.acquisition_cost

    def __str__(self) -> str:
        return f"{self.internal_id} | {self.variant} | {self.chassis_number}"


class MotorcycleEvent(models.Model):
    """Append-only lifecycle history for each motorcycle (MOT-09, MOT-10)."""

    class EventType(models.TextChoices):
        OPENING = "OPENING", "Opening Stock"
        RECEIVED = "RECEIVED", "Received (GRN)"
        RESERVED = "RESERVED", "Reserved"
        RESERVATION_CANCELLED = "RESERVATION_CANCELLED", "Reservation Cancelled"
        SOLD = "SOLD", "Sold"
        RETURNED_TO_STOCK = "RETURNED_TO_STOCK", "Sales Return"
        PURCHASE_RETURNED = "PURCHASE_RETURNED", "Purchase Return"
        MARKED_DAMAGED = "MARKED_DAMAGED", "Marked Damaged"
        RESTORED = "RESTORED", "Restored to Stock"
        INFO_UPDATED = "INFO_UPDATED", "Info Updated"

    motorcycle = models.ForeignKey(
        Motorcycle, on_delete=models.PROTECT, related_name="events"
    )
    event_type = models.CharField(max_length=30, choices=EventType.choices)
    from_status = models.CharField(max_length=15, blank=True)
    to_status = models.CharField(max_length=15, blank=True)
    source_type = models.CharField(max_length=40, blank=True)
    source_id = models.BigIntegerField(null=True, blank=True)
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "motorcycle_events"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["motorcycle", "-created_at"], name="idx_mc_event_mc"),
        ]

    def __str__(self) -> str:
        return f"{self.motorcycle.internal_id}: {self.event_type}"


class MotorcycleReservation(models.Model):
    """Customer motorcycle reservation with required refundable deposit (MOT-13, MOT-14)."""

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        CONVERTED = "CONVERTED", "Converted to Sale"
        CANCELLED = "CANCELLED", "Cancelled & Refunded"

    reservation_number = models.CharField(max_length=40, unique=True)
    motorcycle = models.ForeignKey(
        Motorcycle, on_delete=models.PROTECT, related_name="reservations"
    )
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.PROTECT, related_name="motorcycle_reservations"
    )
    reserved_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateField(null=True, blank=True)
    deposit_amount = models.DecimalField(max_digits=18, decimal_places=2)
    deposit_remaining = models.DecimalField(max_digits=18, decimal_places=2)
    receipt_voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.ACTIVE)
    converted_invoice = models.ForeignKey(
        "sales.SalesInvoice",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="converted_reservations",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    cancel_reason = models.TextField(blank=True)
    refund_voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="reservations_created"
    )

    class Meta:
        db_table = "motorcycle_reservations"
        ordering = ["-reserved_at", "-id"]
        constraints = [
            # Confirmed rule: reservation deposit is required (> 0)
            models.CheckConstraint(
                condition=Q(deposit_amount__gt=0), name="ck_res_deposit_required"
            ),
            models.CheckConstraint(
                condition=Q(deposit_remaining__gte=0)
                & Q(deposit_remaining__lte=F("deposit_amount")),
                name="ck_res_deposit_remaining_bounds",
            ),
            # Only ONE active reservation per motorcycle at a time
            models.UniqueConstraint(
                fields=["motorcycle"],
                condition=Q(status="ACTIVE"),
                name="uq_active_reservation_per_mc",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.reservation_number} - {self.motorcycle.internal_id} [{self.status}]"
