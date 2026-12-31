from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


class User(AbstractUser):
    """Custom user model with hashed passwords and role-based access."""

    full_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "users"
        ordering = ["username"]

    def __str__(self) -> str:
        return self.full_name or self.username

    def has_role(self, role_code: str) -> bool:
        if self.is_superuser:
            return True
        return self.user_roles.filter(role__code=role_code.upper()).exists()

    @property
    def is_admin_role(self) -> bool:
        return self.has_role(Role.Code.ADMIN)


class Role(models.Model):
    """Business roles defined by SRS Section 3."""

    class Code(models.TextChoices):
        ADMIN = "ADMIN", "Admin"
        ACCOUNTANT = "ACCOUNTANT", "Accountant"
        INVENTORY_MANAGER = "INVENTORY_MANAGER", "Inventory Manager"
        STAFF = "STAFF", "Staff"
        AUDITOR = "AUDITOR", "Auditor / Viewer"

    code = models.CharField(max_length=30, unique=True, choices=Code.choices)
    name = models.CharField(max_length=80)
    description = models.TextField(blank=True)
    is_system = models.BooleanField(default=True)
    permissions = models.ManyToManyField(
        "auth.Permission",
        blank=True,
        related_name="business_roles",
        db_table="role_permissions",
    )

    class Meta:
        db_table = "roles"
        ordering = ["code"]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class UserRole(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="user_roles")
    role = models.ForeignKey(Role, on_delete=models.PROTECT, related_name="role_users")
    assigned_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_roles",
    )
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "user_roles"
        constraints = [
            models.UniqueConstraint(fields=["user", "role"], name="uq_user_role"),
        ]

    def __str__(self) -> str:
        return f"{self.user} -> {self.role}"


