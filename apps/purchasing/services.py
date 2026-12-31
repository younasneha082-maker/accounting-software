"""Purchasing services: separate GRN (GRNI), Supplier Bill matching, and Debit Notes."""
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.accounting.models import Voucher
from apps.accounting.services import (
    LedgerLineSpec,
    create_and_post_voucher,
    get_system_account,
    money,
)
from apps.core.exceptions import BusinessRuleError, DuplicatePostingError
from apps.core.models import DocumentSequence, User
from apps.core.services import next_document_number
from apps.motorcycles.models import Motorcycle, MotorcycleEvent
from apps.spare_parts.models import FIFOLayer, SparePart, StockMovement
from apps.spare_parts.services import (
    PendingFIFOConsumption,
    deplete_fifo_layers,
    finalize_fifo_consumption,
    receive_into_fifo,
)

from .models import (
    GoodsReceivedNote,
    GRNLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
    SupplierBill,
    SupplierBillLine,
)


def _refresh_po_status(po: PurchaseOrder) -> None:
    lines = list(po.lines.all())
    if not lines:
        return
    if all(ln.received_qty >= ln.ordered_qty for ln in lines):
        po.status = PurchaseOrder.Status.COMPLETED
    elif any(ln.received_qty > 0 for ln in lines):
        po.status = PurchaseOrder.Status.PARTIALLY_RECEIVED
    po.save(update_fields=["status", "updated_at"])


@transaction.atomic
def post_purchase_order_payment(
    po: PurchaseOrder,
    *,
    actor: User,
    cash_bank_account=None,
) -> Voucher | None:
    """Post double-entry advance payment when placing a PO via Cash or Bank Transfer.

    CREDIT POs post nothing at order placement (liability arises on GRN receipt).
    CASH / BANK_TRANSFER POs post:
      Dr Supplier Advances (party=SUPPLIER)   total_amount
      Cr Cash / Bank Account (party=SUPPLIER) total_amount
    """
    locked_po = PurchaseOrder.objects.select_for_update().get(pk=po.pk)
    if locked_po.payment_mode == PurchaseOrder.PaymentMode.CREDIT:
        return None
    if locked_po.voucher_id:
        raise DuplicatePostingError(f"Order {locked_po.po_number} payment is already posted.")
    if locked_po.total_amount <= 0:
        return None
    if cash_bank_account is None:
        raise BusinessRuleError("Please select a Cash or Bank account for this order payment.")

    expected_kind = "CASH" if locked_po.payment_mode == PurchaseOrder.PaymentMode.CASH else "BANK"
    if cash_bank_account.kind != expected_kind:
        raise BusinessRuleError(
            f"Selected account '{cash_bank_account.display_name}' does not match payment mode {locked_po.payment_mode}."
        )

    adv_acct = get_system_account("SUPPLIER_ADVANCE")
    amount = money(locked_po.total_amount)
    mode_label = (
        cash_bank_account.bank_name or cash_bank_account.display_name
        if expected_kind == "BANK"
        else cash_bank_account.display_name
    )

    voucher = create_and_post_voucher(
        voucher_type=Voucher.VoucherType.SYSTEM,
        voucher_date=locked_po.order_date,
        narration=f"Purchase Order {locked_po.po_number} payment to {locked_po.supplier.name} via {mode_label}",
        lines=[
            LedgerLineSpec(
                account=adv_acct,
                debit=amount,
                party_type="SUPPLIER",
                party_id=locked_po.supplier_id,
                description=f"Advance paid for {locked_po.po_number} ({mode_label})",
            ),
            LedgerLineSpec(
                account=cash_bank_account.account,
                credit=amount,
                party_type="SUPPLIER",
                party_id=locked_po.supplier_id,
                description=f"Order payment {locked_po.po_number} to {locked_po.supplier.name}",
            ),
        ],
        posted_by=actor,
        source_type="PURCHASE_ORDER",
        source_id=locked_po.id,
    )

    locked_po.cash_bank_account = cash_bank_account
    locked_po.voucher = voucher
    locked_po.save(update_fields=["cash_bank_account", "voucher", "updated_at"])
    po.cash_bank_account = cash_bank_account
    po.voucher = voucher
    return voucher


