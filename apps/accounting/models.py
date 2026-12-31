from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q


class Account(models.Model):
    """Chart of Accounts entry (FR-08)."""

    class AccountType(models.TextChoices):
        ASSET = "ASSET", "Asset"
        LIABILITY = "LIABILITY", "Liability"
        EQUITY = "EQUITY", "Equity"
        INCOME = "INCOME", "Income"
        EXPENSE = "EXPENSE", "Expense"

    class NormalBalance(models.TextChoices):
        DR = "DR", "Debit"
        CR = "CR", "Credit"

    class SystemRole(models.TextChoices):
        # Assets
        CASH = "CASH", "Cash in Hand"
        AR = "AR", "Accounts Receivable"
        MC_INVENTORY = "MC_INVENTORY", "Motorcycle Inventory"
        SP_INVENTORY = "SP_INVENTORY", "Spare Parts Inventory"
        SUPPLIER_ADVANCE = "SUPPLIER_ADVANCE", "Supplier Advances"
        TAX_INPUT = "TAX_INPUT", "Input Tax Receivable"
        # Liabilities
        AP = "AP", "Accounts Payable"
        GRNI = "GRNI", "Goods Received Not Invoiced"
        CUSTOMER_ADVANCE = "CUSTOMER_ADVANCE", "Customer Advances / Reservation Deposits"
        TAX_OUTPUT = "TAX_OUTPUT", "Output Tax Payable"
        NEV_PAYABLE = "NEV_PAYABLE", "NEV Levy Payable"
        REG_PAYABLE = "REG_PAYABLE", "Registration Fee Payable (Pass-through)"
        # Equity
        OPENING_EQUITY = "OPENING_EQUITY", "Opening Balance Equity"
        RETAINED_EARNINGS = "RETAINED_EARNINGS", "Retained Earnings"
        CURRENT_YEAR_PROFIT = "CURRENT_YEAR_PROFIT", "Current Year Profit / Loss"
        # Income
        MC_SALES = "MC_SALES", "Motorcycle Sales"
        SP_SALES = "SP_SALES", "Spare Parts Sales"
        SALES_RETURNS_MC = "SALES_RETURNS_MC", "Sales Returns - Motorcycles"
        SALES_RETURNS_SP = "SALES_RETURNS_SP", "Sales Returns - Spare Parts"
        SERVICE_INCOME = "SERVICE_INCOME", "Service / Fee Income"
        # Expenses / COGS
        MC_COGS = "MC_COGS", "Purchased Account of Motorcycle"
        SP_COGS = "SP_COGS", "Purchased Account of Spare Parts"
        DISCOUNT_ALLOWED = "DISCOUNT_ALLOWED", "Discounts Allowed"
        FREIGHT_IN_EXPENSE = "FREIGHT_IN_EXPENSE", "Freight Inward Expense"
        DELIVERY_EXPENSE = "DELIVERY_EXPENSE", "Delivery Expense"
        REGISTRATION_EXPENSE = "REGISTRATION_EXPENSE", "Registration Expense"
        PURCHASE_PRICE_VARIANCE = "PURCHASE_PRICE_VARIANCE", "Purchase Price Variance"
        STOCK_LOSS_EXPENSE = "STOCK_LOSS_EXPENSE", "Stock Loss / Damaged Expense"
        STOCK_GAIN_ADJUSTMENT = "STOCK_GAIN_ADJUSTMENT", "Stock Gain Adjustment"

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=150)
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
    )
    account_type = models.CharField(max_length=20, choices=AccountType.choices)
    normal_balance = models.CharField(max_length=2, choices=NormalBalance.choices)
    system_role = models.CharField(
        max_length=40,
        choices=SystemRole.choices,
        null=True,
        blank=True,
        unique=True,
    )
    is_postable = models.BooleanField(default=True)
    is_control_account = models.BooleanField(default=False)
    allow_manual_posting = models.BooleanField(default=True)
    show_in_sidebar = models.BooleanField(
        default=False,
        help_text="Pin this ledger in the sidebar under Financial Reports",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "accounts"
        ordering = ["code"]
        indexes = [
            models.Index(fields=["account_type", "is_active"], name="idx_acct_type_active"),
        ]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        if not self.normal_balance:
            self.normal_balance = (
                self.NormalBalance.DR
                if self.account_type in (self.AccountType.ASSET, self.AccountType.EXPENSE)
                else self.NormalBalance.CR
            )
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"


class FiscalYear(models.Model):
    """Fiscal year (confirmed July 1 – June 30)."""

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        CLOSED = "CLOSED", "Closed"

    name = models.CharField(max_length=20, unique=True)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.OPEN)
    closing_voucher = models.ForeignKey(
        "accounting.Voucher",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "fiscal_years"
        ordering = ["-start_date"]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gt=F("start_date")),
                name="ck_fy_end_after_start",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class AccountingPeriod(models.Model):
    """12 monthly accounting periods per fiscal year (Period 1 = July ... 12 = June)."""

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        CLOSED = "CLOSED", "Closed"

    fiscal_year = models.ForeignKey(
        FiscalYear, on_delete=models.PROTECT, related_name="periods"
    )
    period_number = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=30)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.OPEN)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "accounting_periods"
        ordering = ["start_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["fiscal_year", "period_number"], name="uq_period_fy_num"
            ),
            models.CheckConstraint(
                condition=Q(period_number__gte=1) & Q(period_number__lte=12),
                name="ck_period_num_range",
            ),
            models.CheckConstraint(
                condition=Q(end_date__gte=F("start_date")),
                name="ck_period_end_gte_start",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.status})"


