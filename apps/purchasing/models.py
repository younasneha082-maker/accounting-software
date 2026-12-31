from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class PurchaseOrder(models.Model):
    """Purchase order for motorcycles and/or spare parts (PUR-01, PUR-02)."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        APPROVED = "APPROVED", "Approved"
        PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED", "Partially Received"
        COMPLETED = "COMPLETED", "Completed"
        CANCELLED = "CANCELLED", "Cancelled"

    class PaymentMode(models.TextChoices):
        CREDIT = "CREDIT", "Credit (On Account)"
        CASH = "CASH", "Cash"
        BANK_TRANSFER = "BANK_TRANSFER", "Bank Transfer"

    po_number = models.CharField(max_length=40, unique=True)
    supplier = models.ForeignKey(
        "parties.Supplier", on_delete=models.PROTECT, related_name="purchase_orders"
    )
    order_date = models.DateField()
    expected_delivery_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=25, choices=Status.choices, default=Status.DRAFT)
    payment_mode = models.CharField(
        max_length=20, choices=PaymentMode.choices, default=PaymentMode.CREDIT
    )
    cash_bank_account = models.ForeignKey(
        "accounting.CashBankAccount",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="purchase_orders",
    )
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    total_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_created"
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pos_approved",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "purchase_orders"
        ordering = ["-order_date", "-id"]

    def __str__(self) -> str:
        return f"{self.po_number} - {self.supplier.name} [{self.status}]"


class PurchaseOrderLine(models.Model):
    class ItemType(models.TextChoices):
        MOTORCYCLE_VARIANT = "MOTORCYCLE_VARIANT", "Motorcycle Variant"
        SPARE_PART = "SPARE_PART", "Spare Part"

    po = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="lines")
    item_type = models.CharField(max_length=25, choices=ItemType.choices)
    variant = models.ForeignKey(
        "motorcycles.MotorcycleVariant", on_delete=models.PROTECT, null=True, blank=True
    )
    spare_part = models.ForeignKey(
        "spare_parts.SparePart", on_delete=models.PROTECT, null=True, blank=True
    )
    description = models.CharField(max_length=255, blank=True)
    ordered_qty = models.DecimalField(max_digits=14, decimal_places=3)
    received_qty = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal("0.000"))
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    tax_code = models.ForeignKey(
        "accounting.TaxCode", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    class Meta:
        db_table = "purchase_order_lines"
        constraints = [
            models.CheckConstraint(condition=Q(ordered_qty__gt=0), name="ck_po_line_ord_pos"),
            models.CheckConstraint(condition=Q(received_qty__gte=0), name="ck_po_line_rec_non_neg"),
            models.CheckConstraint(condition=Q(unit_price__gte=0), name="ck_po_line_price_non_neg"),
            models.CheckConstraint(
                condition=(
                    Q(item_type="MOTORCYCLE_VARIANT")
                    & Q(variant__isnull=False)
                    & Q(spare_part__isnull=True)
                )
                | (
                    Q(item_type="SPARE_PART")
                    & Q(spare_part__isnull=False)
                    & Q(variant__isnull=True)
                ),
                name="ck_po_line_item_xor",
            ),
        ]

    @property
    def remaining_qty(self) -> Decimal:
        return self.ordered_qty - self.received_qty

    def __str__(self) -> str:
        target = self.variant or self.spare_part
        return f"{self.po.po_number}: {target} ({self.ordered_qty})"


class GoodsReceivedNote(models.Model):
    """Separate GRN document: updates inventory and posts Dr Inventory / Cr GRNI."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    grn_number = models.CharField(max_length=40, unique=True)
    supplier = models.ForeignKey(
        "parties.Supplier", on_delete=models.PROTECT, related_name="grns"
    )
    po = models.ForeignKey(
        PurchaseOrder, on_delete=models.PROTECT, null=True, blank=True, related_name="grns"
    )
    receipt_date = models.DateField()
    delivery_note_ref = models.CharField(max_length=80, blank=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    notes = models.TextField(blank=True)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="grns_received"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="grns_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "goods_received_notes"
        ordering = ["-receipt_date", "-id"]

    def __str__(self) -> str:
        return f"{self.grn_number} - {self.supplier.name} [{self.status}]"


class GRNLine(models.Model):
    class ItemType(models.TextChoices):
        MOTORCYCLE_VARIANT = "MOTORCYCLE_VARIANT", "Motorcycle Variant"
        SPARE_PART = "SPARE_PART", "Spare Part"

    grn = models.ForeignKey(GoodsReceivedNote, on_delete=models.CASCADE, related_name="lines")
    po_line = models.ForeignKey(
        PurchaseOrderLine, on_delete=models.PROTECT, null=True, blank=True, related_name="grn_lines"
    )
    item_type = models.CharField(max_length=25, choices=ItemType.choices)
    variant = models.ForeignKey(
        "motorcycles.MotorcycleVariant", on_delete=models.PROTECT, null=True, blank=True
    )
    spare_part = models.ForeignKey(
        "spare_parts.SparePart", on_delete=models.PROTECT, null=True, blank=True
    )
    received_qty = models.DecimalField(max_digits=14, decimal_places=3)
    accepted_qty = models.DecimalField(max_digits=14, decimal_places=3)
    provisional_unit_cost = models.DecimalField(
        max_digits=18,
        decimal_places=4,
        help_text="Base acquisition unit cost (excludes separate freight/delivery/registration)",
    )
    billed_qty = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal("0.000"))

    class Meta:
        db_table = "grn_lines"
        constraints = [
            models.CheckConstraint(condition=Q(received_qty__gt=0), name="ck_grn_rec_qty_pos"),
            models.CheckConstraint(
                condition=Q(accepted_qty__gte=0) & Q(accepted_qty__lte=F("received_qty")),
                name="ck_grn_acc_qty_bounds",
            ),
            models.CheckConstraint(
                condition=Q(billed_qty__gte=0) & Q(billed_qty__lte=F("accepted_qty")),
                name="ck_grn_billed_qty_bounds",
            ),
            models.CheckConstraint(
                condition=Q(provisional_unit_cost__gte=0), name="ck_grn_cost_non_neg"
            ),
            models.CheckConstraint(
                condition=(
                    Q(item_type="MOTORCYCLE_VARIANT")
                    & Q(variant__isnull=False)
                    & Q(spare_part__isnull=True)
                )
                | (
                    Q(item_type="SPARE_PART")
                    & Q(spare_part__isnull=False)
                    & Q(variant__isnull=True)
                ),
                name="ck_grn_line_item_xor",
            ),
        ]

    @property
    def rejected_qty(self) -> Decimal:
        return self.received_qty - self.accepted_qty

    @property
    def unbilled_qty(self) -> Decimal:
        return self.accepted_qty - self.billed_qty

    def __str__(self) -> str:
        target = self.variant or self.spare_part
        return f"{self.grn.grn_number}: {target} (acc {self.accepted_qty})"


