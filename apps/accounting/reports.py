"""Financial report query helpers (Trial Balance, P&L, Balance Sheet, GL Ledger)."""
from datetime import date
from decimal import Decimal

from django.db.models import Sum

from .models import Account, Voucher, VoucherLine
from .services import money

POSTED_STATUSES = [Voucher.Status.POSTED, Voucher.Status.REVERSED]


def trial_balance_data(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    account_ids: list[int] | None = None,
) -> dict:
    """Return Trial Balance rows and totals for posted vouchers in optional date range."""
    qs = VoucherLine.objects.filter(voucher__status__in=POSTED_STATUSES)
    if start_date:
        qs = qs.filter(voucher__voucher_date__gte=start_date)
    if end_date:
        qs = qs.filter(voucher__voucher_date__lte=end_date)
    if account_ids is not None:
        qs = qs.filter(account_id__in=account_ids)

    totals_by_acct = {
        row["account_id"]: (money(row["dr"] or 0), money(row["cr"] or 0))
        for row in qs.values("account_id").annotate(dr=Sum("debit"), cr=Sum("credit"))
    }

    rows = []
    total_dr = Decimal("0.00")
    total_cr = Decimal("0.00")

    accts_qs = Account.objects.filter(is_postable=True).order_by("code")
    if account_ids is not None:
        accts_qs = accts_qs.filter(id__in=account_ids)

    # Breakdown per supplier for Supplier Advances (1400)
    from apps.parties.models import Supplier

    sup_adv_acct = Account.objects.filter(system_role=Account.SystemRole.SUPPLIER_ADVANCE).first()
    sup_adv_breakdown: list[dict] = []
    if sup_adv_acct:
        adv_qs = qs.filter(account_id=sup_adv_acct.id, party_type="SUPPLIER", party_id__isnull=False)
        adv_by_sup = list(adv_qs.values("party_id").annotate(dr=Sum("debit"), cr=Sum("credit")))
        sup_map = {
            s.id: s.name
            for s in Supplier.objects.filter(id__in=[r["party_id"] for r in adv_by_sup])
        }
        for r in adv_by_sup:
            net_sup = money((r["dr"] or 0) - (r["cr"] or 0))
            if net_sup != 0:
                sup_adv_breakdown.append(
                    {
                        "supplier_id": r["party_id"],
                        "supplier_name": sup_map.get(r["party_id"], f"Supplier #{r['party_id']}"),
                        "balance_dr": net_sup if net_sup > 0 else Decimal("0.00"),
                        "balance_cr": -net_sup if net_sup < 0 else Decimal("0.00"),
                        "net": net_sup,
                    }
                )
        sup_adv_breakdown.sort(key=lambda x: x["supplier_name"].lower())

    for acct in accts_qs:
        dr, cr = totals_by_acct.get(acct.id, (Decimal("0.00"), Decimal("0.00")))
        if dr == 0 and cr == 0:
            continue
        net = dr - cr
        bal_dr = net if net > 0 else Decimal("0.00")
        bal_cr = -net if net < 0 else Decimal("0.00")
        total_dr += bal_dr
        total_cr += bal_cr
        rows.append(
            {
                "account": acct,
                "period_dr": dr,
                "period_cr": cr,
                "balance_dr": bal_dr,
                "balance_cr": bal_cr,
                "supplier_breakdown": sup_adv_breakdown
                if acct.system_role == Account.SystemRole.SUPPLIER_ADVANCE
                else [],
            }
        )

    return {
        "rows": rows,
        "total_dr": money(total_dr),
        "total_cr": money(total_cr),
        "balanced": money(total_dr) == money(total_cr),
    }


def profit_loss_data(*, start_date: date | None = None, end_date: date | None = None) -> dict:
    """Income Statement separating Income, COGS, and Operating Expenses."""
    qs = VoucherLine.objects.filter(voucher__status__in=POSTED_STATUSES)
    if start_date:
        qs = qs.filter(voucher__voucher_date__gte=start_date)
    if end_date:
        qs = qs.filter(voucher__voucher_date__lte=end_date)

    totals_by_acct = {
        row["account_id"]: (money(row["dr"] or 0), money(row["cr"] or 0))
        for row in qs.values("account_id").annotate(dr=Sum("debit"), cr=Sum("credit"))
    }

    income_rows, cogs_rows, expense_rows = [], [], []
    total_income = Decimal("0.00")
    total_cogs = Decimal("0.00")
    total_expense = Decimal("0.00")

    cogs_roles = {Account.SystemRole.MC_COGS, Account.SystemRole.SP_COGS}

    for acct in Account.objects.filter(
        account_type__in=[Account.AccountType.INCOME, Account.AccountType.EXPENSE]
    ).order_by("code"):
        dr, cr = totals_by_acct.get(acct.id, (Decimal("0.00"), Decimal("0.00")))
        if dr == 0 and cr == 0:
            continue
        if acct.account_type == Account.AccountType.INCOME:
            amt = money(cr - dr)
            total_income += amt
            income_rows.append({"account": acct, "amount": amt})
        elif acct.system_role in cogs_roles:
            amt = money(dr - cr)
            total_cogs += amt
            cogs_rows.append({"account": acct, "amount": amt})
        else:
            amt = money(dr - cr)
            total_expense += amt
            expense_rows.append({"account": acct, "amount": amt})

    gross_profit = money(total_income - total_cogs)
    net_profit = money(gross_profit - total_expense)
    return {
        "income_rows": income_rows,
        "cogs_rows": cogs_rows,
        "expense_rows": expense_rows,
        "total_income": money(total_income),
        "total_cogs": money(total_cogs),
        "gross_profit": gross_profit,
        "total_expense": money(total_expense),
        "net_profit": net_profit,
    }