@transaction.atomic
def post_grn(
    grn: GoodsReceivedNote,
    *,
    actor: User,
    motorcycle_units_by_line: dict[int, list[dict]] | None = None,
) -> GoodsReceivedNote:
    """Post a Goods Received Note: updates stock and posts Dr Inventory / Cr GRNI.

    `motorcycle_units_by_line` maps `grn_line.id` -> list of dicts with keys:
      `color`, `chassis_number`, `engine_number`, optional `internal_id`,
      `warranty_provider`, `warranty_start_date`, `warranty_end_date`, `notes`.
    """
    locked_grn = GoodsReceivedNote.objects.select_for_update().get(pk=grn.pk)
    if locked_grn.status != GoodsReceivedNote.Status.DRAFT:
        raise DuplicatePostingError(f"GRN {locked_grn.grn_number} is already {locked_grn.status}.")

    grn_lines = list(
        locked_grn.lines.select_related("variant", "spare_part", "po_line").all()
    )
    if not grn_lines:
        raise BusinessRuleError("Cannot post a GRN with no lines.")

    units_map = motorcycle_units_by_line or {}
    mc_inv_acct = get_system_account("MC_INVENTORY")
    sp_inv_acct = get_system_account("SP_INVENTORY")
    grni_acct = get_system_account("GRNI")

    mc_total = Decimal("0.00")
    sp_total = Decimal("0.00")
    created_motorcycles: list[Motorcycle] = []
    pending_sp_receipts: list[tuple[GRNLine, SparePart, Decimal, Decimal]] = []

    # Deterministic spare part row locking
    part_ids = sorted({ln.spare_part_id for ln in grn_lines if ln.spare_part_id})
    list(SparePart.objects.select_for_update().filter(id__in=part_ids).order_by("id"))

    for ln in grn_lines:
        if ln.accepted_qty <= 0:
            continue

        if ln.item_type == GRNLine.ItemType.MOTORCYCLE_VARIANT:
            if ln.accepted_qty != int(ln.accepted_qty):
                raise BusinessRuleError("Motorcycle accepted quantity must be a whole number.")
            expected = int(ln.accepted_qty)
            unit_specs = units_map.get(ln.id, [])
            if len(unit_specs) != expected:
                raise BusinessRuleError(
                    f"GRN line #{ln.id} expects {expected} motorcycle unit(s), got {len(unit_specs)}."
                )
            unit_cost = money(ln.provisional_unit_cost)
            for spec in unit_specs:
                internal_id = spec.get("internal_id") or next_document_number(
                    DocumentSequence.DocType.MC
                )
                mc = Motorcycle.objects.create(
                    internal_id=internal_id,
                    variant=ln.variant,
                    color=spec["color"],
                    chassis_number=spec["chassis_number"],
                    engine_number=spec["engine_number"],
                    status=Motorcycle.Status.IN_STOCK,
                    supplier=locked_grn.supplier,
                    purchase_date=locked_grn.receipt_date,
                    grn_line=ln,
                    acquisition_cost=unit_cost,  # base cost only; freight/reg stay separate
                    warranty_provider=spec.get("warranty_provider", ""),
                    warranty_start_date=spec.get("warranty_start_date"),
                    warranty_end_date=spec.get("warranty_end_date"),
                    notes=spec.get("notes", ""),
                )
                created_motorcycles.append(mc)
                mc_total += unit_cost
        else:
            line_cost = money(ln.accepted_qty * ln.provisional_unit_cost)
            pending_sp_receipts.append((ln, ln.spare_part, ln.accepted_qty, ln.provisional_unit_cost))
            sp_total += line_cost

        if ln.po_line_id:
            po_line = ln.po_line
            po_line.received_qty = po_line.received_qty + ln.accepted_qty
            po_line.save(update_fields=["received_qty"])

    total_grni = mc_total + sp_total
    voucher = None
    if total_grni > 0:
        voucher = create_and_post_voucher(
            voucher_type=Voucher.VoucherType.SYSTEM,
            voucher_date=locked_grn.receipt_date,
            narration=f"Goods Received Note {locked_grn.grn_number} from {locked_grn.supplier.name}",
            lines=[
                LedgerLineSpec(
                    account=mc_inv_acct,
                    debit=mc_total,
                    description=f"Motorcycles received ({locked_grn.grn_number})",
                ),
                LedgerLineSpec(
                    account=sp_inv_acct,
                    debit=sp_total,
                    description=f"Spare parts received ({locked_grn.grn_number})",
                ),
                LedgerLineSpec(
                    account=grni_acct,
                    credit=total_grni,
                    party_type="SUPPLIER",
                    party_id=locked_grn.supplier_id,
                    description=f"Unbilled receipt ({locked_grn.grn_number})",
                ),
            ],
            posted_by=actor,
            source_type="GRN",
            source_id=locked_grn.id,
        )

    for ln, part, qty, uc in pending_sp_receipts:
        receive_into_fifo(
            spare_part=part,
            qty=qty,
            unit_cost=uc,
            layer_source_type=FIFOLayer.SourceType.GRN,
            movement_type=StockMovement.MovementType.PURCHASE_RECEIPT,
            source_type="GRN",
            source_id=locked_grn.id,
            actor=actor,
            voucher=voucher,
            reason=f"Received on {locked_grn.grn_number}",
        )

    for mc in created_motorcycles:
        MotorcycleEvent.objects.create(
            motorcycle=mc,
            event_type=MotorcycleEvent.EventType.RECEIVED,
            from_status="",
            to_status=Motorcycle.Status.IN_STOCK,
            source_type="GRN",
            source_id=locked_grn.id,
            voucher=voucher,
            actor=actor,
            notes=f"Received on {locked_grn.grn_number} (cost PKR {mc.acquisition_cost})",
        )

    if locked_grn.po_id:
        _refresh_po_status(locked_grn.po)

    locked_grn.status = GoodsReceivedNote.Status.POSTED
    locked_grn.voucher = voucher
    locked_grn.posted_by = actor
    locked_grn.posted_at = timezone.now()
    locked_grn.save(update_fields=["status", "voucher", "posted_by", "posted_at"])
    return locked_grn