class SupplierBill(models.Model):
    """Separate Supplier Bill / Purchase Invoice matched to GRNs (clears GRNI -> AP)."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIAL = "PARTIAL", "Partial"
        PAID = "PAID", "Paid"

    bill_number = models.CharField(max_length=40, unique=True)
    supplier = models.ForeignKey(
        "parties.Supplier", on_delete=models.PROTECT, related_name="bills"
    )
    supplier_invoice_no = models.CharField(max_length=80)
    bill_date = models.DateField()
    due_date = models.DateField()
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    payment_status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    grand_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="bills_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bills_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "supplier_bills"
        ordering = ["-bill_date", "-id"]
        constraints = [
            # PUR-09: Prevent duplicate supplier invoice numbers for same supplier
            models.UniqueConstraint(
                fields=["supplier", "supplier_invoice_no"],
                name="uq_supplier_invoice_no",
            ),
            models.CheckConstraint(
                condition=Q(grand_total__gte=0) & Q(subtotal__gte=0) & Q(tax_total__gte=0),
                name="ck_bill_totals_non_neg",
            ),
        ]

    def save(self, *args, **kwargs):
        self.supplier_invoice_no = self.supplier_invoice_no.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.bill_number} ({self.supplier_invoice_no}) [{self.status}]"


class SupplierBillLine(models.Model):
    """Bill lines supporting GRN clearing AND separate freight/delivery/registration expenses."""

    class LineType(models.TextChoices):
        MOTORCYCLE_GRN = "MOTORCYCLE_GRN", "Motorcycle (GRN Match)"
        SPARE_PART_GRN = "SPARE_PART_GRN", "Spare Part (GRN Match)"
        FREIGHT = "FREIGHT", "Freight Inward (Separate)"
        DELIVERY = "DELIVERY", "Delivery Charge (Separate)"
        REGISTRATION = "REGISTRATION", "Registration Fee (Separate)"
        EXPENSE = "EXPENSE", "Other Expense"

    bill = models.ForeignKey(SupplierBill, on_delete=models.CASCADE, related_name="lines")
    line_type = models.CharField(max_length=20, choices=LineType.choices)
    grn_line = models.ForeignKey(
        GRNLine, on_delete=models.PROTECT, null=True, blank=True, related_name="bill_lines"
    )
    expense_account = models.ForeignKey(
        "accounting.Account",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    description = models.CharField(max_length=255)
    qty = models.DecimalField(max_digits=14, decimal_places=3)
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    tax_code = models.ForeignKey(
        "accounting.TaxCode", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_total = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        db_table = "supplier_bill_lines"
        constraints = [
            models.CheckConstraint(condition=Q(qty__gt=0), name="ck_bill_line_qty_pos"),
            models.CheckConstraint(condition=Q(unit_price__gte=0), name="ck_bill_line_price_non_neg"),
            models.CheckConstraint(
                condition=Q(tax_amount__gte=0) & Q(line_total__gte=0),
                name="ck_bill_line_totals_non_neg",
            ),
            models.CheckConstraint(
                condition=~Q(line_type__in=["MOTORCYCLE_GRN", "SPARE_PART_GRN"])
                | Q(grn_line__isnull=False),
                name="ck_bill_line_grn_required",
            ),
            models.CheckConstraint(
                condition=~Q(line_type__in=["FREIGHT", "DELIVERY", "REGISTRATION", "EXPENSE"])
                | Q(expense_account__isnull=False),
                name="ck_bill_line_expense_acct_required",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.bill.bill_number} [{self.line_type}] {self.line_total}"


class PurchaseReturn(models.Model):
    """Purchase return / Supplier Debit Note (PUR-07)."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    debit_note_number = models.CharField(max_length=40, unique=True)
    supplier = models.ForeignKey(
        "parties.Supplier", on_delete=models.PROTECT, related_name="purchase_returns"
    )
    bill = models.ForeignKey(
        SupplierBill, on_delete=models.PROTECT, null=True, blank=True, related_name="returns"
    )
    grn = models.ForeignKey(
        GoodsReceivedNote, on_delete=models.PROTECT, null=True, blank=True, related_name="returns"
    )
    return_date = models.DateField()
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    reason = models.TextField()
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchase_returns_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="purchase_returns_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "purchase_returns"
        ordering = ["-return_date", "-id"]

    def __str__(self) -> str:
        return f"{self.debit_note_number} - {self.supplier.name} [{self.status}]"