class CompanySettings(models.Model):
    """Singleton company configuration row (id = 1)."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    legal_name = models.CharField(max_length=200)
    trade_name = models.CharField(max_length=200, blank=True)
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    email = models.EmailField(blank=True)
    ntn = models.CharField(max_length=50, blank=True, help_text="National Tax Number (deferred)")
    strn = models.CharField(max_length=50, blank=True, help_text="Sales Tax Reg. Number (deferred)")
    currency_code = models.CharField(max_length=3, default="PKR")
    fiscal_year_start_month = models.PositiveSmallIntegerField(
        default=7,
        help_text="7 = July (July–June Pakistani fiscal year)",
    )
    # Confirmed Appendix A rules
    allow_negative_stock = models.BooleanField(default=False)
    require_discount_admin_approval = models.BooleanField(default=True)
    require_reservation_deposit = models.BooleanField(default=True)

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        db_table = "company_settings"
        verbose_name = "Company Settings"
        verbose_name_plural = "Company Settings"
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="ck_company_settings_singleton"),
            models.CheckConstraint(
                condition=Q(fiscal_year_start_month__gte=1) & Q(fiscal_year_start_month__lte=12),
                name="ck_company_fy_start_month",
            ),
            models.CheckConstraint(
                condition=Q(allow_negative_stock=False),
                name="ck_company_no_negative_stock_v1",
            ),
        ]

    def __str__(self) -> str:
        return self.legal_name


class DocumentSequence(models.Model):
    """Configurable document numbering sequence (exact formats deferred)."""

    class DocType(models.TextChoices):
        JV = "JV", "Journal Voucher"
        PV = "PV", "Payment Voucher"
        RV = "RV", "Receipt Voucher"
        CV = "CV", "Contra Voucher"
        OV = "OV", "Opening Voucher"
        CLV = "CLV", "Closing Voucher"
        REV = "REV", "Reversal Voucher"
        PO = "PO", "Purchase Order"
        GRN = "GRN", "Goods Received Note"
        BILL = "BILL", "Supplier Bill"
        PR = "PR", "Purchase Return / Debit Note"
        INV = "INV", "Sales Invoice"
        SR = "SR", "Sales Return / Credit Note"
        RES = "RES", "Motorcycle Reservation"
        PAY = "PAY", "Receipt / Payment"
        ADJ = "ADJ", "Stock Adjustment"
        CNT = "CNT", "Physical Stock Count"
        MC = "MC", "Motorcycle Internal ID"
        GB = "GB", "General Book Entry"

    doc_type = models.CharField(max_length=20, choices=DocType.choices)
    fiscal_year = models.ForeignKey(
        "accounting.FiscalYear",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="document_sequences",
    )
    prefix = models.CharField(max_length=20)
    padding = models.PositiveSmallIntegerField(default=6)
    pattern = models.CharField(
        max_length=60,
        default="{prefix}-{fy}-{seq}",
        help_text="Placeholders: {prefix}, {fy}, {seq}",
    )
    next_number = models.PositiveBigIntegerField(default=1)

    class Meta:
        db_table = "document_sequences"
        constraints = [
            models.CheckConstraint(condition=Q(next_number__gte=1), name="ck_doc_seq_positive"),
            models.UniqueConstraint(
                fields=["doc_type", "fiscal_year"],
                condition=Q(fiscal_year__isnull=False),
                name="uq_doc_seq_with_fy",
            ),
            models.UniqueConstraint(
                fields=["doc_type"],
                condition=Q(fiscal_year__isnull=True),
                name="uq_doc_seq_no_fy",
            ),
        ]

    def __str__(self) -> str:
        fy = self.fiscal_year.name if self.fiscal_year_id else "GLOBAL"
        return f"{self.doc_type} ({fy})"


class AuditLog(models.Model):
    """Append-only system audit trail (NFR-02, FR-06)."""

    class Action(models.TextChoices):
        CREATE = "CREATE", "Create"
        UPDATE = "UPDATE", "Update"
        DELETE = "DELETE", "Delete"
        APPROVE = "APPROVE", "Approve"
        REJECT = "REJECT", "Reject"
        POST = "POST", "Post"
        REVERSE = "REVERSE", "Reverse"
        CLOSE = "CLOSE", "Close Period/Year"
        REOPEN = "REOPEN", "Reopen Period"
        EXPORT = "EXPORT", "Export"
        LOGIN_FAILED = "LOGIN_FAILED", "Login Failed"

    actor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="audit_logs"
    )
    action = models.CharField(max_length=30, choices=Action.choices)
    entity_type = models.CharField(max_length=60)
    entity_id = models.BigIntegerField(null=True, blank=True)
    entity_ref = models.CharField(max_length=80, blank=True)
    old_values = models.JSONField(null=True, blank=True)
    new_values = models.JSONField(null=True, blank=True)
    reason = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "audit_logs"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["entity_type", "entity_id", "-created_at"], name="idx_audit_entity"),
            models.Index(fields=["actor", "-created_at"], name="idx_audit_actor"),
        ]

    def __str__(self) -> str:
        return f"{self.action} {self.entity_type}#{self.entity_id or '-'}"


class ApprovalRequest(models.Model):
    """Generic approval workflow for sensitive operations (FR-07, discounts, reopenings)."""

    class ApprovalType(models.TextChoices):
        DISCOUNT = "DISCOUNT", "Discount Authorization (Admin)"
        STOCK_ADJUSTMENT = "STOCK_ADJUSTMENT", "Stock Adjustment"
        PERIOD_REOPEN = "PERIOD_REOPEN", "Period Reopening"
        VOUCHER = "VOUCHER", "Voucher Approval"
        PURCHASE_ORDER = "PURCHASE_ORDER", "Purchase Order Approval"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"

    approval_type = models.CharField(max_length=30, choices=ApprovalType.choices)
    entity_type = models.CharField(max_length=60)
    entity_id = models.BigIntegerField()
    requested_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="approvals_requested"
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="approvals_decided"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_notes = models.TextField(blank=True)
    payload_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "approval_requests"
        ordering = ["-requested_at"]
        indexes = [
            models.Index(fields=["entity_type", "entity_id", "status"], name="idx_approval_entity"),
        ]

    def clean(self):
        if self.status in (self.Status.APPROVED, self.Status.REJECTED) and not self.decided_by_id:
            raise ValidationError("decided_by is required when approving or rejecting.")

    def __str__(self) -> str:
        return f"{self.approval_type} {self.entity_type}#{self.entity_id} [{self.status}]"
