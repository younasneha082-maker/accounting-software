"""Settlement services: customer receipts, supplier payments, allocations & status updates."""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.accounting.models import Voucher
from apps.accounting.services import (
    LedgerLineSpec,
    create_and_post_voucher,
    get_system_account,
    money,
)
from apps.core.exceptions import BusinessRuleError, DuplicatePostingError
from apps.core.models import User
from apps.purchasing.models import SupplierBill
from apps.sales.models import SalesInvoice

from .models import DocumentAllocation, PartyPayment


def get_invoice_allocated_total(invoice_id: int) -> Decimal:
    total = DocumentAllocation.objects.filter(
        target_type=DocumentAllocation.TargetType.SALES_INVOICE, target_id=invoice_id
    ).aggregate(s=Sum("allocated_amount"))["s"]
    return money(total or Decimal("0.00"))


def get_bill_allocated_total(bill_id: int) -> Decimal:
    total = DocumentAllocation.objects.filter(
        target_type=DocumentAllocation.TargetType.SUPPLIER_BILL, target_id=bill_id
    ).aggregate(s=Sum("allocated_amount"))["s"]
    return money(total or Decimal("0.00"))


def refresh_invoice_payment_status(invoice_id: int) -> SalesInvoice:
    inv = SalesInvoice.objects.select_for_update().get(pk=invoice_id)
    allocated = get_invoice_allocated_total(invoice_id)
    if allocated <= 0:
        status = SalesInvoice.PaymentStatus.UNPAID
    elif allocated < inv.grand_total:
        status = SalesInvoice.PaymentStatus.PARTIAL
    else:
        status = SalesInvoice.PaymentStatus.PAID
    if inv.payment_status != status:
        inv.payment_status = status
        inv.save(update_fields=["payment_status"])
    return inv


def refresh_bill_payment_status(bill_id: int) -> SupplierBill:
    bill = SupplierBill.objects.select_for_update().get(pk=bill_id)
    allocated = get_bill_allocated_total(bill_id)
    if allocated <= 0:
        status = SupplierBill.PaymentStatus.UNPAID
    elif allocated < bill.grand_total:
        status = SupplierBill.PaymentStatus.PARTIAL
    else:
        status = SupplierBill.PaymentStatus.PAID
    if bill.payment_status != status:
        bill.payment_status = status
        bill.save(update_fields=["payment_status"])
    return bill


@transaction.atomic
def post_party_payment(payment: PartyPayment, *, actor: User) -> PartyPayment:
    """Post a customer receipt, supplier payment, or refund to Cash/Bank & AR/AP."""
    pay = PartyPayment.objects.select_for_update(of=("self",)).select_related("cash_bank_account__account").get(
        pk=payment.pk
    )
    if pay.status != PartyPayment.Status.DRAFT:
        raise DuplicatePostingError(f"Payment {pay.payment_number} is already {pay.status}.")

    amt = money(pay.amount)
    cash_acct = pay.cash_bank_account.account
    ar_acct = get_system_account("AR")
    ap_acct = get_system_account("AP")

    if pay.direction == PartyPayment.Direction.RECEIPT:
        v_type = Voucher.VoucherType.RECEIPT
        desc = pay.notes or f"Receipt {pay.payment_number}"
        lines = [
            LedgerLineSpec(
                account=cash_acct,
                debit=amt,
                party_type=pay.party_type,
                party_id=pay.party_id,
                description=desc,
            ),
            LedgerLineSpec(
                account=ar_acct,
                credit=amt,
                party_type="CUSTOMER",
                party_id=pay.party_id,
                description=desc,
            ),
        ]
    elif pay.direction == PartyPayment.Direction.PAYMENT:
        v_type = Voucher.VoucherType.PAYMENT
        desc = pay.notes or f"Payment {pay.payment_number}"
        lines = [
            LedgerLineSpec(
                account=ap_acct,
                debit=amt,
                party_type="SUPPLIER",
                party_id=pay.party_id,
                description=desc,
            ),
            LedgerLineSpec(
                account=cash_acct,
                credit=amt,
                party_type=pay.party_type,
                party_id=pay.party_id,
                description=desc,
            ),
        ]
    elif pay.direction == PartyPayment.Direction.REFUND_OUT:
        v_type = Voucher.VoucherType.PAYMENT
        desc = pay.notes or f"Refund {pay.payment_number}"
        lines = [
            LedgerLineSpec(
                account=ar_acct,
                debit=amt,
                party_type="CUSTOMER",
                party_id=pay.party_id,
                description=desc,
            ),
            LedgerLineSpec(
                account=cash_acct,
                credit=amt,
                party_type=pay.party_type,
                party_id=pay.party_id,
                description=desc,
            ),
        ]
    else:  # REFUND_IN
        v_type = Voucher.VoucherType.RECEIPT
        desc = pay.notes or f"Supplier refund {pay.payment_number}"
        lines = [
            LedgerLineSpec(
                account=cash_acct,
                debit=amt,
                party_type=pay.party_type,
                party_id=pay.party_id,
                description=desc,
            ),
            LedgerLineSpec(
                account=ap_acct,
                credit=amt,
                party_type="SUPPLIER",
                party_id=pay.party_id,
                description=desc,
            ),
        ]

    voucher = create_and_post_voucher(
        voucher_type=v_type,
        voucher_date=pay.payment_date,
        narration=pay.notes or f"{pay.direction} {pay.payment_number}",
        lines=lines,
        posted_by=actor,
        source_type="PAYMENT",
        source_id=pay.id,
    )

    pay.status = PartyPayment.Status.POSTED
    pay.voucher = voucher
    pay.posted_by = actor
    pay.posted_at = timezone.now()
    pay.save(update_fields=["status", "voucher", "posted_by", "posted_at"])
    return pay