def balance_sheet_data(*, as_of_date: date | None = None) -> dict:
    """Balance Sheet as of a given date; rolls up all Bank accounts into one 'Bank' line."""
    from .models import CashBankAccount

    qs = VoucherLine.objects.filter(voucher__status__in=POSTED_STATUSES)
    if as_of_date:
        qs = qs.filter(voucher__voucher_date__lte=as_of_date)

    totals_by_acct = {
        row["account_id"]: (money(row["dr"] or 0), money(row["cr"] or 0))
        for row in qs.values("account_id").annotate(dr=Sum("debit"), cr=Sum("credit"))
    }
    bank_acct_ids = set(
        CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK).values_list(
            "account_id", flat=True
        )
    )

    assets, liabilities, equity = [], [], []
    bank_total = Decimal("0.00")
    has_bank_activity = False
    total_assets = Decimal("0.00")
    total_liabilities = Decimal("0.00")
    total_equity = Decimal("0.00")
    income_net = Decimal("0.00")
    expense_net = Decimal("0.00")

    for acct in Account.objects.filter(is_postable=True).order_by("code"):
        dr, cr = totals_by_acct.get(acct.id, (Decimal("0.00"), Decimal("0.00")))
        if dr == 0 and cr == 0:
            continue
        if acct.account_type == Account.AccountType.ASSET:
            amt = money(dr - cr)
            total_assets += amt
            if acct.id in bank_acct_ids:
                bank_total += amt
                has_bank_activity = True
            else:
                assets.append({"account": acct, "amount": amt})
        elif acct.account_type == Account.AccountType.LIABILITY:
            amt = money(cr - dr)
            total_liabilities += amt
            liabilities.append({"account": acct, "amount": amt})
        elif acct.account_type == Account.AccountType.EQUITY:
            amt = money(cr - dr)
            total_equity += amt
            equity.append({"account": acct, "amount": amt})
        elif acct.account_type == Account.AccountType.INCOME:
            income_net += money(cr - dr)
        elif acct.account_type == Account.AccountType.EXPENSE:
            expense_net += money(dr - cr)

    if has_bank_activity:
        assets.append(
            {
                "account": None,
                "label": "Bank",
                "is_bank_group": True,
                "amount": money(bank_total),
            }
        )
        assets.sort(key=lambda r: "1120" if r.get("is_bank_group") else r["account"].code)

    unclosed_profit = money(income_net - expense_net)
    total_equity_with_profit = money(total_equity + unclosed_profit)
    total_l_plus_e = money(total_liabilities + total_equity_with_profit)

    return {
        "assets": assets,
        "liabilities": liabilities,
        "equity": equity,
        "total_assets": money(total_assets),
        "total_liabilities": money(total_liabilities),
        "total_equity": money(total_equity),
        "unclosed_profit": unclosed_profit,
        "total_equity_with_profit": total_equity_with_profit,
        "total_l_plus_e": total_l_plus_e,
        "balanced": money(total_assets) == total_l_plus_e,
    }


def account_ledger_data(
    account: Account,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict:
    """Detailed account ledger with opening balance and running balance (RPT-06)."""
    base_qs = VoucherLine.objects.filter(
        account=account, voucher__status__in=POSTED_STATUSES
    ).select_related("voucher")

    opening_bal = Decimal("0.00")
    if start_date:
        op = base_qs.filter(voucher__voucher_date__lt=start_date).aggregate(
            dr=Sum("debit"), cr=Sum("credit")
        )
        dr0 = op["dr"] or Decimal("0.00")
        cr0 = op["cr"] or Decimal("0.00")
        opening_bal = money(dr0 - cr0) if account.normal_balance == "DR" else money(cr0 - dr0)
        base_qs = base_qs.filter(voucher__voucher_date__gte=start_date)

    if end_date:
        base_qs = base_qs.filter(voucher__voucher_date__lte=end_date)

    running = opening_bal
    rows = []
    for ln in base_qs.order_by("voucher__voucher_date", "voucher__id", "line_no"):
        delta = (ln.debit - ln.credit) if account.normal_balance == "DR" else (ln.credit - ln.debit)
        running = money(running + delta)
        rows.append({"line": ln, "running_balance": running})

    return {
        "account": account,
        "opening_balance": opening_bal,
        "rows": rows,
        "closing_balance": running,
    }
