"""Spare parts FIFO inventory engine with row-level locking and no negative stock."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from apps.accounting.models import Voucher
from apps.accounting.services import (
    LedgerLineSpec,
    create_and_post_voucher,
    get_system_account,
    money,
)
from apps.core.exceptions import BusinessRuleError, DuplicatePostingError, InsufficientStockError
from apps.core.models import User

from .models import (
    FIFOConsumption,
    FIFOLayer,
    SparePart,
    StockAdjustment,
    StockAdjustmentLine,
    StockMovement,
)

FOUR_DP = Decimal("0.0001")
THREE_DP = Decimal("0.001")


def _cost4(val: Decimal) -> Decimal:
    return Decimal(val).quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def _qty3(val: Decimal) -> Decimal:
    return Decimal(val).quantize(THREE_DP, rounding=ROUND_HALF_UP)


@dataclass
class PendingFIFOConsumption:
    """Depleted FIFO layers waiting to be written as immutable StockMovement + FIFOConsumption."""

    part: SparePart
    qty: Decimal
    unit_cost: Decimal
    total_cost: Decimal
    balance_after_qty: Decimal
    movement_type: str
    source_type: str
    source_id: int
    actor: User
    reason: str
    plan: list[tuple[FIFOLayer, Decimal, Decimal]]


def deplete_fifo_layers(
    *,
    spare_part: SparePart,
    qty: Decimal,
    movement_type: str,
    source_type: str,
    source_id: int,
    actor: User,
    reason: str = "",
) -> PendingFIFOConsumption:
    """Lock & deplete oldest FIFO layers without writing StockMovement yet.

    Call `finalize_fifo_consumption(pending, voucher=voucher)` after posting the GL voucher
    so `stock_movements` remains strictly append-only (never UPDATED).
    """
    q_requested = _qty3(qty)
    if q_requested <= 0:
        raise BusinessRuleError("Issued quantity must be positive.")

    part = SparePart.objects.select_for_update().get(pk=spare_part.pk)
    available = _qty3(part.quantity_on_hand - part.quantity_reserved)
    if available < q_requested:
        raise InsufficientStockError(
            f"Insufficient stock for {part.item_code} ({part.name}): "
            f"available {available}, requested {q_requested}."
        )

    open_layers = list(
        FIFOLayer.objects.select_for_update()
        .filter(spare_part=part, remaining_qty__gt=0)
        .order_by("received_at", "id")
    )

    remaining_to_issue = q_requested
    plan: list[tuple[FIFOLayer, Decimal, Decimal]] = []
    total_cost = Decimal("0.00")

    for layer in open_layers:
        if remaining_to_issue <= 0:
            break
        take = min(layer.remaining_qty, remaining_to_issue)
        line_cost = money(take * layer.unit_cost)
        layer.remaining_qty = _qty3(layer.remaining_qty - take)
        layer.save(update_fields=["remaining_qty"])
        plan.append((layer, take, line_cost))
        total_cost += line_cost
        remaining_to_issue = _qty3(remaining_to_issue - take)

    if remaining_to_issue > 0:
        raise InsufficientStockError(
            f"FIFO layers inconsistent for {part.item_code}: short by {remaining_to_issue}."
        )

    new_balance = _qty3(part.quantity_on_hand - q_requested)
    part.quantity_on_hand = new_balance
    part.save(update_fields=["quantity_on_hand", "updated_at"])

    effective_unit_cost = _cost4(total_cost / q_requested) if q_requested > 0 else Decimal("0.0000")
    return PendingFIFOConsumption(
        part=part,
        qty=q_requested,
        unit_cost=effective_unit_cost,
        total_cost=total_cost,
        balance_after_qty=new_balance,
        movement_type=movement_type,
        source_type=source_type,
        source_id=source_id,
        actor=actor,
        reason=reason,
        plan=plan,
    )


def finalize_fifo_consumption(
    pending: PendingFIFOConsumption,
    *,
    voucher: Voucher | None = None,
) -> StockMovement:
    """Insert immutable StockMovement and FIFOConsumption rows with final voucher link."""
    movement = StockMovement.objects.create(
        spare_part=pending.part,
        movement_type=pending.movement_type,
        qty_change=-pending.qty,
        unit_cost=pending.unit_cost,
        total_cost=pending.total_cost,
        balance_after_qty=pending.balance_after_qty,
        source_type=pending.source_type,
        source_id=pending.source_id,
        voucher=voucher,
        actor=pending.actor,
        reason=pending.reason,
    )
    FIFOConsumption.objects.bulk_create(
        [
            FIFOConsumption(
                stock_movement=movement,
                fifo_layer=layer,
                qty_consumed=take,
                unit_cost=layer.unit_cost,
                cost_consumed=cost,
            )
            for layer, take, cost in pending.plan
        ]
    )
    return movement


@transaction.atomic
def receive_into_fifo(
    *,
    spare_part: SparePart,
    qty: Decimal,
    unit_cost: Decimal,
    layer_source_type: str,
    movement_type: str,
    source_type: str,
    source_id: int,
    actor: User,
    received_at: datetime | None = None,
    voucher: Voucher | None = None,
    reason: str = "",
) -> tuple[FIFOLayer, StockMovement]:
    """Add stock to a spare part, creating a new FIFO layer and immutable stock movement."""
    q = _qty3(qty)
    uc = _cost4(unit_cost)
    if q <= 0:
        raise BusinessRuleError("Received quantity must be positive.")
    if uc < 0:
        raise BusinessRuleError("Unit cost cannot be negative.")

    part = SparePart.objects.select_for_update().get(pk=spare_part.pk)
    ts = received_at or timezone.now()

    layer = FIFOLayer.objects.create(
        spare_part=part,
        source_type=layer_source_type,
        source_id=source_id,
        received_at=ts,
        unit_cost=uc,
        original_qty=q,
        remaining_qty=q,
    )

    new_balance = _qty3(part.quantity_on_hand + q)
    part.quantity_on_hand = new_balance
    part.save(update_fields=["quantity_on_hand", "updated_at"])

    total_cost = money(q * uc)
    movement = StockMovement.objects.create(
        spare_part=part,
        movement_type=movement_type,
        qty_change=q,
        unit_cost=uc,
        total_cost=total_cost,
        balance_after_qty=new_balance,
        source_type=source_type,
        source_id=source_id,
        voucher=voucher,
        actor=actor,
        reason=reason,
    )
    return layer, movement


@transaction.atomic
def consume_fifo(
    *,
    spare_part: SparePart,
    qty: Decimal,
    movement_type: str,
    source_type: str,
    source_id: int,
    actor: User,
    voucher: Voucher | None = None,
    reason: str = "",
) -> tuple[StockMovement, Decimal]:
    """Deplete oldest FIFO layers atomically and write immutable movement records."""
    pending = deplete_fifo_layers(
        spare_part=spare_part,
        qty=qty,
        movement_type=movement_type,
        source_type=source_type,
        source_id=source_id,
        actor=actor,
        reason=reason,
    )
    movement = finalize_fifo_consumption(pending, voucher=voucher)
    return movement, pending.total_cost


@transaction.atomic
def post_stock_adjustment(
    adjustment: StockAdjustment,
    *,
    actor: User,
) -> StockAdjustment:
    """Post an approved stock adjustment (damaged, lost, miscounted, found) with GL entries."""
    adj = StockAdjustment.objects.select_for_update().get(pk=adjustment.pk)
    if adj.status == StockAdjustment.Status.POSTED:
        raise DuplicatePostingError(f"Adjustment {adj.adjustment_number} is already posted.")
    if not adj.lines.exists():
        raise BusinessRuleError("Stock adjustment has no lines.")

    loss_acct = get_system_account("STOCK_LOSS_EXPENSE")
    gain_acct = get_system_account("STOCK_GAIN_ADJUSTMENT")
    sp_inv_acct = get_system_account("SP_INVENTORY")
    mc_inv_acct = get_system_account("MC_INVENTORY")

    voucher_lines: list[LedgerLineSpec] = []
    pending_out: list[PendingFIFOConsumption] = []
    pending_in: list[tuple[SparePart, Decimal, Decimal, str]] = []
    mc_events: list[tuple] = []

    part_ids = sorted(
        {
            ln.spare_part_id
            for ln in adj.lines.all()
            if ln.item_type == StockAdjustmentLine.ItemType.SPARE_PART and ln.spare_part_id
        }
    )
    list(SparePart.objects.select_for_update().filter(id__in=part_ids).order_by("id"))

    for ln in adj.lines.select_related("spare_part", "motorcycle").all():
        if ln.item_type == StockAdjustmentLine.ItemType.SPARE_PART:
            if ln.qty_change < 0:
                m_type = {
                    StockAdjustment.ReasonType.DAMAGED: StockMovement.MovementType.DAMAGED,
                    StockAdjustment.ReasonType.LOST: StockMovement.MovementType.LOST,
                }.get(adj.reason_type, StockMovement.MovementType.ADJ_OUT)
                pending = deplete_fifo_layers(
                    spare_part=ln.spare_part,
                    qty=-ln.qty_change,
                    movement_type=m_type,
                    source_type="STOCK_ADJUSTMENT",
                    source_id=adj.id,
                    actor=actor,
                    reason=ln.line_reason or adj.notes,
                )
                pending_out.append(pending)
                if pending.total_cost > 0:
                    voucher_lines.append(
                        LedgerLineSpec(
                            account=loss_acct,
                            debit=pending.total_cost,
                            description=f"{adj.reason_type} {ln.spare_part.item_code}",
                        )
                    )
                    voucher_lines.append(
                        LedgerLineSpec(
                            account=sp_inv_acct,
                            credit=pending.total_cost,
                            description=f"{adj.adjustment_number} {ln.spare_part.item_code}",
                        )
                    )
            else:
                uc = ln.unit_cost if ln.unit_cost is not None else ln.spare_part.default_purchase_price
                total_cost = money(_qty3(ln.qty_change) * _cost4(uc))
                pending_in.append((ln.spare_part, ln.qty_change, uc, ln.line_reason or adj.notes))
                if total_cost > 0:
                    voucher_lines.append(
                        LedgerLineSpec(
                            account=sp_inv_acct,
                            debit=total_cost,
                            description=f"Found/Adj {ln.spare_part.item_code}",
                        )
                    )
                    voucher_lines.append(
                        LedgerLineSpec(
                            account=gain_acct,
                            credit=total_cost,
                            description=f"{adj.adjustment_number} {ln.spare_part.item_code}",
                        )
                    )
        else:
            from apps.motorcycles.models import Motorcycle

            mc = Motorcycle.objects.select_for_update().get(pk=ln.motorcycle_id)
            if ln.qty_change < 0:
                if mc.status not in (Motorcycle.Status.IN_STOCK, Motorcycle.Status.RETURNED):
                    raise BusinessRuleError(
                        f"Motorcycle {mc.internal_id} cannot be written off (status: {mc.status})."
                    )
                prev = mc.status
                mc.status = Motorcycle.Status.DAMAGED
                mc.save(update_fields=["status", "updated_at"])
                cost = money(mc.acquisition_cost)
                if cost > 0:
                    voucher_lines.append(
                        LedgerLineSpec(
                            account=loss_acct,
                            debit=cost,
                            description=f"Damaged write-off {mc.internal_id}",
                        )
                    )
                    voucher_lines.append(
                        LedgerLineSpec(
                            account=mc_inv_acct,
                            credit=cost,
                            description=f"{adj.adjustment_number} {mc.internal_id}",
                        )
                    )
                mc_events.append((mc, prev, ln.line_reason or adj.notes))

    voucher = None
    if voucher_lines:
        voucher = create_and_post_voucher(
            voucher_type=Voucher.VoucherType.SYSTEM,
            voucher_date=adj.adjustment_date,
            narration=f"Stock Adjustment {adj.adjustment_number} ({adj.reason_type}): {adj.notes}",
            lines=voucher_lines,
            posted_by=actor,
            source_type="STOCK_ADJUSTMENT",
            source_id=adj.id,
        )

    for pending in pending_out:
        finalize_fifo_consumption(pending, voucher=voucher)
    for part, qty_in, uc, note in pending_in:
        receive_into_fifo(
            spare_part=part,
            qty=qty_in,
            unit_cost=uc,
            layer_source_type=FIFOLayer.SourceType.STOCK_ADJUSTMENT,
            movement_type=StockMovement.MovementType.ADJ_IN,
            source_type="STOCK_ADJUSTMENT",
            source_id=adj.id,
            actor=actor,
            voucher=voucher,
            reason=note,
        )

    if mc_events:
        from apps.motorcycles.models import Motorcycle, MotorcycleEvent

        for mc, prev, note in mc_events:
            MotorcycleEvent.objects.create(
                motorcycle=mc,
                event_type=MotorcycleEvent.EventType.MARKED_DAMAGED,
                from_status=prev,
                to_status=Motorcycle.Status.DAMAGED,
                source_type="STOCK_ADJUSTMENT",
                source_id=adj.id,
                voucher=voucher,
                actor=actor,
                notes=note,
            )

    adj.status = StockAdjustment.Status.POSTED
    adj.approved_by = adj.approved_by or actor
    adj.posted_by = actor
    adj.posted_at = timezone.now()
    adj.voucher = voucher
    adj.save(update_fields=["status", "approved_by", "posted_by", "posted_at", "voucher"])
    return adj
