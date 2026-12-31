"""Sales posting services: mixed invoices, Admin discounts, FIFO/specific-ID COGS & returns."""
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
from apps.core.exceptions import BusinessRuleError, DuplicatePostingError, PermissionDeniedRuleError
from apps.core.models import DocumentSequence, User
from apps.core.services import next_document_number
from apps.motorcycles.models import Motorcycle, MotorcycleEvent, MotorcycleReservation
from apps.settlements.models import DocumentAllocation, PartyPayment
from apps.settlements.services import (
    allocate_to_document,
    get_invoice_allocated_total,
    post_party_payment,
    refresh_invoice_payment_status,
)
from apps.spare_parts.models import FIFOLayer, SparePart, StockMovement
from apps.spare_parts.services import (
    PendingFIFOConsumption,
    deplete_fifo_layers,
    finalize_fifo_consumption,
    receive_into_fifo,
)

from .models import SalesInvoice, SalesInvoiceLine, SalesReturn, SalesReturnLine


@transaction.atomic
def post_sales_invoice(
    invoice: SalesInvoice,
    *,
    actor: User,
    cash_bank_account: CashBankAccount | None = None,
) -> SalesInvoice:
    """Post a sales invoice (motorcycles, spare parts, or both) atomically."""
    inv = SalesInvoice.objects.select_for_update(of=("self",)).select_related(
        "customer", "discount_approved_by"
    ).get(pk=invoice.pk)
    if inv.status != SalesInvoice.Status.DRAFT:
        raise DuplicatePostingError(f"Invoice {inv.invoice_number} is already {inv.status}.")

    lines = list(
        inv.lines.select_related("motorcycle", "spare_part", "reservation", "tax_code").all()
    )
    if not lines:
        raise BusinessRuleError("Cannot post an invoice with no lines.")

    # Compute totals from lines
    subtotal = Decimal("0.00")
    item_discount_total = Decimal("0.00")
    tax_total = Decimal("0.00")
    for ln in lines:
        subtotal += money(ln.qty * ln.unit_price)
        item_discount_total += money(ln.discount_amount)
        tax_total += money(ln.tax_amount)
    inv_discount = money(inv.invoice_discount_amount)
    nev_amt = money(inv.nev_amount)
    total_discount = item_discount_total + inv_discount
    grand_total = money(subtotal - total_discount + tax_total + nev_amt)

    if grand_total < 0:
        raise BusinessRuleError("Invoice grand total cannot be negative.")

    # Confirmed rule: discounts require Admin authorization
    if total_discount > 0:
        if inv.discount_approved_by_id is None:
            if actor.is_admin_role:
                inv.discount_approved_by = actor
                inv.discount_approved_at = timezone.now()
            else:
                raise PermissionDeniedRuleError(
                    "Discounts require Admin approval before posting this invoice."
                )
        elif not inv.discount_approved_by.is_admin_role:
            raise PermissionDeniedRuleError(
                f"Discount approver '{inv.discount_approved_by.username}' does not have Admin role."
            )

    # Lock spare parts deterministically to prevent deadlocks
    part_ids = sorted({ln.spare_part_id for ln in lines if ln.spare_part_id})
    list(SparePart.objects.select_for_update().filter(id__in=part_ids).order_by("id"))

    ar_acct = get_system_account("AR")
    mc_sales_acct = get_system_account("MC_SALES")
    sp_sales_acct = get_system_account("SP_SALES")
    svc_income_acct = get_system_account("SERVICE_INCOME")
    mc_cogs_acct = get_system_account("MC_COGS")
    sp_cogs_acct = get_system_account("SP_COGS")
    mc_inv_acct = get_system_account("MC_INVENTORY")
    sp_inv_acct = get_system_account("SP_INVENTORY")
    disc_acct = get_system_account("DISCOUNT_ALLOWED")
    default_tax_out = get_system_account("TAX_OUTPUT")

    voucher_lines: list[LedgerLineSpec] = []
    converted_reservations: list[MotorcycleReservation] = []
    sold_motorcycles: list[tuple[Motorcycle, str]] = []
    pending_consumptions: list[PendingFIFOConsumption] = []
    primary_sales_acct = None

    for ln in lines:
        gross = money(ln.qty * ln.unit_price)
        tax_amt = money(ln.tax_amount)
        # Tax is still calculated & printed on the invoice, but full amount posts to Sales
        # (never to separate 2300 Output Tax Payable / 2320 NEV Levy Payable ledgers).
        sales_credit = money(gross + tax_amt)

        if ln.line_type == SalesInvoiceLine.LineType.MOTORCYCLE:
            mc = Motorcycle.objects.select_for_update().get(pk=ln.motorcycle_id)
            prev_status = mc.status
            if mc.status == Motorcycle.Status.RESERVED:
                active_res = MotorcycleReservation.objects.select_for_update().filter(
                    motorcycle=mc, status=MotorcycleReservation.Status.ACTIVE
                ).first()
                if not active_res or active_res.customer_id != inv.customer_id:
                    raise BusinessRuleError(
                        f"Motorcycle {mc.internal_id} is reserved by another customer."
                    )
                ln.reservation = active_res
                converted_reservations.append(active_res)
            elif mc.status != Motorcycle.Status.IN_STOCK:
                raise BusinessRuleError(
                    f"Motorcycle {mc.internal_id} is not available for sale (status: {mc.status})."
                )

            net_sell = money(gross - money(ln.discount_amount))
            cogs = money(mc.acquisition_cost)
            mc.status = Motorcycle.Status.SOLD
            mc.sold_customer = inv.customer
            mc.sold_invoice_line = ln
            mc.sold_date = inv.invoice_date
            mc.selling_price = net_sell
            mc.save(
                update_fields=[
                    "status",
                    "sold_customer",
                    "sold_invoice_line",
                    "sold_date",
                    "selling_price",
                    "updated_at",
                ]
            )
            sold_motorcycles.append((mc, prev_status))

            ln.cogs_amount = cogs
            ln.line_total = money(net_sell + tax_amt)
            ln.save(update_fields=["reservation", "cogs_amount", "line_total"])

            primary_sales_acct = primary_sales_acct or mc_sales_acct
            voucher_lines.append(
                LedgerLineSpec(account=mc_sales_acct, credit=sales_credit, description=ln.description)
            )
            if cogs > 0:
                voucher_lines.append(
                    LedgerLineSpec(
                        account=mc_cogs_acct, debit=cogs, description=f"COGS {mc.internal_id}"
                    )
                )
                voucher_lines.append(
                    LedgerLineSpec(
                        account=mc_inv_acct, credit=cogs, description=f"Issue {mc.internal_id}"
                    )
                )

        elif ln.line_type == SalesInvoiceLine.LineType.SPARE_PART:
            pending = deplete_fifo_layers(
                spare_part=ln.spare_part,
                qty=ln.qty,
                movement_type=StockMovement.MovementType.SALE,
                source_type="SALES_INVOICE",
                source_id=inv.id,
                actor=actor,
                reason=f"Sold on {inv.invoice_number}",
            )
            pending_consumptions.append(pending)
            cogs = pending.total_cost
            ln.cogs_amount = cogs
            ln.line_total = money(gross - money(ln.discount_amount) + tax_amt)
            ln.save(update_fields=["cogs_amount", "line_total"])

            primary_sales_acct = primary_sales_acct or sp_sales_acct
            voucher_lines.append(
                LedgerLineSpec(account=sp_sales_acct, credit=sales_credit, description=ln.description)
            )
            if cogs > 0:
                voucher_lines.append(
                    LedgerLineSpec(
                        account=sp_cogs_acct,
                        debit=cogs,
                        description=f"FIFO COGS {ln.spare_part.item_code}",
                    )
                )
                voucher_lines.append(
                    LedgerLineSpec(
                        account=sp_inv_acct,
                        credit=cogs,
                        description=f"Issue {ln.spare_part.item_code}",
                    )
                )

        else:
            ln.line_total = money(gross - money(ln.discount_amount) + tax_amt)
            ln.save(update_fields=["line_total"])
            primary_sales_acct = primary_sales_acct or svc_income_acct
            voucher_lines.append(
                LedgerLineSpec(account=svc_income_acct, credit=sales_credit, description=ln.description)
            )

    if nev_amt > 0:
        nev_sales_acct = primary_sales_acct or mc_sales_acct
        voucher_lines.append(
            LedgerLineSpec(
                account=nev_sales_acct,
                credit=nev_amt,
                description=f"Sale (incl. NEV) on {inv.invoice_number}",
            )
        )

    if total_discount > 0:
        voucher_lines.append(
            LedgerLineSpec(
                account=disc_acct,
                debit=total_discount,
                description=f"Approved discount on {inv.invoice_number}",
            )
        )

    mc_models = [
        f"{ln.motorcycle.variant.model.brand.name} {ln.motorcycle.variant.model.name} {ln.motorcycle.variant.name} ({ln.motorcycle.variant.model_year})"
        for ln in lines
        if ln.line_type == SalesInvoiceLine.LineType.MOTORCYCLE and ln.motorcycle_id
    ]
    model_summary = ", ".join(mc_models)
    ar_desc = f"Receipt: {inv.invoice_number} | Customer: {inv.customer.name}"
    if model_summary:
        ar_desc += f" | Model: {model_summary}"

    voucher_lines.append(
        LedgerLineSpec(
            account=ar_acct,
            debit=grand_total,
            party_type="CUSTOMER",
            party_id=inv.customer_id,
            description=ar_desc,
        )
    )

    voucher = create_and_post_voucher(
        voucher_type=Voucher.VoucherType.SYSTEM,
        voucher_date=inv.invoice_date,
        narration=f"Sales Invoice {inv.invoice_number} - {inv.customer.name}",
        lines=voucher_lines,
        posted_by=actor,
        source_type="SALES_INVOICE",
        source_id=inv.id,
    )

    for pending in pending_consumptions:
        finalize_fifo_consumption(pending, voucher=voucher)

    for mc, prev_status in sold_motorcycles:
        MotorcycleEvent.objects.create(
            motorcycle=mc,
            event_type=MotorcycleEvent.EventType.SOLD,
            from_status=prev_status,
            to_status=Motorcycle.Status.SOLD,
            source_type="SALES_INVOICE",
            source_id=inv.id,
            voucher=voucher,
            actor=actor,
            notes=f"Sold to {inv.customer.name} on {inv.invoice_number} for PKR {mc.selling_price}",
        )

    inv.subtotal = subtotal
    inv.item_discount_total = item_discount_total
    inv.tax_total = tax_total
    inv.nev_amount = nev_amt
    inv.grand_total = grand_total
    inv.status = SalesInvoice.Status.POSTED
    inv.voucher = voucher
    inv.posted_by = actor
    inv.posted_at = timezone.now()
    inv.save(
        update_fields=[
            "subtotal",
            "item_discount_total",
            "tax_total",
            "nev_amount",
            "grand_total",
            "status",
            "voucher",
            "posted_by",
            "posted_at",
            "discount_approved_by",
            "discount_approved_at",
        ]
    )

    # Convert any matched reservations and apply refundable deposit -> AR
    advance_acct = get_system_account("CUSTOMER_ADVANCE")
    for res in converted_reservations:
        balance = money(inv.grand_total - get_invoice_allocated_total(inv.id))
        apply_amt = min(money(res.deposit_remaining), balance)
        alloc_voucher = None
        if apply_amt > 0:
            alloc_voucher = create_and_post_voucher(
                voucher_type=Voucher.VoucherType.SYSTEM,
                voucher_date=inv.invoice_date,
                narration=f"Apply deposit {res.reservation_number} to {inv.invoice_number}",
                lines=[
                    LedgerLineSpec(
                        account=advance_acct,
                        debit=apply_amt,
                        party_type="CUSTOMER",
                        party_id=inv.customer_id,
                        description=f"Deposit applied {res.reservation_number}",
                    ),
                    LedgerLineSpec(
                        account=ar_acct,
                        credit=apply_amt,
                        party_type="CUSTOMER",
                        party_id=inv.customer_id,
                        description=f"Settled by deposit {res.reservation_number}",
                    ),
                ],
                posted_by=actor,
                source_type="RESERVATION",
                source_id=res.id,
                posting_role=Voucher.PostingRole.ALLOCATION,
            )
            allocate_to_document(
                source_type=DocumentAllocation.SourceType.RESERVATION_DEPOSIT,
                source_id=res.id,
                target_type=DocumentAllocation.TargetType.SALES_INVOICE,
                target_id=inv.id,
                amount=apply_amt,
                allocated_date=inv.invoice_date,
                actor=actor,
                voucher=alloc_voucher,
            )
        res.deposit_remaining = money(res.deposit_remaining - apply_amt)
        res.status = MotorcycleReservation.Status.CONVERTED
        res.converted_invoice = inv
        res.save(update_fields=["deposit_remaining", "status", "converted_invoice"])

    # Auto-record receipt when CASH or BANK_TRANSFER sale specifies a cash/bank account
    if (
        inv.sale_type in (SalesInvoice.SaleType.CASH, SalesInvoice.SaleType.BANK_TRANSFER)
        and cash_bank_account is not None
    ):
        due_now = money(inv.grand_total - get_invoice_allocated_total(inv.id))
        if due_now > 0:
            is_bank = (
                inv.sale_type == SalesInvoice.SaleType.BANK_TRANSFER
                or cash_bank_account.kind == CashBankAccount.Kind.BANK
            )
            bank_label = cash_bank_account.bank_name or cash_bank_account.display_name
            if is_bank:
                pay_notes = (
                    f"Bank transfer | Customer: {inv.customer.name} | Receipt: {inv.invoice_number}"
                    + (f" | Model: {model_summary}" if model_summary else "")
                    + f" | Bank: {bank_label}"
                )
            else:
                pay_notes = (
                    f"Cash sale | Customer: {inv.customer.name} | Receipt: {inv.invoice_number}"
                    + (f" | Model: {model_summary}" if model_summary else "")
                )

            pay_no = next_document_number(DocumentSequence.DocType.PAY, doc_date=inv.invoice_date)
            pay = PartyPayment.objects.create(
                payment_number=pay_no,
                direction=PartyPayment.Direction.RECEIPT,
                party_type=PartyPayment.PartyType.CUSTOMER,
                party_id=inv.customer_id,
                cash_bank_account=cash_bank_account,
                payment_date=inv.invoice_date,
                payment_method=PartyPayment.PaymentMethod.BANK_TRANSFER
                if is_bank
                else PartyPayment.PaymentMethod.CASH,
                amount=due_now,
                reference_no=inv.invoice_number,
                notes=pay_notes,
                created_by=actor,
            )
            post_party_payment(pay, actor=actor)
            allocate_to_document(
                source_type=DocumentAllocation.SourceType.PAYMENT,
                source_id=pay.id,
                target_type=DocumentAllocation.TargetType.SALES_INVOICE,
                target_id=inv.id,
                amount=due_now,
                allocated_date=inv.invoice_date,
                actor=actor,
            )

    refresh_invoice_payment_status(inv.id)
    inv.refresh_from_db()
    return inv


