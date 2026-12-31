"""Motorcycle lifecycle & reservation services (Specific Identification)."""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.accounting.models import CashBankAccount, Voucher
from apps.accounting.services import (
    LedgerLineSpec,
    create_and_post_voucher,
    get_system_account,
    money,
)
from apps.core.exceptions import BusinessRuleError
from apps.core.models import DocumentSequence, User
from apps.core.services import next_document_number
from apps.parties.models import Customer

from .models import Motorcycle, MotorcycleEvent, MotorcycleReservation


@transaction.atomic
def reserve_motorcycle(
    *,
    motorcycle: Motorcycle,
    customer: Customer,
    deposit_amount: Decimal,
    cash_bank_account: CashBankAccount | None = None,
    reservation_date: date,
    actor: User,
    expires_at: date | None = None,
    notes: str = "",
) -> MotorcycleReservation:
    """Reserve an IN_STOCK motorcycle with a required deposit (Cash, Bank Transfer, or Credit/Party Ledger)."""
    deposit = money(deposit_amount)
    if deposit <= 0:
        raise BusinessRuleError("Reservation deposit must be greater than zero.")

    mc = Motorcycle.objects.select_for_update().get(pk=motorcycle.pk)
    if mc.status != Motorcycle.Status.IN_STOCK:
        raise BusinessRuleError(
            f"Motorcycle {mc.internal_id} cannot be reserved (current status: {mc.status})."
        )

    res_no = next_document_number(DocumentSequence.DocType.RES, doc_date=reservation_date)
    reservation = MotorcycleReservation.objects.create(
        reservation_number=res_no,
        motorcycle=mc,
        customer=customer,
        expires_at=expires_at,
        deposit_amount=deposit,
        deposit_remaining=deposit,
        status=MotorcycleReservation.Status.ACTIVE,
        created_by=actor,
    )

    advance_acct = get_system_account("CUSTOMER_ADVANCE")
    model_label = f"{mc.variant.model.brand.name} {mc.variant.model.name} {mc.variant.name} ({mc.variant.model_year})"
    if cash_bank_account is None:
        debit_acct = get_system_account("AR")
        mode_label = "Credit (Party Ledger)"
        v_type = Voucher.VoucherType.JOURNAL
    elif cash_bank_account.kind == CashBankAccount.Kind.BANK:
        debit_acct = cash_bank_account.account
        mode_label = f"Bank ({cash_bank_account.bank_name or cash_bank_account.display_name})"
        v_type = Voucher.VoucherType.RECEIPT
    else:
        debit_acct = cash_bank_account.account
        mode_label = f"Cash ({cash_bank_account.display_name})"
        v_type = Voucher.VoucherType.RECEIPT

    deposit_desc = f"Advance Booking {res_no} | Customer: {customer.name} | Model: {model_label} | {mode_label}"
    voucher = create_and_post_voucher(
        voucher_type=v_type,
        voucher_date=reservation_date,
        narration=deposit_desc,
        lines=[
            LedgerLineSpec(
                account=debit_acct,
                debit=deposit,
                party_type="CUSTOMER",
                party_id=customer.id,
                description=deposit_desc,
            ),
            LedgerLineSpec(
                account=advance_acct,
                credit=deposit,
                party_type="CUSTOMER",
                party_id=customer.id,
                description=f"Refundable deposit {res_no} | {model_label}",
            ),
        ],
        posted_by=actor,
        source_type="RESERVATION",
        source_id=reservation.id,
        posting_role=Voucher.PostingRole.DEPOSIT,
    )

    reservation.receipt_voucher = voucher
    reservation.save(update_fields=["receipt_voucher"])

    mc.status = Motorcycle.Status.RESERVED
    mc.save(update_fields=["status", "updated_at"])

    MotorcycleEvent.objects.create(
        motorcycle=mc,
        event_type=MotorcycleEvent.EventType.RESERVED,
        from_status=Motorcycle.Status.IN_STOCK,
        to_status=Motorcycle.Status.RESERVED,
        source_type="RESERVATION",
        source_id=reservation.id,
        voucher=voucher,
        actor=actor,
        notes=notes or f"Reserved by {customer.name} ({res_no}), deposit PKR {deposit}",
    )
    return reservation


@transaction.atomic
def cancel_reservation(
    reservation: MotorcycleReservation,
    *,
    cash_bank_account: CashBankAccount | None = None,
    refund_date: date,
    reason: str,
    actor: User,
) -> MotorcycleReservation:
    """Cancel an active reservation, refund/reverse deposit, and release motorcycle."""
    if not reason.strip():
        raise BusinessRuleError("A reason is required to cancel a reservation.")

    res = MotorcycleReservation.objects.select_for_update().get(pk=reservation.pk)
    if res.status != MotorcycleReservation.Status.ACTIVE:
        raise BusinessRuleError(
            f"Reservation {res.reservation_number} cannot be cancelled (status: {res.status})."
        )

    mc = Motorcycle.objects.select_for_update().get(pk=res.motorcycle_id)
    refund_amt = money(res.deposit_remaining)

    refund_voucher = None
    if refund_amt > 0:
        advance_acct = get_system_account("CUSTOMER_ADVANCE")
        credit_acct = cash_bank_account.account if cash_bank_account else get_system_account("AR")
        v_type = Voucher.VoucherType.PAYMENT if cash_bank_account else Voucher.VoucherType.JOURNAL
        model_label = f"{mc.variant.model.brand.name} {mc.variant.model.name} {mc.variant.name} ({mc.variant.model_year})"
        refund_desc = f"Advance Booking Refund {res.reservation_number} | Customer: {res.customer.name} | Model: {model_label}"
        refund_voucher = create_and_post_voucher(
            voucher_type=v_type,
            voucher_date=refund_date,
            narration=f"{refund_desc}: {reason}",
            lines=[
                LedgerLineSpec(
                    account=advance_acct,
                    debit=refund_amt,
                    party_type="CUSTOMER",
                    party_id=res.customer_id,
                    description=f"Deposit refund {res.reservation_number}",
                ),
                LedgerLineSpec(
                    account=credit_acct,
                    credit=refund_amt,
                    party_type="CUSTOMER",
                    party_id=res.customer_id,
                    description=refund_desc,
                ),
            ],
            posted_by=actor,
            source_type="RESERVATION",
            source_id=res.id,
            posting_role=Voucher.PostingRole.REFUND,
        )

    res.status = MotorcycleReservation.Status.CANCELLED
    res.deposit_remaining = Decimal("0.00")
    res.cancelled_at = timezone.now()
    res.cancelled_by = actor
    res.cancel_reason = reason
    res.refund_voucher = refund_voucher
    res.save(
        update_fields=[
            "status",
            "deposit_remaining",
            "cancelled_at",
            "cancelled_by",
            "cancel_reason",
            "refund_voucher",
        ]
    )

    mc.status = Motorcycle.Status.IN_STOCK
    mc.save(update_fields=["status", "updated_at"])

    MotorcycleEvent.objects.create(
        motorcycle=mc,
        event_type=MotorcycleEvent.EventType.RESERVATION_CANCELLED,
        from_status=Motorcycle.Status.RESERVED,
        to_status=Motorcycle.Status.IN_STOCK,
        source_type="RESERVATION",
        source_id=res.id,
        voucher=refund_voucher,
        actor=actor,
        notes=f"Cancelled ({res.reservation_number}): {reason}",
    )
    return res