class PeriodEvent(models.Model):
    """Explicit close/reopen audit trail for periods (FR-31)."""

    class EventType(models.TextChoices):
        CLOSED = "CLOSED", "Closed"
        REOPENED = "REOPENED", "Reopened"

    period = models.ForeignKey(
        AccountingPeriod, on_delete=models.PROTECT, related_name="events"
    )
    event_type = models.CharField(max_length=20, choices=EventType.choices)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "period_events"
        ordering = ["-created_at"]

    def clean(self):
        if self.event_type == self.EventType.REOPENED and not self.reason.strip():
            raise ValidationError("A reason is required when reopening a closed period.")

    def __str__(self) -> str:
        return f"{self.period.name}: {self.event_type}"


class TaxCode(models.Model):
    """Configurable tax code placeholder (Pakistani tax rules deferred)."""

    class TaxType(models.TextChoices):
        SALES_TAX = "SALES_TAX", "Sales Tax"
        WITHHOLDING = "WITHHOLDING", "Withholding Tax"
        EXEMPT = "EXEMPT", "Exempt"
        OTHER = "OTHER", "Other"

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=120)
    tax_type = models.CharField(max_length=30, choices=TaxType.choices, default=TaxType.SALES_TAX)
    rate = models.DecimalField(max_digits=7, decimal_places=4, default=Decimal("0.0000"))
    is_inclusive = models.BooleanField(default=False)
    output_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    input_account = models.ForeignKey(
        Account, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "tax_codes"
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                condition=Q(rate__gte=0) & Q(rate__lte=100),
                name="ck_tax_rate_range",
            ),
        ]

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.code} ({self.rate}%)"


