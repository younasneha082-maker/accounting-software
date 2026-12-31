"""Accounting & GL posting engine: balanced vouchers, reversals, period controls."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import (
    BusinessRuleError,
    ClosedPeriodError,
    DuplicatePostingError,
    UnbalancedVoucherError,
)
from apps.core.models import AuditLog, DocumentSequence, User
from apps.core.services import log_audit, next_document_number, require_admin

from .models import Account, AccountingPeriod, CashBankAccount, PeriodEvent, TaxCode, Voucher, VoucherLine

TWO_DP = Decimal("0.01")


def money(value: Decimal | int | str) -> Decimal:
    return Decimal(value).quantize(TWO_DP, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class LedgerLineSpec:
    account: Account
    debit: Decimal = Decimal("0.00")
    credit: Decimal = Decimal("0.00")
    party_type: str = ""
    party_id: int | None = None
    tax_code: TaxCode | None = None
    description: str = ""


def get_system_account(system_role: str) -> Account:
    try:
        return Account.objects.get(system_role=system_role, is_active=True)
    except Account.DoesNotExist as exc:
        raise BusinessRuleError(
            f"Required active system account '{system_role}' is not configured."
        ) from exc


def get_open_period(txn_date: date, *, allow_closed: bool = False) -> AccountingPeriod:
    period = AccountingPeriod.objects.filter(
        start_date__lte=txn_date, end_date__gte=txn_date
    ).first()
    if period is None:
        raise BusinessRuleError(f"No accounting period exists for date {txn_date}.")
    if period.status == AccountingPeriod.Status.CLOSED and not allow_closed:
        raise ClosedPeriodError(f"Accounting period '{period.name}' is closed.")
    return period


def _voucher_doc_type(voucher_type: str) -> str:
    return {
        Voucher.VoucherType.JOURNAL: DocumentSequence.DocType.JV,
        Voucher.VoucherType.PAYMENT: DocumentSequence.DocType.PV,
        Voucher.VoucherType.RECEIPT: DocumentSequence.DocType.RV,
        Voucher.VoucherType.CONTRA: DocumentSequence.DocType.CV,
        Voucher.VoucherType.OPENING: DocumentSequence.DocType.OV,
        Voucher.VoucherType.CLOSING: DocumentSequence.DocType.CLV,
        Voucher.VoucherType.REVERSAL: DocumentSequence.DocType.REV,
        Voucher.VoucherType.SYSTEM: DocumentSequence.DocType.JV,
    }.get(voucher_type, DocumentSequence.DocType.JV)


@transaction.atomic
def create_and_post_voucher(
    *,
    voucher_type: str,
    voucher_date: date,
    narration: str,
    lines: Iterable[LedgerLineSpec],
    posted_by: User,
    source_type: str = "",
    source_id: int | None = None,
    posting_role: str = Voucher.PostingRole.MAIN,
    voucher_number: str | None = None,
    reverses_voucher: Voucher | None = None,
    allow_closed_period: bool = False,
) -> Voucher:
    """Create, validate, and atomically post a double-entry voucher."""
    if source_type and source_id is not None:
        if Voucher.objects.filter(
            source_type=source_type, source_id=source_id, posting_role=posting_role
        ).exists():
            raise DuplicatePostingError(
                f"Source {source_type}#{source_id} ({posting_role}) has already been posted."
            )

    period = get_open_period(voucher_date, allow_closed=allow_closed_period)

    normalized_lines: list[LedgerLineSpec] = []
    total_dr = Decimal("0.00")
    total_cr = Decimal("0.00")

    for spec in lines:
        dr = money(spec.debit)
        cr = money(spec.credit)
        if dr < 0 or cr < 0:
            raise UnbalancedVoucherError("Voucher lines cannot contain negative amounts.")
        if dr == 0 and cr == 0:
            continue  # Skip zero-value helper lines
        if dr > 0 and cr > 0:
            raise UnbalancedVoucherError("A single voucher line cannot have both debit and credit.")
        if not spec.account.is_postable or not spec.account.is_active:
            raise BusinessRuleError(
                f"Account '{spec.account.code}' is inactive or not postable."
            )
        total_dr += dr
        total_cr += cr
        normalized_lines.append(
            LedgerLineSpec(
                account=spec.account,
                debit=dr,
                credit=cr,
                party_type=spec.party_type,
                party_id=spec.party_id,
                tax_code=spec.tax_code,
                description=spec.description,
            )
        )

    if not normalized_lines:
        raise UnbalancedVoucherError("Cannot post a voucher with no non-zero lines.")
    if total_dr != total_cr:
        raise UnbalancedVoucherError(
            f"Voucher is unbalanced: debit {total_dr} != credit {total_cr}."
        )

    number = voucher_number or next_document_number(
        _voucher_doc_type(voucher_type), fiscal_year=period.fiscal_year
    )
    now = timezone.now()

    # Create as DRAFT first, insert lines, then transition to POSTED so PostgreSQL
    # immutability triggers allow line insertion cleanly.
    voucher = Voucher.objects.create(
        voucher_number=number,
        voucher_type=voucher_type,
        voucher_date=voucher_date,
        period=period,
        status=Voucher.Status.DRAFT,
        source_type=source_type,
        source_id=source_id,
        posting_role=posting_role,
        reverses_voucher=reverses_voucher,
        narration=narration,
        total_debit=total_dr,
        total_credit=total_cr,
        created_by=posted_by,
    )

    VoucherLine.objects.bulk_create(
        [
            VoucherLine(
                voucher=voucher,
                line_no=idx,
                account=spec.account,
                party_type=spec.party_type,
                party_id=spec.party_id,
                debit=spec.debit,
                credit=spec.credit,
                tax_code=spec.tax_code,
                description=spec.description,
            )
            for idx, spec in enumerate(normalized_lines, start=1)
        ]
    )

    voucher.status = Voucher.Status.POSTED
    voucher.approved_by = posted_by
    voucher.approved_at = now
    voucher.posted_by = posted_by
    voucher.posted_at = now
    voucher.save(
        update_fields=["status", "approved_by", "approved_at", "posted_by", "posted_at", "updated_at"]
    )

    log_audit(
        actor=posted_by,
        action=AuditLog.Action.POST,
        entity_type="Voucher",
        entity_id=voucher.id,
        entity_ref=voucher.voucher_number,
        new_values={
            "type": voucher.voucher_type,
            "date": str(voucher.voucher_date),
            "total": str(total_dr),
            "source": f"{source_type}#{source_id}" if source_type else "",
        },
    )
    return voucher


@transaction.atomic
def reverse_voucher(
    voucher: Voucher,
    *,
    reversal_date: date,
    reason: str,
    actor: User,
) -> Voucher:
    """Reverse a posted voucher by creating an opposite entry and marking it REVERSED."""
    locked = Voucher.objects.select_for_update().get(pk=voucher.pk)
    if locked.status == Voucher.Status.REVERSED:
        raise DuplicatePostingError(f"Voucher {locked.voucher_number} is already reversed.")
    if locked.status != Voucher.Status.POSTED:
        raise BusinessRuleError("Only POSTED vouchers can be reversed.")
    if not reason.strip():
        raise BusinessRuleError("A reason is required to reverse a posted voucher.")

    rev_lines = [
        LedgerLineSpec(
            account=line.account,
            debit=line.credit,
            credit=line.debit,
            party_type=line.party_type,
            party_id=line.party_id,
            tax_code=line.tax_code,
            description=f"Reversal of {locked.voucher_number}: {line.description}",
        )
        for line in locked.lines.select_related("account", "tax_code").all()
    ]

    reversal = create_and_post_voucher(
        voucher_type=Voucher.VoucherType.REVERSAL,
        voucher_date=reversal_date,
        narration=f"Reversal of {locked.voucher_number}: {reason}",
        lines=rev_lines,
        posted_by=actor,
        reverses_voucher=locked,
    )

    # Allowed transition by PostgreSQL trigger trg_protect_posted_voucher
    locked.status = Voucher.Status.REVERSED
    locked.save(update_fields=["status", "updated_at"])

    log_audit(
        actor=actor,
        action=AuditLog.Action.REVERSE,
        entity_type="Voucher",
        entity_id=locked.id,
        entity_ref=locked.voucher_number,
        reason=reason,
        new_values={"reversal_voucher": reversal.voucher_number},
    )
    return reversal


@transaction.atomic
def close_period(period: AccountingPeriod, *, actor: User, reason: str = "") -> AccountingPeriod:
    locked = AccountingPeriod.objects.select_for_update().get(pk=period.pk)
    if locked.status == AccountingPeriod.Status.CLOSED:
        raise BusinessRuleError(f"Period '{locked.name}' is already closed.")
    locked.status = AccountingPeriod.Status.CLOSED
    locked.closed_at = timezone.now()
    locked.closed_by = actor
    locked.save(update_fields=["status", "closed_at", "closed_by"])
    PeriodEvent.objects.create(
        period=locked, event_type=PeriodEvent.EventType.CLOSED, actor=actor, reason=reason
    )
    log_audit(
        actor=actor,
        action=AuditLog.Action.CLOSE,
        entity_type="AccountingPeriod",
        entity_id=locked.id,
        entity_ref=locked.name,
        reason=reason,
    )
    return locked


@transaction.atomic
def reopen_period(period: AccountingPeriod, *, actor: User, reason: str) -> AccountingPeriod:
    require_admin(actor, action_label="reopen a closed accounting period")
    if not reason.strip():
        raise BusinessRuleError("A reason is required to reopen a closed period.")
    locked = AccountingPeriod.objects.select_for_update().get(pk=period.pk)
    if locked.status == AccountingPeriod.Status.OPEN:
        raise BusinessRuleError(f"Period '{locked.name}' is already open.")
    locked.status = AccountingPeriod.Status.OPEN
    locked.save(update_fields=["status"])
    PeriodEvent.objects.create(
        period=locked, event_type=PeriodEvent.EventType.REOPENED, actor=actor, reason=reason
    )
    log_audit(
        actor=actor,
        action=AuditLog.Action.REOPEN,
        entity_type="AccountingPeriod",
        entity_id=locked.id,
        entity_ref=locked.name,
        reason=reason,
    )
    return locked


@transaction.atomic
def post_general_book_entry(
    entry, *, actor: User, posting_role: str = Voucher.PostingRole.MAIN
):
    """Balance a General Book entry and transfer it to its specific & Cash/Bank/Party ledgers."""
    from .models import GeneralBookEntry

    gb = GeneralBookEntry.objects.select_for_update(of=("self",)).select_related(
        "target_account", "debit_account", "credit_account", "cash_bank_account__account"
    ).get(pk=entry.pk)
    if gb.status == GeneralBookEntry.Status.POSTED:
        raise DuplicatePostingError(f"General Book entry {gb.entry_number} is already transferred.")

    amt = money(gb.amount)
    if amt <= 0:
        raise BusinessRuleError("Amount must be greater than zero.")

    # Direct Debitor (Dr) / Creditor (Cr) mode when both accounts are explicitly chosen
    if gb.debit_account_id and gb.credit_account_id:
        if gb.debit_account_id == gb.credit_account_id:
            raise BusinessRuleError(
                f"Debitor (Dr) and Creditor (Cr) cannot both be '{gb.debit_account.code} — {gb.debit_account.name}'."
            )
        desc = f"General Book {gb.entry_number} | {gb.name} | {gb.where_spent}"
        lines = [
            LedgerLineSpec(
                account=gb.debit_account,
                debit=amt,
                party_type=gb.party_type,
                party_id=gb.party_id,
                description=desc,
            ),
            LedgerLineSpec(
                account=gb.credit_account,
                credit=amt,
                party_type=gb.party_type,
                party_id=gb.party_id,
                description=desc,
            ),
        ]
        v_type = Voucher.VoucherType.JOURNAL
    else:
        # Legacy SPENT / RECEIVED mode using target_account + payment_mode
        if gb.payment_mode == GeneralBookEntry.PaymentMode.CREDIT:
            if not gb.party_type or not gb.party_id:
                raise BusinessRuleError("Select a Customer or Supplier when using Credit (Party Ledger).")
            offset_acct = get_system_account(
                Account.SystemRole.SUPPLIER_ADVANCE if gb.party_type == "SUPPLIER" and gb.entry_type == GeneralBookEntry.EntryType.SPENT
                else (
                    Account.SystemRole.AP if gb.party_type == "SUPPLIER"
                    else Account.SystemRole.AR
                )
            )
            mode_desc = f"Credit (Party Ledger)"
        else:
            if gb.cash_bank_account is None:
                raise BusinessRuleError("Select a Cash or Bank account to balance this entry.")
            offset_acct = gb.cash_bank_account.account
            mode_desc = (
                f"Bank ({gb.cash_bank_account.bank_name or gb.cash_bank_account.display_name})"
                if gb.cash_bank_account.kind == "BANK"
                else f"Cash ({gb.cash_bank_account.display_name})"
            )

        if offset_acct.id == gb.target_account_id:
            raise BusinessRuleError(
                f"Debit and credit ledger cannot both be '{offset_acct.code} — {offset_acct.name}'."
            )

        desc = f"General Book {gb.entry_number} | {gb.name} | {gb.where_spent} | {mode_desc}"
        if gb.entry_type == GeneralBookEntry.EntryType.SPENT:
            # Spent / Paid Out: Dr Specific Ledger / Cr Cash or Bank or Party
            lines = [
                LedgerLineSpec(
                    account=gb.target_account,
                    debit=amt,
                    party_type=gb.party_type,
                    party_id=gb.party_id,
                    description=desc,
                ),
                LedgerLineSpec(
                    account=offset_acct,
                    credit=amt,
                    party_type=gb.party_type,
                    party_id=gb.party_id,
                    description=desc,
                ),
            ]
            v_type = Voucher.VoucherType.PAYMENT if gb.payment_mode != GeneralBookEntry.PaymentMode.CREDIT else Voucher.VoucherType.JOURNAL
        else:
            # Received In: Dr Cash or Bank or Party / Cr Specific Ledger
            lines = [
                LedgerLineSpec(
                    account=offset_acct,
                    debit=amt,
                    party_type=gb.party_type,
                    party_id=gb.party_id,
                    description=desc,
                ),
                LedgerLineSpec(
                    account=gb.target_account,
                    credit=amt,
                    party_type=gb.party_type,
                    party_id=gb.party_id,
                    description=desc,
                ),
            ]
            v_type = Voucher.VoucherType.RECEIPT if gb.payment_mode != GeneralBookEntry.PaymentMode.CREDIT else Voucher.VoucherType.JOURNAL

    voucher = create_and_post_voucher(
        voucher_type=v_type,
        voucher_date=gb.entry_date,
        narration=desc,
        lines=lines,
        posted_by=actor,
        source_type="GENERAL_BOOK",
        source_id=gb.id,
        posting_role=posting_role,
    )

    gb.status = GeneralBookEntry.Status.POSTED
    gb.voucher = voucher
    gb.posted_by = actor
    gb.posted_at = timezone.now()
    gb.save(update_fields=["status", "voucher", "posted_by", "posted_at"])
    return gb


@transaction.atomic
def edit_general_book_entry(
    entry,
    *,
    actor: User,
    entry_date: date,
    name: str,
    where_spent: str,
    entry_type: str,
    payment_mode: str,
    target_account: Account,
    amount: Decimal,
    cash_bank_account: CashBankAccount | None = None,
    debit_account: Account | None = None,
    credit_account: Account | None = None,
    party_type: str = "",
    party_id: int | None = None,
    transfer_now: bool = False,
    reason: str = "",
):
    """Edit a Draft or Posted General Book entry while preserving strict double-entry immutability.

    - DRAFT entries update in place (and optionally post immediately if `transfer_now=True`).
    - POSTED entries atomically reverse their original voucher and post a fresh replacement voucher
      under a unique `posting_role` (`EDIT_1`, `EDIT_2`, ...), keeping full audit history intact.
    """
    from .models import GeneralBookEntry

    amt = money(amount)
    if not name.strip():
        raise BusinessRuleError("Name is required.")
    if not where_spent.strip():
        raise BusinessRuleError("'Where it spent' description is required.")
    if amt <= 0:
        raise BusinessRuleError("Amount must be greater than zero.")

    gb = GeneralBookEntry.objects.select_for_update(of=("self",)).get(pk=entry.pk)
    was_posted = gb.status == GeneralBookEntry.Status.POSTED
    old_voucher = gb.voucher if was_posted else None

    if was_posted and old_voucher is not None:
        reverse_voucher(
            old_voucher,
            reversal_date=entry_date,
            reason=reason.strip() or f"Edited General Book entry {gb.entry_number}",
            actor=actor,
        )

    gb.entry_date = entry_date
    gb.name = name.strip()
    gb.where_spent = where_spent.strip()
    gb.entry_type = entry_type
    gb.payment_mode = payment_mode
    gb.target_account = target_account
    gb.debit_account = debit_account
    gb.credit_account = credit_account
    gb.cash_bank_account = cash_bank_account
    gb.party_type = party_type
    gb.party_id = party_id
    gb.amount = amt

    if was_posted:
        gb.status = GeneralBookEntry.Status.DRAFT
        gb.voucher = None
        gb.save()
        edit_n = Voucher.objects.filter(source_type="GENERAL_BOOK", source_id=gb.id).count()
        return post_general_book_entry(gb, actor=actor, posting_role=f"EDIT_{edit_n}")

    gb.save()
    if transfer_now:
        return post_general_book_entry(gb, actor=actor)
    return gb


@transaction.atomic
def delete_general_book_entry(entry, *, actor: User, reason: str = "") -> tuple[str, str | None]:
    """Delete a General Book entry while preserving strict double-entry integrity.

    - DRAFT entries are deleted directly.
    - POSTED entries first reverse their posted voucher atomically so every affected
      ledger is unwound cleanly, then delete the General Book row.
    """
    from .models import GeneralBookEntry

    gb = GeneralBookEntry.objects.select_for_update(of=("self",)).get(pk=entry.pk)
    entry_number = gb.entry_number
    reversal_number = None

    if gb.status == GeneralBookEntry.Status.POSTED and gb.voucher_id:
        reversal = reverse_voucher(
            gb.voucher,
            reversal_date=gb.entry_date,
            reason=reason.strip() or f"Deleted General Book entry {gb.entry_number}",
            actor=actor,
        )
        reversal_number = reversal.voucher_number

    gb.delete()
    return entry_number, reversal_number
