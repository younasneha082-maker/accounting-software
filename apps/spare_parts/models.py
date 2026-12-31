from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class PartCategory(models.Model):
    name = models.CharField(max_length=120)
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="subcategories"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "part_categories"
        verbose_name_plural = "Part Categories"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class UnitOfMeasure(models.Model):
    code = models.CharField(max_length=15, unique=True)
    name = models.CharField(max_length=50)
    allow_decimal = models.BooleanField(default=False)

    class Meta:
        db_table = "units_of_measure"
        ordering = ["code"]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} ({self.name})"


class SparePart(models.Model):
    """Quantity-tracked spare part valued by FIFO (SP-01–SP-16)."""

    item_code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.ForeignKey(
        PartCategory, on_delete=models.PROTECT, related_name="spare_parts"
    )
    uom = models.ForeignKey(
        UnitOfMeasure, on_delete=models.PROTECT, related_name="spare_parts"
    )
    default_purchase_price = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    default_selling_price = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    tax_code = models.ForeignKey(
        "accounting.TaxCode", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    min_stock_level = models.DecimalField(
        max_digits=14, decimal_places=3, default=Decimal("0.000")
    )
    reorder_level = models.DecimalField(
        max_digits=14, decimal_places=3, default=Decimal("0.000")
    )
    # Cached stock quantities maintained atomically inside posting services
    quantity_on_hand = models.DecimalField(
        max_digits=14, decimal_places=3, default=Decimal("0.000")
    )
    quantity_reserved = models.DecimalField(
        max_digits=14, decimal_places=3, default=Decimal("0.000")
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "spare_parts"
        ordering = ["item_code"]
        constraints = [
            # Confirmed rule: strictly non-negative stock
            models.CheckConstraint(
                condition=Q(quantity_on_hand__gte=0), name="ck_sp_qty_on_hand_non_neg"
            ),
            models.CheckConstraint(
                condition=Q(quantity_reserved__gte=0)
                & Q(quantity_reserved__lte=F("quantity_on_hand")),
                name="ck_sp_qty_reserved_bounds",
            ),
            models.CheckConstraint(
                condition=Q(min_stock_level__gte=0) & Q(reorder_level__gte=0),
                name="ck_sp_levels_non_neg",
            ),
            models.CheckConstraint(
                condition=Q(default_purchase_price__gte=0) & Q(default_selling_price__gte=0),
                name="ck_sp_prices_non_neg",
            ),
        ]

    def save(self, *args, **kwargs):
        self.item_code = self.item_code.strip().upper()
        super().save(*args, **kwargs)

    @property
    def quantity_available(self) -> Decimal:
        return self.quantity_on_hand - self.quantity_reserved

    @property
    def is_low_stock(self) -> bool:
        return self.quantity_available <= self.reorder_level

    def __str__(self) -> str:
        return f"{self.item_code} - {self.name}"


class SparePartSupplier(models.Model):
    spare_part = models.ForeignKey(
        SparePart, on_delete=models.CASCADE, related_name="supplier_links"
    )
    supplier = models.ForeignKey(
        "parties.Supplier", on_delete=models.PROTECT, related_name="spare_part_links"
    )
    supplier_sku = models.CharField(max_length=60, blank=True)
    last_purchase_price = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    is_preferred = models.BooleanField(default=False)

    class Meta:
        db_table = "spare_part_suppliers"
        constraints = [
            models.UniqueConstraint(
                fields=["spare_part", "supplier"], name="uq_sp_supplier_pair"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.spare_part.item_code} <- {self.supplier.name}"


class SparePartCompatibility(models.Model):
    """Fitment mapping to motorcycle brand / model / variant (SP-15, SP-16)."""

    spare_part = models.ForeignKey(
        SparePart, on_delete=models.CASCADE, related_name="compatibilities"
    )
    brand = models.ForeignKey(
        "motorcycles.MotorcycleBrand", on_delete=models.PROTECT, related_name="compatible_parts"
    )
    model = models.ForeignKey(
        "motorcycles.MotorcycleModel",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="compatible_parts",
    )
    variant = models.ForeignKey(
        "motorcycles.MotorcycleVariant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="compatible_parts",
    )

    class Meta:
        db_table = "spare_part_compatibility"
        verbose_name_plural = "Spare Part Compatibilities"
        indexes = [
            models.Index(fields=["brand", "model"], name="idx_sp_compat_brand_model"),
        ]

    def __str__(self) -> str:
        target = self.variant or self.model or self.brand
        return f"{self.spare_part.item_code} fits {target}"


class FIFOLayer(models.Model):
    """FIFO cost layer for spare parts valuation (SP-12, SP-13)."""

    class SourceType(models.TextChoices):
        OPENING = "OPENING", "Opening Stock"
        GRN = "GRN", "Goods Receipt (GRN)"
        SALES_RETURN = "SALES_RETURN", "Sales Return"
        STOCK_ADJUSTMENT = "STOCK_ADJUSTMENT", "Positive Adjustment"

    spare_part = models.ForeignKey(
        SparePart, on_delete=models.PROTECT, related_name="fifo_layers"
    )
    source_type = models.CharField(max_length=30, choices=SourceType.choices)
    source_id = models.BigIntegerField()
    received_at = models.DateTimeField()
    unit_cost = models.DecimalField(max_digits=18, decimal_places=4)
    original_qty = models.DecimalField(max_digits=14, decimal_places=3)
    remaining_qty = models.DecimalField(max_digits=14, decimal_places=3)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "fifo_layers"
        ordering = ["received_at", "id"]
        constraints = [
            models.CheckConstraint(condition=Q(unit_cost__gte=0), name="ck_fifo_unit_cost_non_neg"),
            models.CheckConstraint(condition=Q(original_qty__gt=0), name="ck_fifo_orig_qty_pos"),
            models.CheckConstraint(
                condition=Q(remaining_qty__gte=0) & Q(remaining_qty__lte=F("original_qty")),
                name="ck_fifo_rem_qty_bounds",
            ),
        ]
        indexes = [
            models.Index(
                fields=["spare_part", "received_at", "id"],
                condition=Q(remaining_qty__gt=0),
                name="idx_fifo_open_layers",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.spare_part.item_code} | rem {self.remaining_qty}/{self.original_qty} @ {self.unit_cost}"


class StockMovement(models.Model):
    """Immutable movement ledger for spare parts (SP-11)."""

    class MovementType(models.TextChoices):
        OPENING = "OPENING", "Opening Stock"
        PURCHASE_RECEIPT = "PURCHASE_RECEIPT", "Purchase Receipt (GRN)"
        SALE = "SALE", "Sale"
        PURCHASE_RETURN = "PURCHASE_RETURN", "Purchase Return"
        SALES_RETURN = "SALES_RETURN", "Sales Return"
        ADJ_IN = "ADJ_IN", "Adjustment In"
        ADJ_OUT = "ADJ_OUT", "Adjustment Out"
        DAMAGED = "DAMAGED", "Damaged Write-off"
        LOST = "LOST", "Lost / Shrinkage"

    spare_part = models.ForeignKey(
        SparePart, on_delete=models.PROTECT, related_name="movements"
    )
    movement_type = models.CharField(max_length=25, choices=MovementType.choices)
    qty_change = models.DecimalField(max_digits=14, decimal_places=3)
    unit_cost = models.DecimalField(max_digits=18, decimal_places=4)
    total_cost = models.DecimalField(max_digits=18, decimal_places=2)
    balance_after_qty = models.DecimalField(max_digits=14, decimal_places=3)
    source_type = models.CharField(max_length=30)
    source_id = models.BigIntegerField()
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "stock_movements"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=~Q(qty_change=0), name="ck_sm_qty_nonzero"),
            models.CheckConstraint(
                condition=Q(balance_after_qty__gte=0), name="ck_sm_balance_non_neg"
            ),
            models.CheckConstraint(condition=Q(total_cost__gte=0), name="ck_sm_cost_non_neg"),
        ]
        indexes = [
            models.Index(fields=["spare_part", "-created_at"], name="idx_sm_part_date"),
            models.Index(fields=["source_type", "source_id"], name="idx_sm_source"),
        ]

    def __str__(self) -> str:
        return f"{self.spare_part.item_code} {self.movement_type} {self.qty_change}"


class FIFOConsumption(models.Model):
    """Exact mapping between outbound stock movements and depleted FIFO layers."""

    stock_movement = models.ForeignKey(
        StockMovement, on_delete=models.PROTECT, related_name="fifo_consumptions"
    )
    fifo_layer = models.ForeignKey(
        FIFOLayer, on_delete=models.PROTECT, related_name="consumptions"
    )
    qty_consumed = models.DecimalField(max_digits=14, decimal_places=3)
    unit_cost = models.DecimalField(max_digits=18, decimal_places=4)
    cost_consumed = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        db_table = "fifo_consumptions"
        constraints = [
            models.CheckConstraint(
                condition=Q(qty_consumed__gt=0), name="ck_fc_qty_pos"
            ),
            models.CheckConstraint(
                condition=Q(cost_consumed__gte=0), name="ck_fc_cost_non_neg"
            ),
        ]

    def __str__(self) -> str:
        return f"Move#{self.stock_movement_id} <- Layer#{self.fifo_layer_id} ({self.qty_consumed})"


class PhysicalStockCount(models.Model):
    """Physical stock count session (SP-10)."""

    class Status(models.TextChoices):
        IN_PROGRESS = "IN_PROGRESS", "In Progress"
        REVIEWED = "REVIEWED", "Reviewed"
        POSTED = "POSTED", "Posted"

    count_number = models.CharField(max_length=40, unique=True)
    count_date = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IN_PROGRESS)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="counts_created"
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="counts_reviewed",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "physical_stock_counts"
        ordering = ["-count_date", "-id"]

    def __str__(self) -> str:
        return f"{self.count_number} [{self.status}]"


class PhysicalStockCountLine(models.Model):
    count = models.ForeignKey(
        PhysicalStockCount, on_delete=models.CASCADE, related_name="lines"
    )
    spare_part = models.ForeignKey(SparePart, on_delete=models.PROTECT)
    system_qty = models.DecimalField(max_digits=14, decimal_places=3)
    counted_qty = models.DecimalField(max_digits=14, decimal_places=3)
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = "physical_stock_count_lines"
        constraints = [
            models.UniqueConstraint(fields=["count", "spare_part"], name="uq_count_part"),
            models.CheckConstraint(
                condition=Q(counted_qty__gte=0), name="ck_count_qty_non_neg"
            ),
        ]

    @property
    def variance_qty(self) -> Decimal:
        return self.counted_qty - self.system_qty

    def __str__(self) -> str:
        return f"{self.spare_part.item_code}: sys {self.system_qty} / cnt {self.counted_qty}"


class StockAdjustment(models.Model):
    """Authorized stock adjustment / damaged / lost write-off (SP-09, INT-10)."""

    class ReasonType(models.TextChoices):
        DAMAGED = "DAMAGED", "Damaged"
        LOST = "LOST", "Lost / Shrinkage"
        MISCOUNTED = "MISCOUNTED", "Miscounted Variance"
        FOUND = "FOUND", "Stock Found"
        CORRECTION = "CORRECTION", "Authorized Correction"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        APPROVED = "APPROVED", "Approved"
        POSTED = "POSTED", "Posted"

    adjustment_number = models.CharField(max_length=40, unique=True)
    adjustment_date = models.DateField()
    reason_type = models.CharField(max_length=20, choices=ReasonType.choices)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    physical_count = models.ForeignKey(
        PhysicalStockCount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="adjustments",
    )
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    notes = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="adjustments_created"
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="adjustments_approved",
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="adjustments_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "stock_adjustments"
        ordering = ["-adjustment_date", "-id"]

    def __str__(self) -> str:
        return f"{self.adjustment_number} ({self.reason_type}) [{self.status}]"


class StockAdjustmentLine(models.Model):
    class ItemType(models.TextChoices):
        MOTORCYCLE = "MOTORCYCLE", "Motorcycle"
        SPARE_PART = "SPARE_PART", "Spare Part"

    adjustment = models.ForeignKey(
        StockAdjustment, on_delete=models.CASCADE, related_name="lines"
    )
    item_type = models.CharField(max_length=15, choices=ItemType.choices)
    motorcycle = models.ForeignKey(
        "motorcycles.Motorcycle", on_delete=models.PROTECT, null=True, blank=True
    )
    spare_part = models.ForeignKey(
        SparePart, on_delete=models.PROTECT, null=True, blank=True
    )
    qty_change = models.DecimalField(max_digits=14, decimal_places=3)
    unit_cost = models.DecimalField(
        max_digits=18, decimal_places=4, null=True, blank=True
    )
    line_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = "stock_adjustment_lines"
        constraints = [
            models.CheckConstraint(condition=~Q(qty_change=0), name="ck_adj_qty_nonzero"),
            models.CheckConstraint(
                condition=(
                    Q(item_type="MOTORCYCLE")
                    & Q(motorcycle__isnull=False)
                    & Q(spare_part__isnull=True)
                )
                | (
                    Q(item_type="SPARE_PART")
                    & Q(spare_part__isnull=False)
                    & Q(motorcycle__isnull=True)
                ),
                name="ck_adj_line_item_xor",
            ),
        ]

    def __str__(self) -> str:
        item = self.motorcycle or self.spare_part
        return f"{item}: {self.qty_change}"