def preview_fifo_po_allocation(
    *,
    supplier,
    item_type: str,
    qty: Decimal,
    variant=None,
    spare_part=None,
) -> dict:
    """Preview how `qty` received units will allocate oldest-order-first across open POs."""
    filters = {
        "po__supplier": supplier,
        "po__status__in": [
            PurchaseOrder.Status.APPROVED,
            PurchaseOrder.Status.PARTIALLY_RECEIVED,
        ],
        "item_type": item_type,
        "received_qty__lt": F("ordered_qty"),
    }
    if item_type == PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT:
        filters["variant"] = variant
    else:
        filters["spare_part"] = spare_part

    open_lines = list(
        PurchaseOrderLine.objects.select_related("po")
        .filter(**filters)
        .order_by("po__order_date", "po__id", "id")
    )

    remaining_needed = Decimal(qty)
    slices = []
    total_available = Decimal("0")
    total_amount = Decimal("0.00")

    for po_line in open_lines:
        avail = po_line.ordered_qty - po_line.received_qty
        total_available += avail
        if remaining_needed <= 0:
            continue
        take = min(avail, remaining_needed)
        line_amt = money(take * po_line.unit_price)
        slices.append(
            {
                "po_line_id": po_line.id,
                "po_number": po_line.po.po_number,
                "order_date": str(po_line.po.order_date),
                "qty": take,
                "unit_price": money(po_line.unit_price),
                "subtotal": line_amt,
                "line_remaining_after": avail - take,
            }
        )
        total_amount += line_amt
        remaining_needed -= take

    return {
        "slices": slices,
        "total_available": total_available,
        "shortage": max(Decimal("0"), remaining_needed),
        "total_qty": Decimal(qty) - max(Decimal("0"), remaining_needed),
        "total_amount": money(total_amount),
        "sufficient": remaining_needed <= 0,
    }