class PurchaseReturnLine(models.Model):
    class ItemType(models.TextChoices):
        MOTORCYCLE = "MOTORCYCLE", "Motorcycle"
        SPARE_PART = "SPARE_PART", "Spare Part"

    purchase_return = models.ForeignKey(
        PurchaseReturn, on_delete=models.CASCADE, related_name="lines"
    )
    item_type = models.CharField(max_length=15, choices=ItemType.choices)
    motorcycle = models.ForeignKey(
        "motorcycles.Motorcycle", on_delete=models.PROTECT, null=True, blank=True
    )
    spare_part = models.ForeignKey(
        "spare_parts.SparePart", on_delete=models.PROTECT, null=True, blank=True
    )
    qty = models.DecimalField(max_digits=14, decimal_places=3)
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    tax_code = models.ForeignKey(
        "accounting.TaxCode", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_total = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        db_table = "purchase_return_lines"
        constraints = [
            models.CheckConstraint(condition=Q(qty__gt=0), name="ck_pr_line_qty_pos"),
            models.CheckConstraint(
                condition=(
                    Q(item_type="MOTORCYCLE")
                    & Q(motorcycle__isnull=False)
                    & Q(spare_part__isnull=True)
                    & Q(qty=1)
                )
                | (
                    Q(item_type="SPARE_PART")
                    & Q(spare_part__isnull=False)
                    & Q(motorcycle__isnull=True)
                ),
                name="ck_pr_line_item_xor",
            ),
        ]

    def __str__(self) -> str:
        item = self.motorcycle or self.spare_part
        return f"{self.purchase_return.debit_note_number}: {item}"