class Voucher(models.Model):
    """Double-entry accounting voucher header (FR-09–FR-15)."""

    class VoucherType(models.TextChoices):
        JOURNAL = "JOURNAL", "Journal Voucher"
        PAYMENT = "PAYMENT", "Payment Voucher"
        RECEIPT = "RECEIPT", "Receipt Voucher"
        CONTRA = "CONTRA", "Contra Voucher"
        OPENING = "OPENING", "Opening Balance Voucher"
        CLOSING = "CLOSING", "Year-End Closing Voucher"
        REVERSAL = "REVERSAL", "Reversal Voucher"
        SYSTEM = "SYSTEM", "System Integration Voucher"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        APPROVED = "APPROVED", "Approved"
        POSTED = "POSTED", "Posted"
        REVERSED = "REVERSED", "Reversed"

    class PostingRole(models.TextChoices):
        MAIN = "MAIN", "Main Posting"
        COGS = "COGS", "COGS Posting"
        DEPOSIT = "DEPOSIT", "Reservation Deposit"
        REFUND = "REFUND", "Deposit Refund"
        ALLOCATION = "ALLOCATION", "Advance Allocation"
        REVERSAL = "REVERSAL", "Reversal"

    voucher_number = models.CharField(max_length=50, unique=True)
    voucher_type = models.CharField(max_length=20, choices=VoucherType.choices)
    voucher_date = models.DateField()
    period = models.ForeignKey(
        AccountingPeriod, on_delete=models.PROTECT, related_name="vouchers"
    )
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)

    # Source document link & duplicate-posting guard (INT-05, INT-07)
    source_type = models.CharField(max_length=40, blank=True)
    source_id = models.BigIntegerField(null=True, blank=True)
    posting_role = models.CharField(
        max_length=30, choices=PostingRole.choices, default=PostingRole.MAIN
    )

    reverses_voucher = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversed_by",
    )
    narration = models.TextField()
    total_debit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_credit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="vouchers_created"
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="vouchers_approved",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="vouchers_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "vouchers"
        ordering = ["-voucher_date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_type", "source_id", "posting_role"],
                condition=~Q(source_type="") & Q(source_id__isnull=False),
                name="uq_voucher_source_posting",
            ),
            models.CheckConstraint(
                condition=Q(total_debit__gte=0) & Q(total_credit__gte=0),
                name="ck_voucher_totals_non_negative",
            ),
            models.CheckConstraint(
                condition=~Q(status__in=["POSTED", "REVERSED"])
                | (Q(total_debit=F("total_credit")) & Q(total_debit__gt=0)),
                name="ck_voucher_posted_balanced",
            ),
        ]
        indexes = [
            models.Index(fields=["voucher_date", "status"], name="idx_voucher_date_status"),
            models.Index(fields=["period", "status"], name="idx_voucher_period_status"),
        ]

    def __str__(self) -> str:
        return f"{self.voucher_number} [{self.status}]"