@transaction.atomic
def receive_against_open_orders(
    *,
    supplier,
    receipt_date,
    item_type: str,
    actor: User,
    variant=None,
    spare_part=None,
    qty: Decimal | None = None,
    motorcycle_units: list[dict] | None = None,
    delivery_note_ref: str = "",
    notes: str = "",
) -> tuple[GoodsReceivedNote, list[dict]]:
    """Receive bikes or spare parts FIFO across open Purchase Orders for a supplier.

    Automatically splits quantities and pulls each unit's exact price from the oldest
    open order line first, then posts ONE atomic GRN (Dr Inventory / Cr GRNI) to the
    supplier's ledger and updates every touched PO status (`PARTIALLY_RECEIVED`/`COMPLETED`).
    """
    if item_type == PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT:
        if variant is None:
            raise BusinessRuleError("Please select a motorcycle model/variant.")
        unit_list = motorcycle_units or []
        if not unit_list:
            raise BusinessRuleError("Please enter details for at least one motorcycle.")
        rec_qty = Decimal(len(unit_list))
        # Validate no intra-batch duplicates
        seen_ch, seen_en = set(), set()
        for idx, spec in enumerate(unit_list, start=1):
            ch = spec.get("chassis_number", "").strip().upper()
            en = spec.get("engine_number", "").strip().upper()
            col = spec.get("color", "").strip()
            if not ch or not en or not col:
                raise BusinessRuleError(
                    f"Bike #{idx}: Color, Chassis Number, and Engine Number are required."
                )
            if ch in seen_ch:
                raise BusinessRuleError(f"Duplicate chassis number in receiving list: {ch}")
            if en in seen_en:
                raise BusinessRuleError(f"Duplicate engine number in receiving list: {en}")
            seen_ch.add(ch)
            seen_en.add(en)
            spec["chassis_number"] = ch
            spec["engine_number"] = en
            spec["color"] = col
    else:
        if spare_part is None:
            raise BusinessRuleError("Please select a spare part.")
        rec_qty = Decimal(qty or "0")
        if rec_qty <= 0:
            raise BusinessRuleError("Received quantity must be greater than zero.")
        unit_list = []

    # Lock open PO lines in strict FIFO order (oldest order first)
    lock_filters = {
        "po__supplier": supplier,
        "po__status__in": [
            PurchaseOrder.Status.APPROVED,
            PurchaseOrder.Status.PARTIALLY_RECEIVED,
        ],
        "item_type": item_type,
    }
    if item_type == PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT:
        lock_filters["variant"] = variant
    else:
        lock_filters["spare_part"] = spare_part

    open_lines = list(
        PurchaseOrderLine.objects.select_for_update(of=("self",))
        .select_related("po")
        .filter(**lock_filters)
        .order_by("po__order_date", "po__id", "id")
    )

    # Filter to lines with remaining qty > 0
    open_lines = [ln for ln in open_lines if (ln.ordered_qty - ln.received_qty) > 0]
    total_open = sum((ln.ordered_qty - ln.received_qty for ln in open_lines), Decimal("0"))
    if total_open < rec_qty:
        item_name = str(variant) if variant else str(spare_part)
        raise BusinessRuleError(
            f"Only {total_open} open unit(s) of {item_name} remain across open orders for "
            f"{supplier.name}; cannot receive {rec_qty}."
        )

    grn = GoodsReceivedNote.objects.create(
        grn_number=next_document_number(DocumentSequence.DocType.GRN, doc_date=receipt_date),
        supplier=supplier,
        receipt_date=receipt_date,
        delivery_note_ref=delivery_note_ref,
        notes=notes,
        received_by=actor,
    )

    remaining = rec_qty
    cursor = 0
    units_by_grn_line: dict[int, list[dict]] = {}
    allocation_summary: list[dict] = []
    touched_pos: dict[int, PurchaseOrder] = {}

    for po_line in open_lines:
        if remaining <= 0:
            break
        avail = po_line.ordered_qty - po_line.received_qty
        take = min(avail, remaining)
        grn_line = GRNLine.objects.create(
            grn=grn,
            po_line=po_line,
            item_type=item_type,
            variant=variant if item_type == GRNLine.ItemType.MOTORCYCLE_VARIANT else None,
            spare_part=spare_part if item_type == GRNLine.ItemType.SPARE_PART else None,
            received_qty=take,
            accepted_qty=take,
            provisional_unit_cost=po_line.unit_price,
        )
        if item_type == GRNLine.ItemType.MOTORCYCLE_VARIANT:
            slice_count = int(take)
            units_by_grn_line[grn_line.id] = unit_list[cursor : cursor + slice_count]
            cursor += slice_count

        allocation_summary.append(
            {
                "po_number": po_line.po.po_number,
                "order_date": po_line.po.order_date,
                "qty": take,
                "unit_price": money(po_line.unit_price),
                "subtotal": money(take * po_line.unit_price),
            }
        )
        touched_pos[po_line.po_id] = po_line.po
        remaining -= take

    # Store clear FIFO breakdown on GRN notes for permanent auditability
    breakdown_text = "; ".join(
        f"{a['po_number']}: {a['qty']} @ PKR {a['unit_price']:,.2f}"
        for a in allocation_summary
    )
    grn.notes = f"{notes} | FIFO PO Allocation: {breakdown_text}".strip(" |")
    grn.save(update_fields=["notes"])

    grn = post_grn(
        grn,
        actor=actor,
        motorcycle_units_by_line=units_by_grn_line if units_by_grn_line else None,
    )

    # Refresh all touched Purchase Orders (in case multiple POs were consumed in one receipt!)
    for po in touched_pos.values():
        _refresh_po_status(po)

    return grn, allocation_summary


