"""Seed default roles, company settings, Chart of Accounts, UOMs, fiscal year & sequences."""
import calendar
from datetime import date

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.accounting.models import Account, AccountingPeriod, CashBankAccount, FiscalYear
from apps.core.models import CompanySettings, DocumentSequence, Role
from apps.parties.models import Supplier
from apps.spare_parts.models import PartCategory, UnitOfMeasure

DEFAULT_ROLES = [
    (Role.Code.ADMIN, "Admin", "Full access including discount approval, settings, and period reopening."),
    (Role.Code.ACCOUNTANT, "Accountant", "Manage vouchers, ledger, bills, invoices, payments, receipts, tax, and financial reports."),
    (Role.Code.INVENTORY_MANAGER, "Inventory Manager", "Manage motorcycles, spare parts, GRNs, stock adjustments, and physical counts."),
    (Role.Code.STAFF, "Staff", "Enter permitted purchase, sales, and inventory transactions."),
    (Role.Code.AUDITOR, "Auditor / Viewer", "Read-only access to financial, inventory, and audit records."),
]

# (code, name, account_type, normal_balance, system_role, is_control, allow_manual)
DEFAULT_ACCOUNTS = [
    # Assets (1xxx)
    ("1100", "Cash in Hand", Account.AccountType.ASSET, "DR", Account.SystemRole.CASH, False, True),
    ("1120", "Bank Account", Account.AccountType.ASSET, "DR", None, False, True),
    ("1200", "Accounts Receivable", Account.AccountType.ASSET, "DR", Account.SystemRole.AR, True, False),
    ("1310", "Motorcycle Inventory", Account.AccountType.ASSET, "DR", Account.SystemRole.MC_INVENTORY, True, False),
    ("1320", "Spare Parts Inventory", Account.AccountType.ASSET, "DR", Account.SystemRole.SP_INVENTORY, True, False),
    ("1400", "Supplier Advances", Account.AccountType.ASSET, "DR", Account.SystemRole.SUPPLIER_ADVANCE, True, False),
    ("1500", "Input Tax Receivable", Account.AccountType.ASSET, "DR", Account.SystemRole.TAX_INPUT, False, False),
    # Liabilities (2xxx)
    ("2100", "Accounts Payable", Account.AccountType.LIABILITY, "CR", Account.SystemRole.AP, True, False),
    ("2150", "Goods Received Not Invoiced (GRNI)", Account.AccountType.LIABILITY, "CR", Account.SystemRole.GRNI, True, False),
    ("2200", "Customer Advances & Reservation Deposits", Account.AccountType.LIABILITY, "CR", Account.SystemRole.CUSTOMER_ADVANCE, True, False),
    ("2300", "Output Tax Payable", Account.AccountType.LIABILITY, "CR", Account.SystemRole.TAX_OUTPUT, False, False),
    ("2320", "NEV Levy Payable", Account.AccountType.LIABILITY, "CR", Account.SystemRole.NEV_PAYABLE, False, False),
    ("2350", "Registration Fee Payable (Pass-through)", Account.AccountType.LIABILITY, "CR", Account.SystemRole.REG_PAYABLE, False, True),
    # Equity (3xxx)
    ("3100", "Opening Balance Equity", Account.AccountType.EQUITY, "CR", Account.SystemRole.OPENING_EQUITY, False, False),
    ("3200", "Retained Earnings", Account.AccountType.EQUITY, "CR", Account.SystemRole.RETAINED_EARNINGS, False, False),
    ("3300", "Current Year Profit / Loss", Account.AccountType.EQUITY, "CR", Account.SystemRole.CURRENT_YEAR_PROFIT, False, False),
    # Income (4xxx)
    ("4110", "Motorcycle Sales", Account.AccountType.INCOME, "CR", Account.SystemRole.MC_SALES, False, False),
    ("4120", "Spare Parts Sales", Account.AccountType.INCOME, "CR", Account.SystemRole.SP_SALES, False, False),
    ("4130", "Sales Returns - Motorcycles", Account.AccountType.INCOME, "DR", Account.SystemRole.SALES_RETURNS_MC, False, False),
    ("4140", "Sales Returns - Spare Parts", Account.AccountType.INCOME, "DR", Account.SystemRole.SALES_RETURNS_SP, False, False),
    ("4200", "Service & Fee Income", Account.AccountType.INCOME, "CR", Account.SystemRole.SERVICE_INCOME, False, True),
    # Expenses / COGS (5xxx - 6xxx)
    ("5110", "Purchased Account of Motorcycle", Account.AccountType.EXPENSE, "DR", Account.SystemRole.MC_COGS, False, False),
    ("5120", "Purchased Account of Spare Parts", Account.AccountType.EXPENSE, "DR", Account.SystemRole.SP_COGS, False, False),
    ("5200", "Discounts Allowed", Account.AccountType.EXPENSE, "DR", Account.SystemRole.DISCOUNT_ALLOWED, False, False),
    ("5310", "Freight Inward Expense", Account.AccountType.EXPENSE, "DR", Account.SystemRole.FREIGHT_IN_EXPENSE, False, True),
    ("5320", "Delivery Expense", Account.AccountType.EXPENSE, "DR", Account.SystemRole.DELIVERY_EXPENSE, False, True),
    ("5330", "Registration Expense", Account.AccountType.EXPENSE, "DR", Account.SystemRole.REGISTRATION_EXPENSE, False, True),
    ("5400", "Purchase Price Variance", Account.AccountType.EXPENSE, "DR", Account.SystemRole.PURCHASE_PRICE_VARIANCE, False, False),
    ("5510", "Electricity & Utilities Expense", Account.AccountType.EXPENSE, "DR", None, False, True),
    ("5520", "Rent Expense", Account.AccountType.EXPENSE, "DR", None, False, True),
    ("5530", "Salaries & Wages Expense", Account.AccountType.EXPENSE, "DR", None, False, True),
    ("5540", "Office & Tea Expense", Account.AccountType.EXPENSE, "DR", None, False, True),
    ("5550", "Repairs & Maintenance Expense", Account.AccountType.EXPENSE, "DR", None, False, True),
    ("5590", "Miscellaneous Expense", Account.AccountType.EXPENSE, "DR", None, False, True),
    ("6100", "Stock Loss / Damaged Expense", Account.AccountType.EXPENSE, "DR", Account.SystemRole.STOCK_LOSS_EXPENSE, False, False),
    ("6150", "Stock Gain Adjustment", Account.AccountType.EXPENSE, "CR", Account.SystemRole.STOCK_GAIN_ADJUSTMENT, False, False),
]

