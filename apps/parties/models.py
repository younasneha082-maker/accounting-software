from decimal import Decimal

from django.db import models
from django.db.models import Q


class Customer(models.Model):
    """Customer master record (FR-16, FR-24). Balances are derived from posted documents."""

    class CreditLimitMode(models.TextChoices):
        WARN = "WARN", "Warn Only"
        BLOCK = "BLOCK", "Block Credit Sales"

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=200)
    cnic = models.CharField(max_length=25, blank=True)
    phone = models.CharField(max_length=40)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    credit_limit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    credit_limit_mode = models.CharField(
        max_length=10, choices=CreditLimitMode.choices, default=CreditLimitMode.WARN
    )
    payment_terms_days = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "customers"
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(credit_limit__gte=0), name="ck_customer_credit_limit_non_neg"
            ),
        ]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"


class Supplier(models.Model):
    """Supplier master record (FR-17). Balances are derived from posted documents."""

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=200)
    contact_person = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=40)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    ntn = models.CharField(max_length=50, blank=True)
    strn = models.CharField(max_length=50, blank=True)
    payment_terms_days = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "suppliers"
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"