@transaction.atomic
def post_supplier_bill(bill: SupplierBill, *, actor: User) -> SupplierBill:
    """Post a separate Supplier Bill: clears GRNI, posts separate expenses, PPV, Tax & AP."""
    locked_bill = SupplierBill.objects.select_for_update().get(pk=bill.pk)
    if locked_bill.status != SupplierBill.Status.DRAFT:
        raise DuplicatePostingError(f"Bill {locked_bill.bill_number} is already {locked_bill.status}.")

    lines = list(
        locked_bill.lines.select_related("grn_line", "expense_account", "tax_code").all()
    )
    if not lines:
        raise BusinessRuleError("Cannot post a supplier bill with no lines.")

    grni_acct = get_system_account("GRNI")
    ppv_acct = get_system_account("PURCHASE_PRICE_VARIANCE")
    ap_acct = get_system_account("AP")
    default_tax_in = get_system_account("TAX_INPUT")

    voucher_lines: list[LedgerLineSpec] = []
    pending_consumptions: list[PendingFIFOConsumption] = []
    subtotal = Decimal("0.00")
    tax_total = Decimal("0.00")

    for ln in lines:
        net_amount = money(ln.line_total - ln.tax_amount)
        tax_amt = money(ln.tax_amount)
        subtotal += net_amount
        tax_total += tax_amt

        if ln.line_type in (
            SupplierBillLine.LineType.MOTORCYCLE_GRN,
            SupplierBillLine.LineType.SPARE_PART_GRN,
        ):
            grn_line = GRNLine.objects.select_for_update().get(pk=ln.grn_line_id)
            if ln.qty > grn_line.unbilled_qty:
                raise BusinessRuleError(
                    f"Bill qty ({ln.qty}) exceeds unbilled GRN qty ({grn_line.unbilled_qty}) "
                    f"on GRN line #{grn_line.id}."
                )
            grni_clear = money(ln.qty * grn_line.provisional_unit_cost)
            voucher_lines.append(
                LedgerLineSpec(
                    account=grni_acct,
                    debit=grni_clear,
                    party_type="SUPPLIER",
                    party_id=locked_bill.supplier_id,
                    description=f"Clear GRNI: {ln.description}",
                )
            )
            variance = money(net_amount - grni_clear)
            if variance > 0:
                voucher_lines.append(
                    LedgerLineSpec(
                        account=ppv_acct,
                        debit=variance,
                        description=f"Price variance (+): {ln.description}",
                    )
                )
            elif variance < 0:
                voucher_lines.append(
                    LedgerLineSpec(
                        account=ppv_acct,
                        credit=-variance,
                        description=f"Price variance (-): {ln.description}",
                    )
                )
            grn_line.billed_qty = grn_line.billed_qty + ln.qty
            grn_line.save(update_fields=["billed_qty"])
        else:
            # Freight / Delivery / Registration / Other expense — NEVER capitalized into motorcycle cost
            voucher_lines.append(
                LedgerLineSpec(
                    account=ln.expense_account,
                    debit=net_amount,
                    description=f"{ln.line_type}: {ln.description}",
                )
            )

        if tax_amt > 0:
            tax_acct = (ln.tax_code.input_account if ln.tax_code and ln.tax_code.input_account_id else default_tax_in)
            voucher_lines.append(
                LedgerLineSpec(
                    account=tax_acct,
                    debit=tax_amt,
                    tax_code=ln.tax_code,
                    description=f"Input tax: {ln.description}",
                )
            )

    grand_total = money(subtotal + tax_total)
    voucher_lines.append(
        LedgerLineSpec(
            account=ap_acct,
            credit=grand_total,
            party_type="SUPPLIER",
            party_id=locked_bill.supplier_id,
            description=f"Supplier bill {locked_bill.supplier_invoice_no}",
        )
    )

    voucher = create_and_post_voucher(
        voucher_type=Voucher.VoucherType.SYSTEM,
        voucher_date=locked_bill.bill_date,
        narration=f"Supplier Bill {locked_bill.bill_number} (Inv: {locked_bill.supplier_invoice_no})",
        lines=voucher_lines,
        posted_by=actor,
        source_type="SUPPLIER_BILL",
        source_id=locked_bill.id,
    )

    locked_bill.subtotal = subtotal
    locked_bill.tax_total = tax_total
    locked_bill.grand_total = grand_total
    locked_bill.status = SupplierBill.Status.POSTED
    locked_bill.voucher = voucher
    locked_bill.posted_by = actor
    locked_bill.posted_at = timezone.now()
    locked_bill.save(
        update_fields=[
            "subtotal",
            "tax_total",
            "grand_total",
            "status",
            "voucher",
            "posted_by",
            "posted_at",
        ]
    )
    return locked_bill


