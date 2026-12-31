"""Trial balance, balance sheet identity, and GL-to-inventory reconciliation (INT-08, RPT-04)."""
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import F, Sum

from apps.motorcycles.models import Motorcycle
from apps.spare_parts.models import FIFOLayer, SparePart

from .models import Account, Voucher, VoucherLine
from .services import money


def gl_account_net_debit(system_role: str) -> Decimal:
    """Return SUM(debit - credit) for POSTED/REVERSED vouchers on a system account."""
    agg = VoucherLine.objects.filter(
        account__system_role=system_role,
        voucher__status__in=[Voucher.Status.POSTED, Voucher.Status.REVERSED],
    ).aggregate(dr=Sum("debit"), cr=Sum("credit"))
    return money((agg["dr"] or Decimal("0.00")) - (agg["cr"] or Decimal("0.00")))


@dataclass
class ReconciliationReport:
    trial_balance_dr: Decimal
    trial_balance_cr: Decimal
    assets_total: Decimal
    liabilities_total: Decimal
    equity_plus_profit: Decimal
    mc_subledger_value: Decimal
    mc_gl_value: Decimal
    sp_fifo_value: Decimal
    sp_gl_value: Decimal
    qty_mismatches: list[str]

    @property
    def trial_balance_ok(self) -> bool:
        return self.trial_balance_dr == self.trial_balance_cr

    @property
    def total_l_plus_e(self) -> Decimal:
        return money(self.liabilities_total + self.equity_plus_profit)

    @property
    def balance_sheet_ok(self) -> bool:
        return self.assets_total == self.total_l_plus_e

    @property
    def mc_reconciled(self) -> bool:
        return self.mc_subledger_value == self.mc_gl_value

    @property
    def sp_reconciled(self) -> bool:
        return self.sp_fifo_value == self.sp_gl_value and not self.qty_mismatches

    @property
    def all_ok(self) -> bool:
        return (
            self.trial_balance_ok
            and self.balance_sheet_ok
            and self.mc_reconciled
            and self.sp_reconciled
        )


def run_reconciliation() -> ReconciliationReport:
    """Verify double-entry, balance sheet, motorcycle & FIFO spare-parts reconciliation."""
    posted_lines = VoucherLine.objects.filter(
        voucher__status__in=[Voucher.Status.POSTED, Voucher.Status.REVERSED]
    )
    tb = posted_lines.aggregate(dr=Sum("debit"), cr=Sum("credit"))
    tb_dr = money(tb["dr"] or Decimal("0.00"))
    tb_cr = money(tb["cr"] or Decimal("0.00"))

    def _sum_type(acct_type: str) -> Decimal:
        agg = posted_lines.filter(account__account_type=acct_type).aggregate(
            dr=Sum("debit"), cr=Sum("credit")
        )
        dr = agg["dr"] or Decimal("0.00")
        cr = agg["cr"] or Decimal("0.00")
        if acct_type in (Account.AccountType.ASSET, Account.AccountType.EXPENSE):
            return money(dr - cr)
        return money(cr - dr)

    assets = _sum_type(Account.AccountType.ASSET)
    liabilities = _sum_type(Account.AccountType.LIABILITY)
    equity = _sum_type(Account.AccountType.EQUITY)
    income = _sum_type(Account.AccountType.INCOME)
    expense = _sum_type(Account.AccountType.EXPENSE)
    unclosed_profit = money(income - expense)

    # Motorcycle subledger (active on-hand inventory: IN_STOCK + RESERVED)
    mc_sub = money(
        Motorcycle.objects.filter(
            status__in=[Motorcycle.Status.IN_STOCK, Motorcycle.Status.RESERVED]
        ).aggregate(s=Sum("acquisition_cost"))["s"]
        or Decimal("0.00")
    )
    mc_gl = gl_account_net_debit(Account.SystemRole.MC_INVENTORY)

    # Spare parts FIFO layers value & qty check
    sp_fifo = money(
        FIFOLayer.objects.filter(remaining_qty__gt=0).aggregate(
            s=Sum(F("remaining_qty") * F("unit_cost"))
        )["s"]
        or Decimal("0.00")
    )
    sp_gl = gl_account_net_debit(Account.SystemRole.SP_INVENTORY)

    mismatches: list[str] = []
    for part in SparePart.objects.all():
        layer_qty = part.fifo_layers.aggregate(s=Sum("remaining_qty"))["s"] or Decimal("0.000")
        if layer_qty != part.quantity_on_hand:
            mismatches.append(
                f"{part.item_code}: cached={part.quantity_on_hand} vs fifo_layers={layer_qty}"
            )

    return ReconciliationReport(
        trial_balance_dr=tb_dr,
        trial_balance_cr=tb_cr,
        assets_total=assets,
        liabilities_total=liabilities,
        equity_plus_profit=money(equity + unclosed_profit),
        mc_subledger_value=mc_sub,
        mc_gl_value=mc_gl,
        sp_fifo_value=sp_fifo,
        sp_gl_value=sp_gl,
        qty_mismatches=mismatches,
    )