DEFAULT_UOMS = [
    ("PCS", "Pieces", False),
    ("SET", "Set", False),
    ("PAIR", "Pair", False),
    ("BOX", "Box", False),
    ("LTR", "Liter", True),
]


def _add_month(year: int, month: int, offset: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + offset
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


class Command(BaseCommand):
    help = "Seed default roles, company settings, Chart of Accounts, UOMs, and July–June fiscal year."

    @transaction.atomic
    def handle(self, *args, **options):
        for code, name, desc in DEFAULT_ROLES:
            Role.objects.get_or_create(
                code=code, defaults={"name": name, "description": desc, "is_system": True}
            )

        CompanySettings.objects.get_or_create(
            id=1,
            defaults={
                "legal_name": "My Motorcycle Business",
                "currency_code": "PKR",
                "fiscal_year_start_month": 7,
                "allow_negative_stock": False,
                "require_discount_admin_approval": True,
                "require_reservation_deposit": True,
            },
        )

        for code, name, acct_type, norm_bal, sys_role, is_ctrl, allow_manual in DEFAULT_ACCOUNTS:
            Account.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "account_type": acct_type,
                    "normal_balance": norm_bal,
                    "system_role": sys_role,
                    "is_postable": True,
                    "is_control_account": is_ctrl,
                    "allow_manual_posting": allow_manual,
                },
            )

        cash_acct = Account.objects.get(system_role=Account.SystemRole.CASH)
        CashBankAccount.objects.get_or_create(
            account=cash_acct,
            defaults={
                "kind": CashBankAccount.Kind.CASH,
                "display_name": "Cash in Hand",
            },
        )

        bank_acct = Account.objects.get(code="1120")
        CashBankAccount.objects.get_or_create(
            account=bank_acct,
            defaults={
                "kind": CashBankAccount.Kind.BANK,
                "display_name": "Main Bank Account",
                "bank_name": "Main Bank",
            },
        )

        Supplier.objects.get_or_create(
            code="S-ATLAS",
            defaults={
                "name": "Atlas Honda",
                "phone": "042-111-111-000",
                "is_active": True,
            },
        )

        PartCategory.objects.get_or_create(name="General")

        for code, name, allow_dec in DEFAULT_UOMS:
            UnitOfMeasure.objects.get_or_create(
                code=code, defaults={"name": name, "allow_decimal": allow_dec}
            )

        # Create current July–June fiscal year
        today = date.today()
        start_year = today.year if today.month >= 7 else today.year - 1
        fy_name = f"FY {start_year}-{str(start_year + 1)[-2:]}"
        fy, created = FiscalYear.objects.get_or_create(
            name=fy_name,
            defaults={
                "start_date": date(start_year, 7, 1),
                "end_date": date(start_year + 1, 6, 30),
            },
        )
        if created:
            for idx in range(12):
                y, m = _add_month(start_year, 7, idx)
                last_day = calendar.monthrange(y, m)[1]
                AccountingPeriod.objects.create(
                    fiscal_year=fy,
                    period_number=idx + 1,
                    name=f"{calendar.month_abbr[m]} {y}",
                    start_date=date(y, m, 1),
                    end_date=date(y, m, last_day),
                )

        # Default document sequences (formats configurable later)
        for doc_type in DocumentSequence.DocType:
            is_global = doc_type == DocumentSequence.DocType.MC
            DocumentSequence.objects.get_or_create(
                doc_type=doc_type,
                fiscal_year=None if is_global else fy,
                defaults={
                    "prefix": doc_type.value,
                    "padding": 6,
                    "pattern": "{prefix}-{seq}" if is_global else "{prefix}-{fy}-{seq}",
                },
            )

        self.stdout.write(self.style.SUCCESS(f"Seeded defaults successfully (fiscal year: {fy_name})."))