@transaction.atomic
def post_purchase_return(purchase_return: PurchaseReturn, *, actor: User) -> PurchaseReturn:
    """Post a supplier debit note: removes inventory and debits AP (or GRNI if unbilled)."""
    pr = PurchaseReturn.objects.select_for_update().get(pk=purchase_return.pk)
    if pr.status != PurchaseReturn.Status.DRAFT:
        raise DuplicatePostingError(f"Debit note {pr.debit_note_number} is already {pr.status}.")

    lines = list(pr.lines.select_related("motorcycle", "spare_part", "tax_code").all())
    if not lines:
        raise BusinessRuleError("Cannot post a purchase return with no lines.")

    offset_acct = get_system_account("AP" if pr.bill_id else "GRNI")
    mc_inv_acct = get_system_account("MC_INVENTORY")
    sp_inv_acct = get_system_account("SP_INVENTORY")
    ppv_acct = get_system_account("PURCHASE_PRICE_VARIANCE")
    default_tax_in = get_system_account("TAX_INPUT")

    voucher_lines: list[LedgerLineSpec] = []
    pending_consumptions: list[PendingFIFOConsumption] = []
    subtotal = Decimal("0.00")
    tax_total = Decimal("0.00")

    part_ids = sorted({ln.spare_part_id for ln in lines if ln.spare_part_id})
    list(SparePart.objects.select_for_update().filter(id__in=part_ids).order_by("id"))

    for ln in lines:
        net_amt = money(ln.line_total - ln.tax_amount)
        tax_amt = money(ln.tax_amount)
        subtotal += net_amt
        tax_total += tax_amt

        if ln.item_type == PurchaseReturnLine.ItemType.MOTORCYCLE:
            mc = Motorcycle.objects.select_for_update().get(pk=ln.motorcycle_id)
            if mc.status not in (Motorcycle.Status.IN_STOCK, Motorcycle.Status.RETURNED):
                raise BusinessRuleError(
                    f"Motorcycle {mc.internal_id} cannot be returned to supplier (status: {mc.status})."
                )
            prev_status = mc.status
            mc.status = Motorcycle.Status.RETURNED
            mc.save(update_fields=["status", "updated_at"])
            inv_cost = money(mc.acquisition_cost)
            voucher_lines.append(
                LedgerLineSpec(
                    account=mc_inv_acct,
                    credit=inv_cost,
                    description=f"Purchase return {mc.internal_id}",
                )
            )
            diff = money(net_amt - inv_cost)
            if diff > 0:
                voucher_lines.append(LedgerLineSpec(account=ppv_acct, credit=diff, description="Return price diff"))
            elif diff < 0:
                voucher_lines.append(LedgerLineSpec(account=ppv_acct, debit=-diff, description="Return price diff"))
            MotorcycleEvent.objects.create(
                motorcycle=mc,
                event_type=MotorcycleEvent.EventType.PURCHASE_RETURNED,
                from_status=prev_status,
                to_status=Motorcycle.Status.RETURNED,
                source_type="PURCHASE_RETURN",
                source_id=pr.id,
                actor=actor,
                notes=pr.reason,
            )
        else:
            pending = deplete_fifo_layers(
                spare_part=ln.spare_part,
                qty=ln.qty,
                movement_type=StockMovement.MovementType.PURCHASE_RETURN,
                source_type="PURCHASE_RETURN",
                source_id=pr.id,
                actor=actor,
                reason=pr.reason,
            )
            pending_consumptions.append(pending)
            inv_cost = pending.total_cost
            voucher_lines.append(
                LedgerLineSpec(
                    account=sp_inv_acct,
                    credit=inv_cost,
                    description=f"Purchase return {ln.spare_part.item_code}",
                )
            )
            diff = money(net_amt - inv_cost)
            if diff > 0:
                voucher_lines.append(LedgerLineSpec(account=ppv_acct, credit=diff, description="Return price diff"))
            elif diff < 0:
                voucher_lines.append(LedgerLineSpec(account=ppv_acct, debit=-diff, description="Return price diff"))

        if tax_amt > 0:
            tax_acct = (ln.tax_code.input_account if ln.tax_code and ln.tax_code.input_account_id else default_tax_in)
            voucher_lines.append(
                LedgerLineSpec(account=tax_acct, credit=tax_amt, tax_code=ln.tax_code, description="Input tax reversal")
            )

    total_amount = money(subtotal + tax_total)
    voucher_lines.append(
        LedgerLineSpec(
            account=offset_acct,
            debit=total_amount,
            party_type="SUPPLIER",
            party_id=pr.supplier_id,
            description=f"Debit note {pr.debit_note_number}",
        )
    )

    voucher = create_and_post_voucher(
        voucher_type=Voucher.VoucherType.SYSTEM,
        voucher_date=pr.return_date,
        narration=f"Purchase Return {pr.debit_note_number}: {pr.reason}",
        lines=voucher_lines,
        posted_by=actor,
        source_type="PURCHASE_RETURN",
        source_id=pr.id,
    )
    for pending in pending_consumptions:
        finalize_fifo_consumption(pending, voucher=voucher)

    pr.subtotal = subtotal
    pr.tax_total = tax_total
    pr.total_amount = total_amount
    pr.status = PurchaseReturn.Status.POSTED
    pr.voucher = voucher
    pr.posted_by = actor
    pr.posted_at = timezone.now()
    pr.save(
        update_fields=["subtotal", "tax_total", "total_amount", "status", "voucher", "posted_by", "posted_at"]
    )
    return pr
