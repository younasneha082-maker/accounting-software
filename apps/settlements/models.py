from django.conf import settings
from django.db import models
from django.db.models import Q


class PartyPayment(models.Model):
    """Unified customer receipt / supplier payment / refund document (FR-19, FR-22)."""

    class Direction(models.TextChoices):
        RECEIPT = "RECEIPT", "Customer Receipt (In)"
        PAYMENT = "PAYMENT", "Supplier Payment (Out)"
        REFUND_OUT = "REFUND_OUT", "Customer Refund (Out)"
        REFUND_IN = "REFUND_IN", "Supplier Refund (In)"

    class PartyType(models.TextChoices):
        CUSTOMER = "CUSTOMER", "Customer"
        SUPPLIER = "SUPPLIER", "Supplier"

    class PaymentMethod(models.TextChoices):
        CASH = "CASH", "Cash"
        BANK_TRANSFER = "BANK_TRANSFER", "Bank Transfer"
        CHEQUE = "CHEQUE", "Cheque"
        ONLINE = "ONLINE", "Online / Digital"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    payment_number = models.CharField(max_length=40, unique=True)
    direction = models.CharField(max_length=15, choices=Direction.choices)
    party_type = models.CharField(max_length=15, choices=PartyType.choices)
    party_id = models.BigIntegerField()
    cash_bank_account = models.ForeignKey(
        "accounting.CashBankAccount", on_delete=models.PROTECT, related_name="payments"
    )
    payment_date = models.DateField()
    payment_method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    reference_no = models.CharField(max_length=80, blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    reverses_payment = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversed_by",
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="payments_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="payments_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "party_payments"
        ordering = ["-payment_date", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="ck_payment_amount_pos"),
        ]
        indexes = [
            models.Index(fields=["party_type", "party_id", "status"], name="idx_pay_party_status"),
        ]

    def __str__(self) -> str:
        return f"{self.payment_number} ({self.direction}) {self.amount} [{self.status}]"


class DocumentAllocation(models.Model):
    """Unified settlement mapping: partial, multi-doc, advance & note offsets (FR-20)."""

    class SourceType(models.TextChoices):
        PAYMENT = "PAYMENT", "Receipt / Payment"
        RESERVATION_DEPOSIT = "RESERVATION_DEPOSIT", "Reservation Deposit"
        SALES_RETURN = "SALES_RETURN", "Credit Note (Sales Return)"
        PURCHASE_RETURN = "PURCHASE_RETURN", "Debit Note (Purchase Return)"

    class TargetType(models.TextChoices):
        SALES_INVOICE = "SALES_INVOICE", "Sales Invoice"
        SUPPLIER_BILL = "SUPPLIER_BILL", "Supplier Bill"
        OPENING_LINE = "OPENING_LINE", "Opening Balance Line"

    source_type = models.CharField(max_length=25, choices=SourceType.choices)
    source_id = models.BigIntegerField()
    target_type = models.CharField(max_length=25, choices=TargetType.choices)
    target_id = models.BigIntegerField()
    allocated_amount = models.DecimalField(max_digits=18, decimal_places=2)
    allocated_date = models.DateField()
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "document_allocations"
        ordering = ["-allocated_date", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(allocated_amount__gt=0), name="ck_alloc_amount_pos"
            ),
        ]
        indexes = [
            models.Index(fields=["source_type", "source_id"], name="idx_alloc_source"),
            models.Index(fields=["target_type", "target_id"], name="idx_alloc_target"),
        ]

    def __str__(self) -> str:
        return f"{self.source_type}#{self.source_id} -> {self.target_type}#{self.target_id} ({self.allocated_amount})"