class VoucherLine(models.Model):
    """Individual debit or credit line posted to the General Ledger."""

    class PartyType(models.TextChoices):
        CUSTOMER = "CUSTOMER", "Customer"
        SUPPLIER = "SUPPLIER", "Supplier"

    voucher = models.ForeignKey(Voucher, on_delete=models.CASCADE, related_name="lines")
    line_no = models.PositiveIntegerField()
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="ledger_lines")
    party_type = models.CharField(max_length=15, choices=PartyType.choices, blank=True)
    party_id = models.BigIntegerField(null=True, blank=True)
    debit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    credit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_code = models.ForeignKey(
        TaxCode, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    description = models.CharField(max_length=255, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "voucher_lines"
        ordering = ["voucher", "line_no"]
        constraints = [
            models.UniqueConstraint(fields=["voucher", "line_no"], name="uq_voucher_line_no"),
            models.CheckConstraint(
                condition=Q(debit__gte=0) & Q(credit__gte=0),
                name="ck_vline_non_negative",
            ),
            models.CheckConstraint(
                condition=(Q(debit__gt=0) & Q(credit=0)) | (Q(credit__gt=0) & Q(debit=0)),
                name="ck_vline_xor_dr_cr",
            ),
            models.CheckConstraint(
                condition=(Q(party_type="") & Q(party_id__isnull=True))
                | (~Q(party_type="") & Q(party_id__isnull=False)),
                name="ck_vline_party_pair",
            ),
        ]
        indexes = [
            models.Index(fields=["account", "voucher"], name="idx_vline_account_voucher"),
            models.Index(fields=["party_type", "party_id", "account"], name="idx_vline_party"),
        ]

    def __str__(self) -> str:
        side = f"DR {self.debit}" if self.debit > 0 else f"CR {self.credit}"
        return f"#{self.line_no} {self.account.code} {side}"


class CashBankAccount(models.Model):
    """Cash drawer or bank account mapped 1:1 to a GL Account (FR-25)."""

    class Kind(models.TextChoices):
        CASH = "CASH", "Cash"
        BANK = "BANK", "Bank"

    account = models.OneToOneField(
        Account, on_delete=models.PROTECT, related_name="cash_bank_profile"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    display_name = models.CharField(max_length=120)
    bank_name = models.CharField(max_length=120, blank=True)
    branch = models.CharField(max_length=120, blank=True)
    account_number = models.CharField(max_length=60, blank=True)
    iban = models.CharField(max_length=60, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "cash_bank_accounts"
        ordering = ["kind", "display_name"]

    def __str__(self) -> str:
        return f"{self.display_name} ({self.kind})"


class BankStatement(models.Model):
    """Bank statement header for reconciliation (FR-26)."""

    cash_bank_account = models.ForeignKey(
        CashBankAccount, on_delete=models.PROTECT, related_name="statements"
    )
    statement_date = models.DateField()
    opening_balance = models.DecimalField(max_digits=18, decimal_places=2)
    closing_balance = models.DecimalField(max_digits=18, decimal_places=2)
    reference = models.CharField(max_length=80, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "bank_statements"
        ordering = ["-statement_date", "-id"]

    def __str__(self) -> str:
        return f"{self.cash_bank_account.display_name} - {self.statement_date}"


class BankStatementLine(models.Model):
    class Status(models.TextChoices):
        UNMATCHED = "UNMATCHED", "Unmatched"
        MATCHED = "MATCHED", "Matched"

    statement = models.ForeignKey(
        BankStatement, on_delete=models.CASCADE, related_name="lines"
    )
    txn_date = models.DateField()
    description = models.CharField(max_length=255)
    reference_no = models.CharField(max_length=80, blank=True)
    amount = models.DecimalField(
        max_digits=18, decimal_places=2, help_text="Positive = deposit, Negative = withdrawal"
    )
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.UNMATCHED)
    matched_voucher_line = models.OneToOneField(
        VoucherLine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bank_match",
    )
    matched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True
    )
    matched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "bank_statement_lines"
        ordering = ["txn_date", "id"]

    def __str__(self) -> str:
        return f"{self.txn_date} {self.amount} [{self.status}]"


class GeneralBookEntry(models.Model):
    """General Book (Day Book) entry that balances and transfers into specific ledgers."""

    class EntryType(models.TextChoices):
        SPENT = "SPENT", "Spent / Paid Out"
        RECEIVED = "RECEIVED", "Received In"

    class PaymentMode(models.TextChoices):
        CASH = "CASH", "Cash (Cash Ledger)"
        BANK_TRANSFER = "BANK_TRANSFER", "Bank Transfer (Bank Ledger)"
        CREDIT = "CREDIT", "Credit (Party Ledger)"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft (Not Transferred)"
        POSTED = "POSTED", "Transferred to Ledgers"

    entry_number = models.CharField(max_length=40, unique=True)
    entry_date = models.DateField()
    name = models.CharField(max_length=200, help_text="Person, payee, or party name")
    where_spent = models.CharField(max_length=255, help_text="Where it was spent or received from")
    entry_type = models.CharField(max_length=15, choices=EntryType.choices, default=EntryType.SPENT)
    payment_mode = models.CharField(
        max_length=15, choices=PaymentMode.choices, default=PaymentMode.CASH
    )
    cash_bank_account = models.ForeignKey(
        CashBankAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="general_book_entries",
    )
    target_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name="general_book_targets",
        help_text="Specific ledger account to transfer this entry into",
    )
    debit_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="general_book_debits",
        help_text="Explicit Debitor (Dr) account when entered directly as Dr/Cr",
    )
    credit_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="general_book_credits",
        help_text="Explicit Creditor (Cr) account when entered directly as Dr/Cr",
    )
    party_type = models.CharField(max_length=15, blank=True)
    party_id = models.BigIntegerField(null=True, blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    voucher = models.ForeignKey(
        Voucher,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="gb_entries_created"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="gb_entries_posted",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "general_book_entries"
        verbose_name = "General Book Entry"
        verbose_name_plural = "General Book Entries"
        ordering = ["-entry_date", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="ck_gb_amount_pos"),
            models.CheckConstraint(
                condition=(Q(party_type="") & Q(party_id__isnull=True))
                | (~Q(party_type="") & Q(party_id__isnull=False)),
                name="ck_gb_party_pair",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.entry_number} | {self.name} | {self.where_spent} ({self.amount})"
