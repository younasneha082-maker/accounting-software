from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q


class OpeningBalanceBatch(models.Model):
    """Go-live opening balance migration batch (FR-05)."""

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"

    as_of_date = models.DateField()
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="opening_batches_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="opening_batches_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "opening_balance_batches"
        verbose_name_plural = "Opening Balance Batches"
        ordering = ["-as_of_date", "-id"]

    def __str__(self) -> str:
        return f"Opening Batch ({self.as_of_date}) [{self.status}]"


class OpeningAccountLine(models.Model):
    class PartyType(models.TextChoices):
        CUSTOMER = "CUSTOMER", "Customer"
        SUPPLIER = "SUPPLIER", "Supplier"

    batch = models.ForeignKey(
        OpeningBalanceBatch, on_delete=models.CASCADE, related_name="lines"
    )
    account = models.ForeignKey("accounting.Account", on_delete=models.PROTECT)
    party_type = models.CharField(max_length=15, choices=PartyType.choices, blank=True)
    party_id = models.BigIntegerField(null=True, blank=True)
    ref_no = models.CharField(max_length=80, blank=True)
    due_date = models.DateField(null=True, blank=True)
    debit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    credit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "opening_account_lines"
        constraints = [
            models.CheckConstraint(
                condition=Q(debit__gte=0) & Q(credit__gte=0),
                name="ck_ob_non_negative",
            ),
            models.CheckConstraint(
                condition=(Q(debit__gt=0) & Q(credit=0)) | (Q(credit__gt=0) & Q(debit=0)),
                name="ck_ob_xor_dr_cr",
            ),
            models.CheckConstraint(
                condition=(Q(party_type="") & Q(party_id__isnull=True))
                | (~Q(party_type="") & Q(party_id__isnull=False)),
                name="ck_ob_party_pair",
            ),
        ]

    def __str__(self) -> str:
        side = f"DR {self.debit}" if self.debit > 0 else f"CR {self.credit}"
        return f"{self.account.code} {side}"
