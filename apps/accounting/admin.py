from django.contrib import admin

from .models import (
    Account,
    AccountingPeriod,
    BankStatement,
    BankStatementLine,
    CashBankAccount,
    FiscalYear,
    GeneralBookEntry,
    PeriodEvent,
    TaxCode,
    Voucher,
    VoucherLine,
)


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "account_type", "normal_balance", "system_role", "is_postable", "is_active")
    list_filter = ("account_type", "is_postable", "is_control_account", "is_active")
    search_fields = ("code", "name")


class AccountingPeriodInline(admin.TabularInline):
    model = AccountingPeriod
    extra = 0


@admin.register(FiscalYear)
class FiscalYearAdmin(admin.ModelAdmin):
    list_display = ("name", "start_date", "end_date", "status")
    inlines = [AccountingPeriodInline]


@admin.register(AccountingPeriod)
class AccountingPeriodAdmin(admin.ModelAdmin):
    list_display = ("name", "fiscal_year", "period_number", "start_date", "end_date", "status")
    list_filter = ("fiscal_year", "status")


@admin.register(PeriodEvent)
class PeriodEventAdmin(admin.ModelAdmin):
    list_display = ("period", "event_type", "actor", "created_at")


@admin.register(TaxCode)
class TaxCodeAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "tax_type", "rate", "is_inclusive", "is_active")


class VoucherLineInline(admin.TabularInline):
    model = VoucherLine
    extra = 2


@admin.register(Voucher)
class VoucherAdmin(admin.ModelAdmin):
    list_display = ("voucher_number", "voucher_type", "voucher_date", "status", "total_debit", "total_credit")
    list_filter = ("voucher_type", "status", "period")
    search_fields = ("voucher_number", "narration")
    inlines = [VoucherLineInline]


@admin.register(CashBankAccount)
class CashBankAccountAdmin(admin.ModelAdmin):
    list_display = ("display_name", "kind", "bank_name", "account", "is_active")


class BankStatementLineInline(admin.TabularInline):
    model = BankStatementLine
    extra = 0


@admin.register(BankStatement)
class BankStatementAdmin(admin.ModelAdmin):
    list_display = ("cash_bank_account", "statement_date", "opening_balance", "closing_balance")
    inlines = [BankStatementLineInline]


@admin.register(GeneralBookEntry)
class GeneralBookEntryAdmin(admin.ModelAdmin):
    list_display = ("entry_number", "entry_date", "name", "where_spent", "entry_type", "payment_mode", "target_account", "amount", "status")
    list_filter = ("entry_type", "payment_mode", "status")
    search_fields = ("entry_number", "name", "where_spent")