@transaction.atomic
def allocate_to_document(
    *,
    source_type: str,
    source_id: int,
    target_type: str,
    target_id: int,
    amount: Decimal,
    allocated_date: date,
    actor: User,
    voucher: Voucher | None = None,
) -> DocumentAllocation:
    """Create a validated allocation and update the target invoice/bill payment_status."""
    amt = money(amount)
    if amt <= 0:
        raise BusinessRuleError("Allocation amount must be greater than zero.")

    if target_type == DocumentAllocation.TargetType.SALES_INVOICE:
        inv = SalesInvoice.objects.select_for_update().get(pk=target_id)
        remaining = money(inv.grand_total - get_invoice_allocated_total(inv.id))
        if amt > remaining:
            raise BusinessRuleError(
                f"Allocation ({amt}) exceeds invoice {inv.invoice_number} balance ({remaining})."
            )
    elif target_type == DocumentAllocation.TargetType.SUPPLIER_BILL:
        bill = SupplierBill.objects.select_for_update().get(pk=target_id)
        remaining = money(bill.grand_total - get_bill_allocated_total(bill.id))
        if amt > remaining:
            raise BusinessRuleError(
                f"Allocation ({amt}) exceeds bill {bill.bill_number} balance ({remaining})."
            )

    if source_type == DocumentAllocation.SourceType.PAYMENT:
        pay = PartyPayment.objects.select_for_update().get(pk=source_id)
        if pay.status != PartyPayment.Status.POSTED:
            raise BusinessRuleError("Only POSTED payments/receipts can be allocated.")
        used = money(
            DocumentAllocation.objects.filter(
                source_type=source_type, source_id=source_id
            ).aggregate(s=Sum("allocated_amount"))["s"]
            or Decimal("0.00")
        )
        if amt > money(pay.amount - used):
            raise BusinessRuleError(
                f"Allocation ({amt}) exceeds unallocated amount on {pay.payment_number}."
            )

    alloc = DocumentAllocation.objects.create(
        source_type=source_type,
        source_id=source_id,
        target_type=target_type,
        target_id=target_id,
        allocated_amount=amt,
        allocated_date=allocated_date,
        voucher=voucher,
        created_by=actor,
    )

    if target_type == DocumentAllocation.TargetType.SALES_INVOICE:
        refresh_invoice_payment_status(target_id)
    elif target_type == DocumentAllocation.TargetType.SUPPLIER_BILL:
        refresh_bill_payment_status(target_id)

    return alloc
