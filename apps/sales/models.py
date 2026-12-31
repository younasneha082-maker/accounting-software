from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q


class SalesInvoice(models.Model):
    """Sales invoice supporting motorcycles, spare parts, or both (SAL-01–SAL-10)."""

    class SaleType(models.TextChoices):
        CASH = "CASH", "Cash Sale"
        CREDIT = "CREDIT", "Credit Sale"
        BANK_TRANSFER = "BANK_TRANSFER", "Bank Transfer"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIAL = "PARTIAL", "Partial"
        PAID = "PAID", "Paid"

    invoice_number = models.CharField(max_length=40, unique=True)
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.PROTECT, related_name="sales_invoices"
    )
    # Optional transferee / invoice-to details when buyer purchases for someone else
    invoice_to_name = models.CharField(max_length=200, blank=True)
    invoice_to_cnic = models.CharField(max_length=25, blank=True)
    invoice_to_phone = models.CharField(max_length=40, blank=True)
    invoice_to_address = models.TextField(blank=True)
    invoice_date = models.DateField()
    due_date = models.DateField()
    sale_type = models.CharField(max_length=15, choices=SaleType.choices, default=SaleType.CASH)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    payment_status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )

    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    item_discount_total = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    invoice_discount_amount = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    # Confirmed rule: discounts require Admin authorization
    discount_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="discounts_approved",
    )
    discount_approved_at = models.DateTimeField(null=True, blank=True)

    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    nev_amount = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="NEV Levy (New Energy Vehicle Levy) charged separately from sales tax",
    )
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
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invoices_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sales_invoices"
        ordering = ["-invoice_date", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(subtotal__gte=0)
                & Q(item_discount_total__gte=0)
                & Q(invoice_discount_amount__gte=0)
                & Q(tax_total__gte=0)
                & Q(nev_amount__gte=0)
                & Q(grand_total__gte=0),
                name="ck_inv_amounts_non_neg",
            ),
            # Confirmed rule: posted invoice with any discount must record Admin approver
            models.CheckConstraint(
                condition=~Q(status="POSTED")
                | (Q(item_discount_total=0) & Q(invoice_discount_amount=0))
                | Q(discount_approved_by__isnull=False),
                name="ck_inv_discount_admin_approved",
            ),
        ]
        indexes = [
            models.Index(fields=["customer", "payment_status"], name="idx_inv_cust_pay_status"),
            models.Index(fields=["invoice_date", "status"], name="idx_inv_date_status"),
        ]

    @property
    def invoice_is_third_party(self) -> bool:
        return bool(self.invoice_to_name.strip())

    @property
    def including_sales_tax(self) -> Decimal:
        return self.subtotal - self.item_discount_total - self.invoice_discount_amount + self.tax_total

    def __str__(self) -> str:
        return f"{self.invoice_number} - {self.customer.name} [{self.status}]"


class SalesInvoiceLine(models.Model):
    class LineType(models.TextChoices):
        MOTORCYCLE = "MOTORCYCLE", "Motorcycle"
        SPARE_PART = "SPARE_PART", "Spare Part"
        DELIVERY_FEE = "DELIVERY_FEE", "Delivery Fee"
        REGISTRATION_FEE = "REGISTRATION_FEE", "Registration Fee"
        SERVICE_FEE = "SERVICE_FEE", "Service Fee"

    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="lines")
    line_type = models.CharField(max_length=20, choices=LineType.choices)
    motorcycle = models.ForeignKey(
        "motorcycles.Motorcycle",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sale_lines",
    )
    reservation = models.ForeignKey(
        "motorcycles.MotorcycleReservation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sale_lines",
    )
    spare_part = models.ForeignKey(
        "spare_parts.SparePart",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sale_lines",
    )
    description = models.CharField(max_length=255)
    qty = models.DecimalField(max_digits=14, decimal_places=3)
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    discount_amount = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    tax_code = models.ForeignKey(
        "accounting.TaxCode", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_total = models.DecimalField(max_digits=18, decimal_places=2)
    cogs_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "sales_invoice_lines"
        constraints = [
            models.CheckConstraint(condition=Q(qty__gt=0), name="ck_inv_line_qty_pos"),
            models.CheckConstraint(
                condition=Q(unit_price__gte=0)
                & Q(discount_amount__gte=0)
                & Q(tax_amount__gte=0)
                & Q(line_total__gte=0)
                & Q(cogs_amount__gte=0),
                name="ck_inv_line_amounts_non_neg",
            ),
            models.CheckConstraint(
                condition=~Q(line_type="MOTORCYCLE")
                | (Q(motorcycle__isnull=False) & Q(spare_part__isnull=True) & Q(qty=1)),
                name="ck_inv_line_mc_rule",
            ),
            models.CheckConstraint(
                condition=~Q(line_type="SPARE_PART")
                | (Q(spare_part__isnull=False) & Q(motorcycle__isnull=True)),
                name="ck_inv_line_sp_rule",
            ),
        ]

    @property
    def gross_profit(self) -> Decimal:
        return self.line_total - self.tax_amount - self.cogs_amount

    def __str__(self) -> str:
        return f"{self.invoice.invoice_number} [{self.line_type}] {self.description}"


class SalesReturn(models.Model):
    """Sales return / Customer Credit Note (SAL-07)."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    credit_note_number = models.CharField(max_length=40, unique=True)
    invoice = models.ForeignKey(
        SalesInvoice, on_delete=models.PROTECT, related_name="returns"
    )
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.PROTECT, related_name="sales_returns"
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
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sales_returns_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="sales_returns_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sales_returns"
        ordering = ["-return_date", "-id"]

    def __str__(self) -> str:
        return f"{self.credit_note_number} - {self.customer.name} [{self.status}]"


class SalesReturnLine(models.Model):
    class ItemType(models.TextChoices):
        MOTORCYCLE = "MOTORCYCLE", "Motorcycle"
        SPARE_PART = "SPARE_PART", "Spare Part"

    class Condition(models.TextChoices):
        RESELLABLE = "RESELLABLE", "Resellable (Back to Stock)"
        DAMAGED = "DAMAGED", "Damaged (Stock Loss)"

    sales_return = models.ForeignKey(SalesReturn, on_delete=models.CASCADE, related_name="lines")
    invoice_line = models.ForeignKey(
        SalesInvoiceLine, on_delete=models.PROTECT, related_name="return_lines"
    )
    item_type = models.CharField(max_length=15, choices=ItemType.choices)
    motorcycle = models.ForeignKey(
        "motorcycles.Motorcycle", on_delete=models.PROTECT, null=True, blank=True
    )
    spare_part = models.ForeignKey(
        "spare_parts.SparePart", on_delete=models.PROTECT, null=True, blank=True
    )
    condition = models.CharField(
        max_length=15, choices=Condition.choices, default=Condition.RESELLABLE
    )
    qty = models.DecimalField(max_digits=14, decimal_places=3)
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_total = models.DecimalField(max_digits=18, decimal_places=2)
    restored_cost = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Original COGS restored from motorcycle acquisition_cost or fifo_consumptions",
    )

    class Meta:
        db_table = "sales_return_lines"
        constraints = [
            models.CheckConstraint(condition=Q(qty__gt=0), name="ck_sr_line_qty_pos"),
            models.CheckConstraint(
                condition=Q(restored_cost__gte=0), name="ck_sr_line_cost_non_neg"
            ),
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
                name="ck_sr_line_item_xor",
            ),
        ]

    def __str__(self) -> str:
        item = self.motorcycle or self.spare_part
        return f"{self.sales_return.credit_note_number}: {item} [{self.condition}]"