@transaction.atomic
def post_sales_return(sales_return: SalesReturn, *, actor: User) -> SalesReturn:
    """Post a sales return / credit note: restores exact COGS & inventory (or loss if damaged)."""
    sr = SalesReturn.objects.select_for_update(of=("self",)).select_related("invoice", "customer").get(
        pk=sales_return.pk
    )
    if sr.status != SalesReturn.Status.DRAFT:
        raise DuplicatePostingError(f"Credit note {sr.credit_note_number} is already {sr.status}.")

    lines = list(sr.lines.select_related("invoice_line", "motorcycle", "spare_part").all())
    if not lines:
        raise BusinessRuleError("Cannot post a sales return with no lines.")

    ar_acct = get_system_account("AR")
    ret_mc_acct = get_system_account("SALES_RETURNS_MC")
    ret_sp_acct = get_system_account("SALES_RETURNS_SP")
    mc_cogs_acct = get_system_account("MC_COGS")
    sp_cogs_acct = get_system_account("SP_COGS")
    mc_inv_acct = get_system_account("MC_INVENTORY")
    sp_inv_acct = get_system_account("SP_INVENTORY")
    loss_acct = get_system_account("STOCK_LOSS_EXPENSE")
    tax_out_acct = get_system_account("TAX_OUTPUT")

    voucher_lines: list[LedgerLineSpec] = []
    pending_returns: list[tuple[SalesReturnLine, Decimal]] = []
    subtotal = Decimal("0.00")
    tax_total = Decimal("0.00")

    part_ids = sorted({ln.spare_part_id for ln in lines if ln.spare_part_id})
    list(SparePart.objects.select_for_update().filter(id__in=part_ids).order_by("id"))

    for ln in lines:
        net_amt = money(ln.line_total - ln.tax_amount)
        tax_amt = money(ln.tax_amount)
        subtotal += net_amt
        tax_total += tax_amt

        if ln.item_type == SalesReturnLine.ItemType.MOTORCYCLE:
            mc = Motorcycle.objects.select_for_update().get(pk=ln.motorcycle_id)
            if mc.status != Motorcycle.Status.SOLD:
                raise BusinessRuleError(
                    f"Motorcycle {mc.internal_id} is not SOLD (status: {mc.status})."
                )
            restored = money(ln.invoice_line.cogs_amount or mc.acquisition_cost)
            new_status = (
                Motorcycle.Status.IN_STOCK
                if ln.condition == SalesReturnLine.Condition.RESELLABLE
                else Motorcycle.Status.DAMAGED
            )
            mc.status = new_status
            mc.sold_customer = None
            mc.sold_invoice_line = None
            mc.sold_date = None
            mc.selling_price = None
            mc.save(
                update_fields=[
                    "status",
                    "sold_customer",
                    "sold_invoice_line",
                    "sold_date",
                    "selling_price",
                    "updated_at",
                ]
            )
            ln.restored_cost = restored
            ln.save(update_fields=["restored_cost"])

            voucher_lines.append(
                LedgerLineSpec(
                    account=ret_mc_acct,
                    debit=money(net_amt + tax_amt),
                    description=f"Return {mc.internal_id}",
                )
            )
            if restored > 0:
                debit_acct = mc_inv_acct if new_status == Motorcycle.Status.IN_STOCK else loss_acct
                voucher_lines.append(
                    LedgerLineSpec(account=debit_acct, debit=restored, description=f"Restore {mc.internal_id}")
                )
                voucher_lines.append(
                    LedgerLineSpec(account=mc_cogs_acct, credit=restored, description=f"COGS rev {mc.internal_id}")
                )

            MotorcycleEvent.objects.create(
                motorcycle=mc,
                event_type=MotorcycleEvent.EventType.RETURNED_TO_STOCK
                if new_status == Motorcycle.Status.IN_STOCK
                else MotorcycleEvent.EventType.MARKED_DAMAGED,
                from_status=Motorcycle.Status.SOLD,
                to_status=new_status,
                source_type="SALES_RETURN",
                source_id=sr.id,
                actor=actor,
                notes=sr.reason,
            )
        else:
            orig_line = ln.invoice_line
            unit_cogs = (
                (orig_line.cogs_amount / orig_line.qty) if orig_line.qty > 0 else Decimal("0.0000")
            )
            restored = money(ln.qty * unit_cogs)
            ln.restored_cost = restored
            ln.save(update_fields=["restored_cost"])

            voucher_lines.append(
                LedgerLineSpec(
                    account=ret_sp_acct,
                    debit=money(net_amt + tax_amt),
                    description=f"Return {ln.spare_part.item_code}",
                )
            )
            if ln.condition == SalesReturnLine.Condition.RESELLABLE:
                pending_returns.append((ln, unit_cogs))
                debit_acct = sp_inv_acct
            else:
                debit_acct = loss_acct

            if restored > 0:
                voucher_lines.append(
                    LedgerLineSpec(
                        account=debit_acct,
                        debit=restored,
                        description=f"Return stock {ln.spare_part.item_code}",
                    )
                )
                voucher_lines.append(
                    LedgerLineSpec(
                        account=sp_cogs_acct,
                        credit=restored,
                        description=f"COGS rev {ln.spare_part.item_code}",
                    )
                )

    total_amount = money(subtotal + tax_total)
    voucher_lines.append(
        LedgerLineSpec(
            account=ar_acct,
            credit=total_amount,
            party_type="CUSTOMER",
            party_id=sr.customer_id,
            description=f"Credit note {sr.credit_note_number}",
        )
    )

    voucher = create_and_post_voucher(
        voucher_type=Voucher.VoucherType.SYSTEM,
        voucher_date=sr.return_date,
        narration=f"Sales Return {sr.credit_note_number}: {sr.reason}",
        lines=voucher_lines,
        posted_by=actor,
        source_type="SALES_RETURN",
        source_id=sr.id,
    )
    for ln, unit_cogs in pending_returns:
        receive_into_fifo(
            spare_part=ln.spare_part,
            qty=ln.qty,
            unit_cost=unit_cogs,
            layer_source_type=FIFOLayer.SourceType.SALES_RETURN,
            movement_type=StockMovement.MovementType.SALES_RETURN,
            source_type="SALES_RETURN",
            source_id=sr.id,
            actor=actor,
            voucher=voucher,
            reason=f"Sales return {sr.credit_note_number}",
        )

    sr.subtotal = subtotal
    sr.tax_total = tax_total
    sr.total_amount = total_amount
    sr.status = SalesReturn.Status.POSTED
    sr.voucher = voucher
    sr.posted_by = actor
    sr.posted_at = timezone.now()
    sr.save(
        update_fields=["subtotal", "tax_total", "total_amount", "status", "voucher", "posted_by", "posted_at"]
    )

    # Auto-offset against original invoice if still unpaid
    inv_balance = money(sr.invoice.grand_total - get_invoice_allocated_total(sr.invoice_id))
    offset = min(total_amount, max(inv_balance, Decimal("0.00")))
    if offset > 0:
        allocate_to_document(
            source_type=DocumentAllocation.SourceType.SALES_RETURN,
            source_id=sr.id,
            target_type=DocumentAllocation.TargetType.SALES_INVOICE,
            target_id=sr.invoice_id,
            amount=offset,
            allocated_date=sr.return_date,
            actor=actor,
        )

    return sr
