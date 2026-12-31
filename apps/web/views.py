"""Web views for MotoBooks: Dashboard, Financial Reports, HTMX Inventory & Operations."""
from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_date

from apps.accounting.models import Account, AccountingPeriod, CashBankAccount, Voucher, VoucherLine
from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation
from apps.accounting.reports import (
    account_ledger_data,
    balance_sheet_data,
    profit_loss_data,
    trial_balance_data,
)
from apps.accounting.services import money
from apps.core.exceptions import BusinessRuleError
from apps.core.models import DocumentSequence
from apps.core.services import next_document_number
from apps.motorcycles.models import Motorcycle, MotorcycleReservation, MotorcycleVariant
from apps.motorcycles.services import cancel_reservation, reserve_motorcycle
from apps.parties.models import Customer, Supplier
from apps.purchasing.models import GoodsReceivedNote, GRNLine, SupplierBill
from apps.purchasing.services import post_grn
from apps.sales.models import SalesInvoice, SalesInvoiceLine
from apps.sales.services import post_sales_invoice
from apps.settlements.models import PartyPayment
from apps.settlements.services import get_bill_allocated_total, get_invoice_allocated_total
from apps.spare_parts.models import FIFOLayer, SparePart


def _get_date_param(request, key: str) -> date | None:
    raw = request.GET.get(key, "").strip()
    return parse_date(raw) if raw else None


def _is_htmx(request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _is_admin_user(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    from apps.core.models import Role, UserRole

    return UserRole.objects.filter(user=user, role__code=Role.Code.ADMIN).exists()


@login_required
def dashboard(request):
    today = date.today()
    month_start = today.replace(day=1)

    mc_counts = {
        "in_stock": Motorcycle.objects.filter(status=Motorcycle.Status.IN_STOCK).count(),
        "reserved": Motorcycle.objects.filter(status=Motorcycle.Status.RESERVED).count(),
        "sold": Motorcycle.objects.filter(status=Motorcycle.Status.SOLD).count(),
    }

    low_stock_parts = list(
        SparePart.objects.filter(is_active=True)
        .filter(quantity_on_hand__lte=F("reorder_level") + F("quantity_reserved"))
        .select_related("category", "uom")
        .order_by("quantity_on_hand")[:8]
    )
    sp_total_items = SparePart.objects.filter(is_active=True).count()
    sp_fifo_value = money(
        FIFOLayer.objects.filter(remaining_qty__gt=0).aggregate(
            s=Sum(F("remaining_qty") * F("unit_cost"))
        )["s"]
        or Decimal("0.00")
    )

    month_pl = profit_loss_data(start_date=month_start, end_date=today)
    ar_balance = gl_account_net_debit(Account.SystemRole.AR)
    ap_balance = -gl_account_net_debit(Account.SystemRole.AP)
    advances = -gl_account_net_debit(Account.SystemRole.CUSTOMER_ADVANCE)
    grni = -gl_account_net_debit(Account.SystemRole.GRNI)

    recon = run_reconciliation()
    recent_vouchers = Voucher.objects.select_related("posted_by").order_by("-voucher_date", "-id")[:8]

    return render(
        request,
        "web/dashboard.html",
        {
            "mc_counts": mc_counts,
            "sp_total_items": sp_total_items,
            "sp_low_stock_count": len(low_stock_parts),
            "low_stock_parts": low_stock_parts,
            "sp_fifo_value": sp_fifo_value,
            "month_pl": month_pl,
            "ar_balance": ar_balance,
            "ap_balance": ap_balance,
            "advances": advances,
            "grni": grni,
            "recon": recon,
            "recent_vouchers": recent_vouchers,
            "month_name": today.strftime("%B %Y"),
            "can_erase_data": _is_admin_user(request.user),
        },
    )


@login_required
def erase_all_data(request):
    """Admin-only atomic reset of all entered transactional data while preserving software setup & triggers."""
    if request.method != "POST":
        return redirect("web:dashboard")

    if not _is_admin_user(request.user):
        messages.error(request, "Only an administrator can erase all data.")
        return redirect("web:dashboard")

    if request.POST.get("confirm_erase") != "YES":
        messages.error(request, "Please confirm the warning checkbox before erasing data.")
        return redirect("web:dashboard")

    from django.db import connection

    from apps.accounting.models import (
        BankStatement,
        BankStatementLine,
        FiscalYear,
        GeneralBookEntry,
        PeriodEvent,
        VoucherLine,
    )
    from apps.core.models import ApprovalRequest, AuditLog
    from apps.motorcycles.models import MotorcycleEvent
    from apps.opening.models import OpeningAccountLine, OpeningBalanceBatch
    from apps.purchasing.models import (
        GRNLine,
        PurchaseOrder,
        PurchaseOrderLine,
        PurchaseReturn,
        PurchaseReturnLine,
        SupplierBillLine,
    )
    from apps.sales.models import SalesInvoiceLine, SalesReturn, SalesReturnLine
    from apps.settlements.models import DocumentAllocation, PartyPayment
    from apps.spare_parts.models import (
        FIFOConsumption,
        PhysicalStockCount,
        PhysicalStockCountLine,
        StockAdjustment,
        StockAdjustmentLine,
        StockMovement,
    )

    trigger_tables = [
        "audit_logs",
        "period_events",
        "motorcycle_events",
        "stock_movements",
        "fifo_consumptions",
        "vouchers",
        "voucher_lines",
    ]

    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cur:
                    cur.execute("SET CONSTRAINTS ALL IMMEDIATE;")
                    for tbl in trigger_tables:
                        cur.execute(f"ALTER TABLE {tbl} DISABLE TRIGGER USER;")
            try:
                # Detach optional FK before deleting vouchers
                FiscalYear.objects.exclude(closing_voucher__isnull=True).update(closing_voucher=None)

                DocumentAllocation.objects.all().delete()
                BankStatementLine.objects.all().delete()
                BankStatement.objects.all().delete()
                FIFOConsumption.objects.all().delete()
                StockMovement.objects.all().delete()
                FIFOLayer.objects.all().delete()
                StockAdjustmentLine.objects.all().delete()
                StockAdjustment.objects.all().delete()
                PhysicalStockCountLine.objects.all().delete()
                PhysicalStockCount.objects.all().delete()
                SalesReturnLine.objects.all().delete()
                SalesReturn.objects.all().delete()
                SalesInvoiceLine.objects.all().delete()
                SalesInvoice.objects.all().delete()
                PurchaseReturnLine.objects.all().delete()
                PurchaseReturn.objects.all().delete()
                SupplierBillLine.objects.all().delete()
                SupplierBill.objects.all().delete()
                GRNLine.objects.all().delete()
                GoodsReceivedNote.objects.all().delete()
                PurchaseOrderLine.objects.all().delete()
                PurchaseOrder.objects.all().delete()
                MotorcycleReservation.objects.all().delete()
                MotorcycleEvent.objects.all().delete()
                Motorcycle.objects.all().delete()
                PartyPayment.objects.all().delete()
                GeneralBookEntry.objects.all().delete()
                OpeningAccountLine.objects.all().delete()
                OpeningBalanceBatch.objects.all().delete()
                ApprovalRequest.objects.all().delete()
                AuditLog.objects.all().delete()
                PeriodEvent.objects.all().delete()
                VoucherLine.objects.all().delete()
                Voucher.objects.all().delete()

                SparePart.objects.update(
                    quantity_on_hand=Decimal("0.000"),
                    quantity_reserved=Decimal("0.000"),
                )
                DocumentSequence.objects.update(next_number=1)
            finally:
                if connection.vendor == "postgresql":
                    with connection.cursor() as cur:
                        cur.execute("SET CONSTRAINTS ALL IMMEDIATE;")
                        for tbl in trigger_tables:
                            cur.execute(f"ALTER TABLE {tbl} ENABLE TRIGGER USER;")

        messages.success(
            request,
            "All entered transactions, stock, and ledger entries have been erased. "
            "Document numbering was reset to 1, and all software settings, accounts, master catalogs, users, and database triggers remain intact.",
        )
    except Exception as exc:
        messages.error(request, f"Could not erase data (nothing was deleted): {exc}")

    return redirect("web:dashboard")


# ---------------------------------------------------------------------------
# Financial Reports
# ---------------------------------------------------------------------------


@login_required
def stock_reports(request):
    """Executive Stock Reports:
    1) Company Stock (At Company vs. Received from Company)
    2) Inventory & Sales (In Inventory vs. Sold)
    Includes Table, Graphs (Chart.js), and Both views with A4 Landscape printing.
    """
    import json

    from apps.purchasing.models import PurchaseOrder, PurchaseOrderLine

    report_type = request.GET.get("report", "company").strip().lower()
    if report_type not in ("company", "inventory"):
        report_type = "company"
    view_mode = request.GET.get("view", "table").strip().lower()
    if view_mode not in ("table", "graphs", "both"):
        view_mode = "table"
    supplier_id = request.GET.get("supplier", "").strip()
    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")

    suppliers = list(Supplier.objects.order_by("name"))
    selected_supplier_name = "All Suppliers"
    if supplier_id.isdigit():
        s_obj = next((s for s in suppliers if str(s.id) == supplier_id), None)
        if s_obj:
            selected_supplier_name = s_obj.name
        else:
            supplier_id = ""

    # --- Report 1: Company Stock (Ordered / At Company vs. Received) ---
    company_rows = []
    company_totals = {
        "pending_qty": Decimal("0"),
        "pending_amount": Decimal("0.00"),
        "received_qty": Decimal("0"),
        "received_amount": Decimal("0.00"),
        "ordered_qty": Decimal("0"),
        "ordered_amount": Decimal("0.00"),
    }
    if report_type == "company":
        po_lines = (
            PurchaseOrderLine.objects.filter(
                item_type=PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT,
                variant__isnull=False,
            )
            .exclude(po__status=PurchaseOrder.Status.CANCELLED)
            .select_related("po__supplier", "variant__model__brand")
        )
        if supplier_id.isdigit():
            po_lines = po_lines.filter(po__supplier_id=int(supplier_id))
        if start_date:
            po_lines = po_lines.filter(po__order_date__gte=start_date)
        if end_date:
            po_lines = po_lines.filter(po__order_date__lte=end_date)

        grouped: dict[tuple, dict] = {}
        for ln in po_lines:
            v = ln.variant
            model_label = f"{v.model.brand.name} {v.model.name}" + (
                f" {v.name}" if v.name and v.name != "Standard" else ""
            )
            color = v.default_color or "—"
            key = (model_label, color, v.model_year)
            if key not in grouped:
                grouped[key] = {
                    "model": model_label,
                    "color": color,
                    "year": v.model_year,
                    "suppliers": set(),
                    "pending_qty": Decimal("0"),
                    "pending_amount": Decimal("0.00"),
                    "received_qty": Decimal("0"),
                    "received_amount": Decimal("0.00"),
                    "ordered_qty": Decimal("0"),
                    "ordered_amount": Decimal("0.00"),
                }
            g = grouped[key]
            rem = max(Decimal("0"), ln.ordered_qty - ln.received_qty)
            rec = ln.received_qty
            g["suppliers"].add(ln.po.supplier.name)
            g["pending_qty"] += rem
            g["pending_amount"] += money(rem * ln.unit_price)
            g["received_qty"] += rec
            g["received_amount"] += money(rec * ln.unit_price)
            g["ordered_qty"] += ln.ordered_qty
            g["ordered_amount"] += money(ln.ordered_qty * ln.unit_price)

        for key in sorted(grouped.keys(), key=lambda k: (k[0].lower(), k[1].lower(), -k[2])):
            g = grouped[key]
            g["supplier_names"] = ", ".join(sorted(g["suppliers"]))
            g["pending_amount"] = money(g["pending_amount"])
            g["received_amount"] = money(g["received_amount"])
            g["ordered_amount"] = money(g["ordered_amount"])
            g["label"] = f"{g['model']} ({g['color']})"
            company_rows.append(g)
            company_totals["pending_qty"] += g["pending_qty"]
            company_totals["pending_amount"] += g["pending_amount"]
            company_totals["received_qty"] += g["received_qty"]
            company_totals["received_amount"] += g["received_amount"]
            company_totals["ordered_qty"] += g["ordered_qty"]
            company_totals["ordered_amount"] += g["ordered_amount"]

        chart_payload = {
            "labels": [r["label"] for r in company_rows],
            "series_a_name": "At Company (Pending)",
            "series_b_name": "Received from Company",
            "series_a_units": [float(r["pending_qty"]) for r in company_rows],
            "series_b_units": [float(r["received_qty"]) for r in company_rows],
            "series_a_amount": [float(r["pending_amount"]) for r in company_rows],
            "series_b_amount": [float(r["received_amount"]) for r in company_rows],
            "total_a_units": float(company_totals["pending_qty"]),
            "total_b_units": float(company_totals["received_qty"]),
        }

    # --- Report 2: Inventory & Sales (In Inventory vs. Sold) ---
    inventory_rows = []
    inventory_totals = {
        "in_stock_qty": 0,
        "reserved_qty": 0,
        "inv_qty": 0,
        "inv_amount": Decimal("0.00"),
        "sold_qty": 0,
        "sold_amount": Decimal("0.00"),
        "total_qty": 0,
        "total_cost": Decimal("0.00"),
    }
    if report_type == "inventory":
        mcs = Motorcycle.objects.select_related(
            "variant__model__brand", "supplier", "sold_invoice_line"
        ).filter(
            status__in=[
                Motorcycle.Status.IN_STOCK,
                Motorcycle.Status.RESERVED,
                Motorcycle.Status.SOLD,
            ]
        )
        if supplier_id.isdigit():
            mcs = mcs.filter(supplier_id=int(supplier_id))
        if start_date:
            mcs = mcs.filter(purchase_date__gte=start_date)
        if end_date:
            mcs = mcs.filter(purchase_date__lte=end_date)

        grouped_inv: dict[tuple, dict] = {}
        for mc in mcs:
            v = mc.variant
            model_label = f"{v.model.brand.name} {v.model.name}" + (
                f" {v.name}" if v.name and v.name != "Standard" else ""
            )
            color = mc.color or v.default_color or "—"
            key = (model_label, color, v.model_year)
            if key not in grouped_inv:
                grouped_inv[key] = {
                    "model": model_label,
                    "color": color,
                    "year": v.model_year,
                    "in_stock_qty": 0,
                    "reserved_qty": 0,
                    "inv_qty": 0,
                    "inv_amount": Decimal("0.00"),
                    "sold_qty": 0,
                    "sold_amount": Decimal("0.00"),
                    "total_qty": 0,
                    "total_cost": Decimal("0.00"),
                }
            g = grouped_inv[key]
            g["total_qty"] += 1
            g["total_cost"] += money(mc.acquisition_cost)
            if mc.status == Motorcycle.Status.IN_STOCK:
                g["in_stock_qty"] += 1
                g["inv_qty"] += 1
                g["inv_amount"] += money(mc.acquisition_cost)
            elif mc.status == Motorcycle.Status.RESERVED:
                g["reserved_qty"] += 1
                g["inv_qty"] += 1
                g["inv_amount"] += money(mc.acquisition_cost)
            elif mc.status == Motorcycle.Status.SOLD:
                g["sold_qty"] += 1
                sale_amt = (
                    money(mc.sold_invoice_line.line_total)
                    if mc.sold_invoice_line_id and mc.sold_invoice_line.line_total
                    else money(mc.selling_price or 0)
                )
                g["sold_amount"] += sale_amt

        for key in sorted(grouped_inv.keys(), key=lambda k: (k[0].lower(), k[1].lower(), -k[2])):
            g = grouped_inv[key]
            g["inv_amount"] = money(g["inv_amount"])
            g["sold_amount"] = money(g["sold_amount"])
            g["total_cost"] = money(g["total_cost"])
            g["label"] = f"{g['model']} ({g['color']})"
            inventory_rows.append(g)
            inventory_totals["in_stock_qty"] += g["in_stock_qty"]
            inventory_totals["reserved_qty"] += g["reserved_qty"]
            inventory_totals["inv_qty"] += g["inv_qty"]
            inventory_totals["inv_amount"] += g["inv_amount"]
            inventory_totals["sold_qty"] += g["sold_qty"]
            inventory_totals["sold_amount"] += g["sold_amount"]
            inventory_totals["total_qty"] += g["total_qty"]
            inventory_totals["total_cost"] += g["total_cost"]

        chart_payload = {
            "labels": [r["label"] for r in inventory_rows],
            "series_a_name": "In Inventory",
            "series_b_name": "Sold",
            "series_a_units": [int(r["inv_qty"]) for r in inventory_rows],
            "series_b_units": [int(r["sold_qty"]) for r in inventory_rows],
            "series_a_amount": [float(r["inv_amount"]) for r in inventory_rows],
            "series_b_amount": [float(r["sold_amount"]) for r in inventory_rows],
            "total_a_units": int(inventory_totals["inv_qty"]),
            "total_b_units": int(inventory_totals["sold_qty"]),
        }

    return render(
        request,
        "web/reports/stock_reports.html",
        {
            "report_type": report_type,
            "view_mode": view_mode,
            "suppliers": suppliers,
            "selected_supplier_id": supplier_id,
            "selected_supplier_name": selected_supplier_name,
            "start_date": start_date,
            "end_date": end_date,
            "company_rows": company_rows,
            "company_totals": company_totals,
            "inventory_rows": inventory_rows,
            "inventory_totals": inventory_totals,
            "chart_data_json": json.dumps(chart_payload),
            "generated_on": date.today(),
        },
    )


@login_required
def trial_balance(request):
    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")
    bank_accounts = list(
        CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True)
        .select_related("account")
        .order_by("bank_name", "display_name")
    )
    selected_bank = request.GET.get("bank", "").strip()
    account_ids = None
    selected_bank_label = ""
    if selected_bank == "ALL_BANKS":
        account_ids = [b.account_id for b in bank_accounts]
        selected_bank_label = "All Banks Only"
    elif selected_bank.isdigit():
        match = next((b for b in bank_accounts if str(b.id) == selected_bank), None)
        if match:
            account_ids = [match.account_id]
            selected_bank_label = match.bank_name or match.display_name
        else:
            selected_bank = ""

    data = trial_balance_data(
        start_date=start_date, end_date=end_date, account_ids=account_ids
    )
    return render(
        request,
        "web/reports/trial_balance.html",
        {
            "data": data,
            "start_date": start_date,
            "end_date": end_date,
            "bank_accounts": bank_accounts,
            "selected_bank": selected_bank,
            "selected_bank_label": selected_bank_label,
        },
    )


@login_required
def profit_loss(request):
    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")
    data = profit_loss_data(start_date=start_date, end_date=end_date)
    return render(
        request,
        "web/reports/profit_loss.html",
        {"data": data, "start_date": start_date, "end_date": end_date},
    )


@login_required
def balance_sheet(request):
    as_of_date = _get_date_param(request, "as_of_date") or date.today()
    data = balance_sheet_data(as_of_date=as_of_date)
    periods = AccountingPeriod.objects.select_related("fiscal_year").order_by("start_date")
    return render(
        request,
        "web/reports/balance_sheet.html",
        {"data": data, "as_of_date": as_of_date, "periods": periods},
    )


def _bike_model_label(mc: Motorcycle) -> str:
    return f"{mc.variant.model.brand.name} {mc.variant.model.name} {mc.variant.name} ({mc.variant.model_year})"


def _resolve_bike_models_for_vouchers(voucher_lines) -> tuple[dict[int, str], dict[int, str]]:
    """Batch-resolve (voucher_id -> bike_model/details) and (voucher_id -> receipt_no) cleanly."""
    from apps.accounting.models import GeneralBookEntry

    inv_ids = set()
    pay_ids = set()
    res_ids = set()
    gb_ids = set()
    po_ids = set()
    for ln in voucher_lines:
        v = ln.voucher
        if v.source_type == "SALES_INVOICE" and v.source_id:
            inv_ids.add(v.source_id)
        elif v.source_type == "PAYMENT" and v.source_id:
            pay_ids.add(v.source_id)
        elif v.source_type == "RESERVATION" and v.source_id:
            res_ids.add(v.source_id)
        elif v.source_type == "GENERAL_BOOK" and v.source_id:
            gb_ids.add(v.source_id)
        elif v.source_type == "PURCHASE_ORDER" and v.source_id:
            po_ids.add(v.source_id)

    gb_map = {g.id: g for g in GeneralBookEntry.objects.filter(id__in=gb_ids)}
    from apps.purchasing.models import PurchaseOrder

    po_map = {
        p.id: p
        for p in PurchaseOrder.objects.filter(id__in=po_ids).prefetch_related(
            "lines__variant__model__brand", "lines__spare_part"
        )
    }

    inv_map = {
        inv.id: inv
        for inv in SalesInvoice.objects.filter(id__in=inv_ids).prefetch_related(
            "lines__motorcycle__variant__model__brand"
        )
    }
    pay_map = {p.id: p for p in PartyPayment.objects.filter(id__in=pay_ids)}
    pay_refs = {p.reference_no for p in pay_map.values() if p.reference_no}
    inv_by_no = {
        inv.invoice_number: inv
        for inv in SalesInvoice.objects.filter(invoice_number__in=pay_refs).prefetch_related(
            "lines__motorcycle__variant__model__brand"
        )
    }
    res_map = {
        r.id: r
        for r in MotorcycleReservation.objects.filter(id__in=res_ids).select_related(
            "motorcycle__variant__model__brand"
        )
    }

    def _inv_models(inv: SalesInvoice) -> str:
        models = [
            _bike_model_label(il.motorcycle)
            for il in inv.lines.all()
            if il.line_type == SalesInvoiceLine.LineType.MOTORCYCLE and il.motorcycle_id
        ]
        return ", ".join(models)

    model_by_voucher: dict[int, str] = {}
    receipt_by_voucher: dict[int, str] = {}
    for ln in voucher_lines:
        v = ln.voucher
        if v.id in receipt_by_voucher:
            continue
        if v.source_type == "SALES_INVOICE" and v.source_id in inv_map:
            inv = inv_map[v.source_id]
            receipt_by_voucher[v.id] = inv.invoice_number
            model_by_voucher[v.id] = _inv_models(inv)
        elif v.source_type == "PAYMENT" and v.source_id in pay_map:
            pay = pay_map[v.source_id]
            receipt_by_voucher[v.id] = pay.reference_no or pay.payment_number
            if pay.reference_no and pay.reference_no in inv_by_no:
                model_by_voucher[v.id] = _inv_models(inv_by_no[pay.reference_no])
        elif v.source_type == "RESERVATION" and v.source_id in res_map:
            res = res_map[v.source_id]
            receipt_by_voucher[v.id] = res.reservation_number
            model_by_voucher[v.id] = _bike_model_label(res.motorcycle)
        elif v.source_type == "GENERAL_BOOK" and v.source_id in gb_map:
            gb = gb_map[v.source_id]
            receipt_by_voucher[v.id] = gb.entry_number
            model_by_voucher[v.id] = gb.where_spent
        elif v.source_type == "GENERAL_BOOK_BATCH":
            receipt_by_voucher[v.id] = v.voucher_number
            model_by_voucher[v.id] = ln.description or v.narration
        elif v.source_type == "PURCHASE_ORDER" and v.source_id in po_map:
            po = po_map[v.source_id]
            receipt_by_voucher[v.id] = po.po_number
            items = []
            for pl in po.lines.all():
                if pl.variant_id:
                    items.append(
                        f"{pl.variant.model.brand.name} {pl.variant.model.name} {pl.variant.name} ({pl.variant.model_year})"
                    )
                elif pl.spare_part_id:
                    items.append(f"{pl.spare_part.item_code} - {pl.spare_part.name}")
            model_by_voucher[v.id] = ", ".join(items)

    return model_by_voucher, receipt_by_voucher


@login_required
def cash_ledger(request):
    """Dedicated Cash Ledger displaying customer name, receipt number, bike model & cash amount."""
    cash_accounts = CashBankAccount.objects.filter(
        kind=CashBankAccount.Kind.CASH, is_active=True
    ).select_related("account")
    acct_id = request.GET.get("account")
    selected = (
        cash_accounts.filter(pk=acct_id).first() if acct_id else cash_accounts.first()
    )
    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")

    rows = []
    opening_bal = Decimal("0.00")
    closing_bal = Decimal("0.00")
    total_in = Decimal("0.00")
    total_out = Decimal("0.00")

    if selected:
        raw_data = account_ledger_data(
            selected.account, start_date=start_date, end_date=end_date
        )
        opening_bal = raw_data["opening_balance"]
        closing_bal = raw_data["closing_balance"]

        all_lines = [r["line"] for r in raw_data["rows"]]
        cust_ids = {ln.party_id for ln in all_lines if ln.party_type == "CUSTOMER" and ln.party_id}
        sup_ids = {ln.party_id for ln in all_lines if ln.party_type == "SUPPLIER" and ln.party_id}
        cust_map = {c.id: c.name for c in Customer.objects.filter(id__in=cust_ids)}
        sup_map = {s.id: s.name for s in Supplier.objects.filter(id__in=sup_ids)}
        model_map, receipt_map = _resolve_bike_models_for_vouchers(all_lines)
        from apps.accounting.models import GeneralBookEntry

        gb_ids = {ln.voucher.source_id for ln in all_lines if ln.voucher.source_type == "GENERAL_BOOK" and ln.voucher.source_id}
        gb_name_map = {g.id: g.name for g in GeneralBookEntry.objects.filter(id__in=gb_ids)}

        for r in raw_data["rows"]:
            ln = r["line"]
            v = ln.voucher
            party_name = ""
            if ln.party_type == "CUSTOMER":
                party_name = cust_map.get(ln.party_id, "")
            elif ln.party_type == "SUPPLIER":
                party_name = sup_map.get(ln.party_id, "")
            elif v.source_type == "GENERAL_BOOK" and v.source_id in gb_name_map:
                party_name = gb_name_map[v.source_id]

            total_in += ln.debit
            total_out += ln.credit
            rows.append(
                {
                    "line": ln,
                    "party_name": party_name,
                    "receipt_no": receipt_map.get(v.id, ""),
                    "bike_model": model_map.get(v.id, ""),
                    "running_balance": r["running_balance"],
                }
            )

    return render(
        request,
        "web/reports/cash_ledger.html",
        {
            "cash_accounts": cash_accounts,
            "selected": selected,
            "rows": rows,
            "opening_balance": opening_bal,
            "closing_balance": closing_bal,
            "total_in": money(total_in),
            "total_out": money(total_out),
            "start_date": start_date,
            "end_date": end_date,
        },
    )


@login_required
def party_ledger(request):
    """Supplier Party Ledger: Order Advances, Goods Received (GRN), and Bills for Suppliers only."""
    suppliers = list(Supplier.objects.order_by("name"))
    sup_map = {s.id: s.name for s in suppliers}

    party_param = request.GET.get("party", "").strip()
    filter_id = None
    selected_label = "All Suppliers"
    selected_key = "ALL"

    if party_param.startswith("SUPPLIER:"):
        raw_id = party_param.split(":", 1)[1]
        if raw_id.isdigit():
            filter_id = int(raw_id)
            selected_key = party_param
            selected_label = f"Supplier: {sup_map.get(filter_id, 'Unknown')}"

    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")

    cash_bank_acct_ids = list(
        CashBankAccount.objects.values_list("account_id", flat=True)
    )
    base_qs = (
        VoucherLine.objects.filter(
            voucher__status__in=[Voucher.Status.POSTED, Voucher.Status.REVERSED],
            party_type="SUPPLIER",
            party_id__isnull=False,
        )
        .exclude(account_id__in=cash_bank_acct_ids)
        .select_related("voucher", "account")
    )

    if filter_id is not None:
        base_qs = base_qs.filter(party_id=filter_id)

    opening_bal = Decimal("0.00")
    if start_date:
        op = base_qs.filter(voucher__voucher_date__lt=start_date).aggregate(
            dr=Sum("debit"), cr=Sum("credit")
        )
        opening_bal = money((op["dr"] or 0) - (op["cr"] or 0))
        base_qs = base_qs.filter(voucher__voucher_date__gte=start_date)
    if end_date:
        base_qs = base_qs.filter(voucher__voucher_date__lte=end_date)

    all_lines = list(base_qs.order_by("voucher__voucher_date", "voucher__id", "line_no"))

    model_map, receipt_map = _resolve_bike_models_for_vouchers(all_lines)
    grn_ids = {ln.voucher.source_id for ln in all_lines if ln.voucher.source_type == "GRN" and ln.voucher.source_id}
    grn_map = {
        g.id: g
        for g in GoodsReceivedNote.objects.filter(id__in=grn_ids).prefetch_related(
            "lines__variant__model__brand",
            "lines__spare_part",
        )
    }
    bill_ids = {ln.voucher.source_id for ln in all_lines if ln.voucher.source_type == "SUPPLIER_BILL" and ln.voucher.source_id}
    bill_map = {b.id: b for b in SupplierBill.objects.filter(id__in=bill_ids)}

    rows = []
    running = opening_bal
    total_debit = Decimal("0.00")
    total_credit = Decimal("0.00")

    for ln in all_lines:
        v = ln.voucher
        running = money(running + (ln.debit - ln.credit))
        total_debit += ln.debit
        total_credit += ln.credit

        party_name = sup_map.get(ln.party_id, "")
        ref_no = receipt_map.get(v.id, "")
        item_label = model_map.get(v.id, "")

        if v.source_type == "GRN" and v.source_id in grn_map:
            grn = grn_map[v.source_id]
            ref_no = grn.grn_number
            labels = []
            for gl in grn.lines.all():
                if gl.variant_id:
                    labels.append(
                        f"{gl.variant.model.brand.name} {gl.variant.model.name} {gl.variant.name} ({gl.variant.model_year})"
                    )
                elif gl.spare_part_id:
                    labels.append(f"{gl.spare_part.item_code} - {gl.spare_part.name}")
            item_label = ", ".join(labels)
        elif v.source_type == "SUPPLIER_BILL" and v.source_id in bill_map:
            ref_no = bill_map[v.source_id].bill_number

        rows.append(
            {
                "line": ln,
                "party_type": "SUPPLIER",
                "party_name": party_name,
                "receipt_no": ref_no,
                "bike_model": item_label,
                "running_balance": running,
            }
        )

    supplier_options = [{"obj": s, "key": f"SUPPLIER:{s.id}"} for s in suppliers]

    return render(
        request,
        "web/reports/party_ledger.html",
        {
            "suppliers": supplier_options,
            "selected_key": selected_key,
            "selected_label": selected_label,
            "rows": rows,
            "opening_balance": opening_bal,
            "closing_balance": running,
            "total_debit": money(total_debit),
            "total_credit": money(total_credit),
            "start_date": start_date,
            "end_date": end_date,
        },
    )


@login_required
def purchased_accounts_ledger(request):
    """Dedicated Purchased Accounts Ledger with full motorcycle and spare part purchase details."""
    filter_type = request.GET.get("type", "all").strip().lower()
    if filter_type not in ("all", "bike", "spare_part"):
        filter_type = "all"
    supplier_id = request.GET.get("supplier", "").strip()
    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")

    base_qs = (
        GRNLine.objects.filter(grn__status=GoodsReceivedNote.Status.POSTED)
        .select_related(
            "grn__supplier",
            "grn__voucher",
            "po_line__po",
            "variant__model__brand",
            "spare_part__uom",
        )
        .prefetch_related("received_motorcycles")
        .order_by("-grn__receipt_date", "-grn__id", "-id")
    )
    if supplier_id.isdigit():
        base_qs = base_qs.filter(grn__supplier_id=int(supplier_id))
    if start_date:
        base_qs = base_qs.filter(grn__receipt_date__gte=start_date)
    if end_date:
        base_qs = base_qs.filter(grn__receipt_date__lte=end_date)

    mc_rows = []
    sp_rows = []
    mc_total = Decimal("0.00")
    mc_qty_total = Decimal("0")
    sp_total = Decimal("0.00")
    sp_qty_total = Decimal("0")

    for ln in base_qs:
        line_total = money(ln.accepted_qty * ln.provisional_unit_cost)
        if ln.item_type == GRNLine.ItemType.MOTORCYCLE_VARIANT:
            mc_total += line_total
            mc_qty_total += ln.accepted_qty
            units = list(ln.received_motorcycles.all())
            mc_rows.append(
                {
                    "line": ln,
                    "grn": ln.grn,
                    "po": ln.po_line.po if ln.po_line_id else ln.grn.po,
                    "unit_cost": money(ln.provisional_unit_cost),
                    "total": line_total,
                    "units": units,
                }
            )
        else:
            sp_total += line_total
            sp_qty_total += ln.accepted_qty
            sp_rows.append(
                {
                    "line": ln,
                    "grn": ln.grn,
                    "po": ln.po_line.po if ln.po_line_id else ln.grn.po,
                    "unit_cost": money(ln.provisional_unit_cost),
                    "total": line_total,
                }
            )

    mc_acct = Account.objects.filter(system_role=Account.SystemRole.MC_COGS).first()
    sp_acct = Account.objects.filter(system_role=Account.SystemRole.SP_COGS).first()

    return render(
        request,
        "web/reports/purchased_accounts.html",
        {
            "filter_type": filter_type,
            "mc_rows": mc_rows if filter_type in ("all", "bike") else [],
            "sp_rows": sp_rows if filter_type in ("all", "spare_part") else [],
            "mc_total": money(mc_total),
            "mc_qty_total": mc_qty_total,
            "sp_total": money(sp_total),
            "sp_qty_total": sp_qty_total,
            "grand_total": money(mc_total + sp_total),
            "suppliers": Supplier.objects.order_by("name"),
            "selected_supplier_id": supplier_id,
            "start_date": start_date,
            "end_date": end_date,
            "mc_acct": mc_acct,
            "sp_acct": sp_acct,
        },
    )


@login_required
def bank_account_create(request):
    """Create a new Bank Account (e.g. UBL, Meezan Bank, HBL) with its own GL code under 112x."""
    if request.method == "POST":
        try:
            bank_name = request.POST.get("bank_name", "").strip()
            account_number = request.POST.get("account_number", "").strip()
            if not bank_name:
                raise BusinessRuleError("Bank name is required (e.g. UBL, HBL, Meezan Bank).")
            if CashBankAccount.objects.filter(
                kind=CashBankAccount.Kind.BANK, bank_name__iexact=bank_name
            ).exists():
                raise BusinessRuleError(f"Bank '{bank_name}' already exists.")

            existing_codes = [
                int(c)
                for c in Account.objects.filter(code__startswith="112").values_list("code", flat=True)
                if c.isdigit()
            ]
            next_code = str(max(existing_codes) + 1) if existing_codes else "1121"
            while Account.objects.filter(code=next_code).exists():
                next_code = str(int(next_code) + 1)

            with transaction.atomic():
                acct = Account.objects.create(
                    code=next_code,
                    name=f"Bank - {bank_name}",
                    account_type=Account.AccountType.ASSET,
                    normal_balance=Account.NormalBalance.DR,
                    is_postable=True,
                    allow_manual_posting=True,
                    is_active=True,
                )
                cb = CashBankAccount.objects.create(
                    account=acct,
                    kind=CashBankAccount.Kind.BANK,
                    display_name=bank_name,
                    bank_name=bank_name,
                    account_number=account_number,
                    is_active=True,
                )
            messages.success(
                request,
                f"Added bank '{bank_name}' ({acct.code}). You can now select it in Bank Ledger, Trial Balance, Orders, Sales & General Book. Balance Sheet combines all banks under 'Bank'.",
            )
            return redirect(f"{reverse('web:bank_ledger')}?account={cb.id}")
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:bank_ledger")


@login_required
def bank_account_edit(request, pk: int):
    """Rename an existing Bank Account (and its linked GL account name) everywhere."""
    cb = get_object_or_404(CashBankAccount, pk=pk, kind=CashBankAccount.Kind.BANK)
    if request.method == "POST":
        try:
            bank_name = request.POST.get("bank_name", "").strip()
            account_number = request.POST.get("account_number", "").strip()
            if not bank_name:
                raise BusinessRuleError("Bank name is required.")
            conflict = (
                CashBankAccount.objects.filter(
                    kind=CashBankAccount.Kind.BANK, bank_name__iexact=bank_name
                )
                .exclude(pk=cb.pk)
                .exists()
            )
            if conflict:
                raise BusinessRuleError(f"Another bank named '{bank_name}' already exists.")

            with transaction.atomic():
                old_name = cb.bank_name or cb.display_name
                cb.bank_name = bank_name
                cb.display_name = bank_name
                cb.account_number = account_number
                cb.save(update_fields=["bank_name", "display_name", "account_number"])
                cb.account.name = f"Bank - {bank_name}"
                cb.account.save(update_fields=["name"])

            messages.success(
                request,
                f"Renamed bank '{old_name}' → '{bank_name}' across Bank Ledger, Trial Balance, and all forms.",
            )
            return redirect(f"{reverse('web:bank_ledger')}?account={cb.id}")
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect(f"{reverse('web:bank_ledger')}?account={cb.id}")


@login_required
def bank_ledger(request):
    """Dedicated Bank Ledger supporting All Banks combined or per-bank filtering (e.g. UBL only)."""
    from apps.accounting.models import GeneralBookEntry

    bank_accounts = list(
        CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True)
        .select_related("account")
        .order_by("bank_name", "display_name")
    )
    acct_param = request.GET.get("account", "ALL").strip()
    is_all = acct_param.upper() == "ALL" or not acct_param
    selected = None
    if not is_all and acct_param.isdigit():
        selected = next((b for b in bank_accounts if str(b.id) == acct_param), None)
        if selected is None:
            is_all = True

    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")

    rows = []
    opening_bal = Decimal("0.00")
    closing_bal = Decimal("0.00")
    total_in = Decimal("0.00")
    total_out = Decimal("0.00")

    target_banks = bank_accounts if is_all else ([selected] if selected else [])
    target_acct_ids = [b.account_id for b in target_banks]
    bank_label_by_acct = {b.account_id: (b.bank_name or b.display_name) for b in bank_accounts}

    if target_acct_ids:
        base_qs = VoucherLine.objects.filter(
            account_id__in=target_acct_ids,
            voucher__status__in=[Voucher.Status.POSTED, Voucher.Status.REVERSED],
        ).select_related("voucher", "account")

        if start_date:
            op = base_qs.filter(voucher__voucher_date__lt=start_date).aggregate(
                dr=Sum("debit"), cr=Sum("credit")
            )
            opening_bal = money((op["dr"] or 0) - (op["cr"] or 0))
            base_qs = base_qs.filter(voucher__voucher_date__gte=start_date)
        if end_date:
            base_qs = base_qs.filter(voucher__voucher_date__lte=end_date)

        all_lines = list(base_qs.order_by("voucher__voucher_date", "voucher__id", "line_no"))
        cust_ids = {ln.party_id for ln in all_lines if ln.party_type == "CUSTOMER" and ln.party_id}
        sup_ids = {ln.party_id for ln in all_lines if ln.party_type == "SUPPLIER" and ln.party_id}
        cust_map = {c.id: c.name for c in Customer.objects.filter(id__in=cust_ids)}
        sup_map = {s.id: s.name for s in Supplier.objects.filter(id__in=sup_ids)}
        model_map, receipt_map = _resolve_bike_models_for_vouchers(all_lines)
        gb_ids = {
            ln.voucher.source_id
            for ln in all_lines
            if ln.voucher.source_type == "GENERAL_BOOK" and ln.voucher.source_id
        }
        gb_name_map = {g.id: g.name for g in GeneralBookEntry.objects.filter(id__in=gb_ids)}

        running = opening_bal
        for ln in all_lines:
            v = ln.voucher
            running = money(running + (ln.debit - ln.credit))
            total_in += ln.debit
            total_out += ln.credit
            party_name = ""
            if ln.party_type == "CUSTOMER":
                party_name = cust_map.get(ln.party_id, "")
            elif ln.party_type == "SUPPLIER":
                party_name = sup_map.get(ln.party_id, "")
            elif v.source_type == "GENERAL_BOOK" and v.source_id in gb_name_map:
                party_name = gb_name_map[v.source_id]

            rows.append(
                {
                    "line": ln,
                    "party_name": party_name,
                    "receipt_no": receipt_map.get(v.id, ""),
                    "bike_model": model_map.get(v.id, ""),
                    "bank_name": bank_label_by_acct.get(ln.account_id, ln.account.name),
                    "running_balance": running,
                }
            )
        closing_bal = running

    return render(
        request,
        "web/reports/bank_ledger.html",
        {
            "bank_accounts": bank_accounts,
            "selected": selected,
            "is_all": is_all,
            "rows": rows,
            "opening_balance": opening_bal,
            "closing_balance": closing_bal,
            "total_in": money(total_in),
            "total_out": money(total_out),
            "start_date": start_date,
            "end_date": end_date,
        },
    )


@login_required
def ledger(request):
    accounts = list(Account.objects.filter(is_postable=True).order_by("code"))
    acct_param = request.GET.get("account", "").strip()
    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")
    show_empty = request.GET.get("show_empty") == "1"

    is_all = acct_param.upper() == "ALL"
    selected = None
    data = None
    all_ledgers = []
    all_total_dr = Decimal("0.00")
    all_total_cr = Decimal("0.00")

    if is_all:
        for acct in accounts:
            acct_data = account_ledger_data(acct, start_date=start_date, end_date=end_date)
            has_activity = bool(
                acct_data["rows"]
                or acct_data["opening_balance"] != 0
                or acct_data["closing_balance"] != 0
            )
            if not has_activity and not show_empty:
                continue
            dr_sum = money(sum((r["line"].debit for r in acct_data["rows"]), Decimal("0.00")))
            cr_sum = money(sum((r["line"].credit for r in acct_data["rows"]), Decimal("0.00")))
            all_total_dr += dr_sum
            all_total_cr += cr_sum
            all_ledgers.append(
                {
                    "data": acct_data,
                    "total_debit": dr_sum,
                    "total_credit": cr_sum,
                }
            )
    else:
        if acct_param.isdigit():
            selected = next((a for a in accounts if str(a.id) == acct_param), None)
        if selected is None and accounts:
            selected = accounts[0]
        data = account_ledger_data(selected, start_date=start_date, end_date=end_date) if selected else None

    return render(
        request,
        "web/reports/ledger.html",
        {
            "accounts": accounts,
            "selected": selected,
            "is_all": is_all,
            "show_empty": show_empty,
            "data": data,
            "all_ledgers": all_ledgers,
            "all_total_debit": money(all_total_dr),
            "all_total_credit": money(all_total_cr),
            "all_balanced": money(all_total_dr) == money(all_total_cr),
            "start_date": start_date,
            "end_date": end_date,
        },
    )


# ---------------------------------------------------------------------------
# Motorcycles & Reservations
# ---------------------------------------------------------------------------


@login_required
def motorcycle_lookup_by_chassis(request):
    """JSON lookup to autofill New Sale vehicle details by chassis number."""
    chassis = request.GET.get("chassis", "").strip().upper()
    if not chassis:
        return JsonResponse({"found": False, "error": "Enter a chassis number."}, status=400)

    mc = (
        Motorcycle.objects.select_related("variant__model__brand")
        .filter(chassis_number__iexact=chassis)
        .first()
    )
    if not mc:
        return JsonResponse({"found": False, "error": f"No motorcycle found with chassis '{chassis}'."}, status=404)

    active_res = None
    if mc.status == Motorcycle.Status.RESERVED:
        active_res = (
            mc.reservations.select_related("customer")
            .filter(status=MotorcycleReservation.Status.ACTIVE)
            .first()
        )

    return JsonResponse(
        {
            "found": True,
            "id": mc.id,
            "internal_id": mc.internal_id,
            "chassis_number": mc.chassis_number,
            "engine_number": mc.engine_number,
            "model": f"{mc.variant.model.brand.name} {mc.variant.model.name} {mc.variant.name}",
            "color": mc.color,
            "year": mc.variant.model_year,
            "status": mc.status,
            "available": mc.status in (Motorcycle.Status.IN_STOCK, Motorcycle.Status.RESERVED),
            "default_selling_price": str(mc.variant.default_selling_price),
            "reserved_customer": (
                {
                    "id": active_res.customer.id,
                    "name": active_res.customer.name,
                    "address": active_res.customer.address,
                    "cnic": active_res.customer.cnic,
                    "phone": active_res.customer.phone,
                    "deposit_remaining": str(active_res.deposit_remaining),
                }
                if active_res
                else None
            ),
        }
    )


@login_required
def spare_part_lookup(request):
    """Bidirectional JSON lookup: derive spare part name from code OR code from name."""
    code = request.GET.get("code", "").strip()
    name = request.GET.get("name", "").strip()
    if not code and not name:
        return JsonResponse({"found": False, "error": "Enter a spare part code or name."}, status=400)

    qs = SparePart.objects.select_related("uom", "category").filter(is_active=True)
    part = None
    if code:
        part = qs.filter(item_code__iexact=code).first()
    elif name:
        part = qs.filter(name__iexact=name).first()
        if part is None:
            matches = list(qs.filter(name__icontains=name)[:2])
            if len(matches) == 1:
                part = matches[0]

    if not part:
        query = code or name
        return JsonResponse(
            {"found": False, "error": f"No spare part found matching '{query}'."},
            status=404,
        )

    return JsonResponse(
        {
            "found": True,
            "id": part.id,
            "item_code": part.item_code,
            "name": part.name,
            "uom": part.uom.code,
            "category": part.category.name,
            "quantity_on_hand": str(part.quantity_on_hand),
            "quantity_available": str(part.quantity_available),
            "default_purchase_price": str(part.default_purchase_price),
            "default_selling_price": str(part.default_selling_price),
        }
    )


def _resolve_spare_part_from_post(
    request,
    *,
    allow_create: bool = False,
    default_cost: Decimal | None = None,
) -> SparePart:
    part_id = request.POST.get("spare_part_id", "").strip()
    code = request.POST.get("spare_part_code", "").strip().upper()
    name = request.POST.get("spare_part_name", "").strip()
    if part_id:
        return get_object_or_404(SparePart, pk=part_id)
    if code:
        part = SparePart.objects.filter(item_code__iexact=code).first()
        if part:
            return part
    if name:
        part = SparePart.objects.filter(name__iexact=name).first()
        if part:
            return part

    if allow_create and (code or name):
        from apps.spare_parts.models import PartCategory, UnitOfMeasure

        cat, _ = PartCategory.objects.get_or_create(name="General")
        uom, _ = UnitOfMeasure.objects.get_or_create(
            code="PCS", defaults={"name": "Pieces", "allow_decimal": False}
        )
        if not code:
            seq_n = SparePart.objects.count() + 1
            code = f"SP-{seq_n:04d}"
            while SparePart.objects.filter(item_code=code).exists():
                seq_n += 1
                code = f"SP-{seq_n:04d}"
        if not name:
            name = code
        return SparePart.objects.create(
            item_code=code,
            name=name,
            category=cat,
            uom=uom,
            default_purchase_price=money(default_cost) if default_cost is not None else Decimal("0.00"),
        )

    raise BusinessRuleError("Please enter or select a valid Spare Part code or name.")


@login_required
def motorcycles(request):
    q = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    qs = Motorcycle.objects.select_related(
        "variant__model__brand",
        "supplier",
        "sold_customer",
        "grn_line__grn",
        "grn_line__po_line__po",
    )
    if status:
        qs = qs.filter(status=status)
    if q:
        qs = qs.filter(
            Q(internal_id__icontains=q)
            | Q(chassis_number__icontains=q)
            | Q(engine_number__icontains=q)
            | Q(registration_number__icontains=q)
            | Q(variant__model__name__icontains=q)
            | Q(grn_line__grn__grn_number__icontains=q)
            | Q(grn_line__po_line__po__po_number__icontains=q)
            | Q(supplier__name__icontains=q)
        )
    in_stock_qs = qs.filter(status__in=[Motorcycle.Status.IN_STOCK, Motorcycle.Status.RESERVED])
    ctx = {
        "motorcycles": qs.order_by("-created_at", "-id")[:200],
        "statuses": Motorcycle.Status.choices,
        "selected_status": status,
        "q": q,
        "in_stock_count": qs.filter(status=Motorcycle.Status.IN_STOCK).count(),
        "total_count": qs.count(),
        "total_value": money(
            in_stock_qs.aggregate(s=Sum("acquisition_cost"))["s"] or Decimal("0.00")
        ),
    }
    if _is_htmx(request):
        return render(request, "web/partials/motorcycles_rows.html", ctx)
    return render(request, "web/motorcycles.html", ctx)


@login_required
def reservations(request):
    """Advance Booking Ledger: Customer + Bike + Cash/Bank deposit -> Complete to Sales Invoice."""
    if request.method == "POST":
        try:
            # Resolve motorcycle by ID or chassis number
            mc_id = request.POST.get("motorcycle_id", "").strip()
            chassis_in = request.POST.get("chassis_number", "").strip().upper()
            if mc_id:
                mc = get_object_or_404(Motorcycle, pk=mc_id)
            elif chassis_in:
                mc = Motorcycle.objects.filter(chassis_number__iexact=chassis_in).first()
                if not mc:
                    raise BusinessRuleError(f"No motorcycle found with chassis '{chassis_in}'.")
            else:
                raise BusinessRuleError("Please select an in-stock motorcycle.")

            payment_mode = request.POST.get("payment_mode", "CASH")
            if payment_mode == "CREDIT":
                party_id = request.POST.get("party_ledger_customer_id", "").strip()
                if party_id:
                    customer = get_object_or_404(Customer, pk=party_id)
                else:
                    customer = _resolve_or_create_customer(request)
                cb = None
            elif payment_mode == "BANK_TRANSFER":
                customer = _resolve_or_create_customer(request)
                cb_id = request.POST.get("bank_account_id") or request.POST.get("cash_bank_account_id")
                cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()
                if cb is None:
                    raise BusinessRuleError("No active Bank account configured.")
            else:
                customer = _resolve_or_create_customer(request)
                cb_id = request.POST.get("cash_account_id") or request.POST.get("cash_bank_account_id")
                cb = CashBankAccount.objects.filter(pk=cb_id).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
                if cb is None:
                    raise BusinessRuleError("No active Cash account configured.")

            deposit = Decimal(request.POST["deposit_amount"])
            res_date = parse_date(request.POST.get("reservation_date", "")) or date.today()
            res = reserve_motorcycle(
                motorcycle=mc,
                customer=customer,
                deposit_amount=deposit,
                cash_bank_account=cb,
                reservation_date=res_date,
                actor=request.user,
                notes=request.POST.get("notes", ""),
            )
            if cb is None:
                ledger_name = f"{customer.name}'s Party Ledger"
            elif cb.kind == CashBankAccount.Kind.BANK:
                ledger_name = f"{cb.bank_name or cb.display_name} (Bank Transfer Ledger)"
            else:
                ledger_name = f"{cb.display_name} (Cash Ledger)"
            messages.success(
                request,
                f"Advance booking {res.reservation_number} saved — PKR {res.deposit_amount:,.2f} recorded in {ledger_name}.",
            )
        except (BusinessRuleError, ValueError, KeyError) as exc:
            messages.error(request, str(exc))
        return redirect("web:reservations")

    status_filter = request.GET.get("status", "").strip().upper()
    res_qs = MotorcycleReservation.objects.select_related(
        "motorcycle__variant__model__brand",
        "customer",
        "receipt_voucher",
        "refund_voucher",
        "converted_invoice",
    ).prefetch_related("receipt_voucher__lines__account__cash_bank_profile")
    if status_filter in ("ACTIVE", "CONVERTED", "CANCELLED"):
        res_qs = res_qs.filter(status=status_filter)

    rows = []
    total_active_deposits = Decimal("0.00")
    for r in res_qs[:150]:
        pay_account = None
        is_credit_booking = False
        if r.receipt_voucher_id:
            for vl in r.receipt_voucher.lines.all():
                if vl.debit > 0:
                    if hasattr(vl.account, "cash_bank_profile"):
                        pay_account = vl.account.cash_bank_profile
                    elif vl.account.system_role == Account.SystemRole.AR:
                        is_credit_booking = True
                    break
        if r.status == MotorcycleReservation.Status.ACTIVE:
            total_active_deposits += r.deposit_remaining
        rows.append({"res": r, "pay_account": pay_account, "is_credit_booking": is_credit_booking})

    return render(
        request,
        "web/reservations.html",
        {
            "rows": rows,
            "status_filter": status_filter,
            "total_active_deposits": money(total_active_deposits),
            "available_motorcycles": Motorcycle.objects.filter(
                status=Motorcycle.Status.IN_STOCK
            ).select_related("variant__model__brand"),
            "customers": Customer.objects.filter(is_active=True).order_by("name"),
            "cash_accounts": CashBankAccount.objects.filter(
                kind=CashBankAccount.Kind.CASH, is_active=True
            ),
            "bank_accounts": CashBankAccount.objects.filter(
                kind=CashBankAccount.Kind.BANK, is_active=True
            ),
            "cash_bank_accounts": CashBankAccount.objects.filter(is_active=True),
            "today": date.today().isoformat(),
            "is_admin_role": request.user.is_admin_role,
            "ar_acct": Account.objects.filter(system_role=Account.SystemRole.AR).first(),
        },
    )


@login_required
def reservation_complete(request, pk: int):
    """Complete an advance booking by converting it into a posted Sales Invoice (Sales Ledger)."""
    if request.method != "POST":
        return redirect("web:reservations")

    res = get_object_or_404(
        MotorcycleReservation.objects.select_related("motorcycle__variant__model__brand", "customer"),
        pk=pk,
    )
    try:
        inv_date = parse_date(request.POST.get("invoice_date", "")) or date.today()
        sale_type = request.POST.get("sale_type", SalesInvoice.SaleType.CASH)
        tax_rate = Decimal(request.POST.get("sales_tax_rate") or "18")
        nev_rate = Decimal(request.POST.get("nev_rate") or "1")
        discount_incl = money(request.POST.get("discount_amount") or "0")
        incl_gross = Decimal(request.POST.get("incl_sales_tax") or "0")

        calc = _calc_tax_inclusive(
            incl_gross=incl_gross,
            discount_incl=discount_incl,
            tax_rate_pct=tax_rate,
            nev_rate_pct=nev_rate,
        )

        cb = None
        if sale_type == SalesInvoice.SaleType.CASH:
            cb_id = request.POST.get("cash_bank_account_id")
            cb = CashBankAccount.objects.filter(pk=cb_id).first() if cb_id else None
            if cb is None:
                cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
        elif sale_type == SalesInvoice.SaleType.BANK_TRANSFER:
            cb_id = request.POST.get("bank_account_id")
            cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
            if cb is None:
                cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()

        mc = res.motorcycle
        with transaction.atomic():
            inv = SalesInvoice.objects.create(
                invoice_number=next_document_number(DocumentSequence.DocType.INV, doc_date=inv_date),
                customer=res.customer,
                invoice_to_name=request.POST.get("invoice_to_name", "").strip(),
                invoice_to_cnic=request.POST.get("invoice_to_cnic", "").strip(),
                invoice_to_phone=request.POST.get("invoice_to_phone", "").strip(),
                invoice_to_address=request.POST.get("invoice_to_address", "").strip(),
                invoice_date=inv_date,
                due_date=inv_date,
                sale_type=sale_type,
                nev_amount=calc["nev_amount"],
                notes=request.POST.get("notes", "") or f"Completed from Advance Booking {res.reservation_number}",
                created_by=request.user,
            )
            SalesInvoiceLine.objects.create(
                invoice=inv,
                line_type=SalesInvoiceLine.LineType.MOTORCYCLE,
                motorcycle=mc,
                reservation=res,
                description=(
                    f"{mc.variant.model} {mc.variant.name} ({mc.variant.model_year}) "
                    f"| Color: {mc.color} | EN: {mc.engine_number} | CH: {mc.chassis_number}"
                ),
                qty=Decimal("1.000"),
                unit_price=calc["excl_gross"],
                discount_amount=calc["disc_excl"],
                tax_amount=calc["sales_tax"],
                line_total=calc["net_incl"],
            )
            post_sales_invoice(inv, actor=request.user, cash_bank_account=cb)

        messages.success(
            request,
            f"Advance booking {res.reservation_number} completed! Added to Sales Invoices as {inv.invoice_number} (deposit PKR {res.deposit_amount:,.2f} applied).",
        )
        return redirect("web:invoice_detail", pk=inv.pk)
    except Exception as exc:
        messages.error(request, str(exc))
        return redirect("web:reservations")


@login_required
def reservation_cancel(request, pk: int):
    if request.method == "POST":
        res = get_object_or_404(MotorcycleReservation, pk=pk)
        try:
            cb_id = request.POST.get("cash_bank_account_id", "").strip()
            cb = get_object_or_404(CashBankAccount, pk=cb_id) if cb_id else None
            reason = request.POST.get("reason", "Customer requested cancellation").strip()
            cancel_reservation(
                res,
                cash_bank_account=cb,
                refund_date=date.today(),
                reason=reason,
                actor=request.user,
            )
            messages.success(
                request,
                f"Booking {res.reservation_number} cancelled, advance reversed/refunded, and motorcycle released.",
            )
        except BusinessRuleError as exc:
            messages.error(request, str(exc))
    return redirect("web:reservations")


@login_required
def reservation_edit(request, pk: int):
    """Update an Advance Booking's customer details, expiry date, notes, or status."""
    res = get_object_or_404(
        MotorcycleReservation.objects.select_related("customer", "motorcycle", "receipt_voucher"),
        pk=pk,
    )
    if request.method == "POST":
        try:
            cust_name = request.POST.get("customer_name", "").strip()
            cust_mobile = request.POST.get("customer_mobile", "").strip()
            cust_cnic = request.POST.get("customer_cnic", "").strip()
            cust_addr = request.POST.get("customer_address", "").strip()
            expires_raw = request.POST.get("expires_at", "").strip()
            expires_at = parse_date(expires_raw) if expires_raw else None
            notes = request.POST.get("notes", "").strip()
            new_status = request.POST.get("status", res.status).strip()
            reason = request.POST.get("reason", "").strip()

            if not cust_name:
                raise BusinessRuleError("Customer name is required.")
            if not cust_mobile:
                raise BusinessRuleError("Customer mobile number is required.")

            with transaction.atomic():
                cust = res.customer
                cust.name = cust_name
                cust.phone = cust_mobile
                cust.cnic = cust_cnic
                cust.address = cust_addr
                cust.save(update_fields=["name", "phone", "cnic", "address"])

                res.expires_at = expires_at
                if notes:
                    res.cancel_reason = notes
                    res.save(update_fields=["expires_at", "cancel_reason"])
                else:
                    res.save(update_fields=["expires_at"])

                if new_status != res.status:
                    if res.status == MotorcycleReservation.Status.ACTIVE and new_status == MotorcycleReservation.Status.CANCELLED:
                        cb = None
                        if res.receipt_voucher_id:
                            cb_acct_ids = set(
                                CashBankAccount.objects.values_list("account_id", flat=True)
                            )
                            vline = (
                                res.receipt_voucher.lines.filter(
                                    debit__gt=0, account_id__in=cb_acct_ids
                                ).first()
                            )
                            if vline:
                                cb = CashBankAccount.objects.filter(account_id=vline.account_id).first()
                        cancel_reservation(
                            res,
                            cash_bank_account=cb,
                            refund_date=date.today(),
                            reason=reason or "Cancelled via booking edit",
                            actor=request.user,
                        )
                        messages.success(
                            request,
                            f"Booking {res.reservation_number} updated & marked CANCELLED (deposit refunded & bike released).",
                        )
                        return redirect("web:reservations")
                    elif res.status == MotorcycleReservation.Status.ACTIVE and new_status == MotorcycleReservation.Status.CONVERTED:
                        raise BusinessRuleError(
                            "To mark a booking as COMPLETED, click 'Complete Sale' so its Sales Invoice and double-entry posting are generated properly."
                        )
                    else:
                        raise BusinessRuleError(
                            f"Cannot change status directly from {res.status} to {new_status} (accounting vouchers are immutable)."
                        )

            messages.success(request, f"Updated booking {res.reservation_number} successfully.")
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:reservations")


@login_required
def reservation_delete(request, pk: int):
    """Delete a booking (refunds & releases bike if ACTIVE; protects CONVERTED bookings tied to invoices)."""
    from django.db.models import ProtectedError

    res = get_object_or_404(MotorcycleReservation, pk=pk)
    if request.method == "POST":
        res_no = res.reservation_number
        if res.status == MotorcycleReservation.Status.CONVERTED or res.converted_invoice_id:
            messages.error(
                request,
                f"Booking {res_no} is already COMPLETED and linked to a Sales Invoice, so it cannot be deleted.",
            )
            return redirect("web:reservations")
        try:
            with transaction.atomic():
                if res.status == MotorcycleReservation.Status.ACTIVE:
                    cb = None
                    if res.receipt_voucher_id:
                        cb_acct_ids = set(
                            CashBankAccount.objects.values_list("account_id", flat=True)
                        )
                        vline = res.receipt_voucher.lines.filter(
                            debit__gt=0, account_id__in=cb_acct_ids
                        ).first()
                        if vline:
                            cb = CashBankAccount.objects.filter(account_id=vline.account_id).first()
                    cancel_reservation(
                        res,
                        cash_bank_account=cb,
                        refund_date=date.today(),
                        reason=f"Deleted booking {res_no}",
                        actor=request.user,
                    )
                res.delete()
            messages.success(
                request,
                f"Deleted booking {res_no} (if it was active, the advance was refunded and the motorcycle released).",
            )
        except ProtectedError:
            messages.error(
                request,
                f"Booking {res_no} is referenced by another posted document and cannot be deleted.",
            )
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:reservations")


# ---------------------------------------------------------------------------
# Spare Parts (FIFO)
# ---------------------------------------------------------------------------


@login_required
def spare_parts(request):
    q = request.GET.get("q", "").strip()
    low_only = request.GET.get("low_only") == "1"
    qs = SparePart.objects.select_related("category", "uom").prefetch_related(
        "fifo_layers", "compatibilities__model__brand"
    )
    if q:
        qs = qs.filter(
            Q(item_code__icontains=q)
            | Q(name__icontains=q)
            | Q(compatibilities__model__name__icontains=q)
            | Q(compatibilities__brand__name__icontains=q)
        ).distinct()
    if low_only:
        qs = qs.filter(quantity_on_hand__lte=F("reorder_level") + F("quantity_reserved"))

    parts = []
    grand_value = Decimal("0.00")
    for p in qs.order_by("item_code")[:200]:
        val = money(
            sum(
                (ly.remaining_qty * ly.unit_cost for ly in p.fifo_layers.all() if ly.remaining_qty > 0),
                Decimal("0.00"),
            )
        )
        grand_value += val
        parts.append({"part": p, "fifo_value": val})

    ctx = {
        "parts": parts,
        "grand_value": grand_value,
        "q": q,
        "low_only": low_only,
    }
    if _is_htmx(request):
        return render(request, "web/partials/spare_parts_rows.html", ctx)
    return render(request, "web/spare_parts.html", ctx)


# ---------------------------------------------------------------------------
# Purchasing (GRN & Supplier Bills)
# ---------------------------------------------------------------------------


@login_required
def po_list(request):
    """List Purchase Orders with per-line status, received qty, GRN trace, and stock links."""
    from urllib.parse import urlencode

    from apps.purchasing.models import PurchaseOrder

    filter_type = request.GET.get("type", "all").strip().lower()
    filter_status = request.GET.get("status", "all").strip().lower()

    base_qs = (
        PurchaseOrder.objects.select_related("supplier", "created_by", "cash_bank_account", "voucher")
        .prefetch_related(
            "lines__variant__model__brand",
            "lines__spare_part__uom",
            "lines__grn_lines__grn",
        )
        .order_by("order_date", "id")
    )
    if filter_type == "bike":
        base_qs = base_qs.filter(lines__item_type="MOTORCYCLE_VARIANT").distinct()
    elif filter_type == "spare_part":
        base_qs = base_qs.filter(lines__item_type="SPARE_PART").distinct()

    all_count = base_qs.count()
    completed_count = base_qs.filter(status=PurchaseOrder.Status.COMPLETED).count()
    open_count = base_qs.filter(
        status__in=[PurchaseOrder.Status.APPROVED, PurchaseOrder.Status.PARTIALLY_RECEIVED]
    ).count()

    qs = base_qs
    if filter_status == "completed":
        qs = qs.filter(status=PurchaseOrder.Status.COMPLETED)
    elif filter_status == "open":
        qs = qs.filter(
            status__in=[PurchaseOrder.Status.APPROVED, PurchaseOrder.Status.PARTIALLY_RECEIVED]
        )

    records = []
    for po in qs:
        lines = list(po.lines.all())
        line_items = []
        grn_numbers = []
        has_bike = False
        for ln in lines:
            rem = ln.ordered_qty - ln.received_qty
            if rem <= 0:
                line_status = "COMPLETED"
            elif ln.received_qty > 0:
                line_status = "PARTIAL"
            else:
                line_status = "PENDING"

            receive_url = ""
            if rem > 0 and po.status != PurchaseOrder.Status.CANCELLED:
                if ln.item_type == "MOTORCYCLE_VARIANT" and ln.variant_id:
                    receive_url = reverse("web:po_receive") + "?" + urlencode(
                        {
                            "supplier_id": po.supplier_id,
                            "item_type": "MOTORCYCLE_VARIANT",
                            "variant_id": ln.variant_id,
                            "qty": int(rem),
                        }
                    )
                elif ln.spare_part_id:
                    receive_url = reverse("web:po_receive") + "?" + urlencode(
                        {
                            "supplier_id": po.supplier_id,
                            "item_type": "SPARE_PART",
                            "spare_part_id": ln.spare_part_id,
                            "spare_part_code": ln.spare_part.item_code,
                            "qty": str(rem.normalize()),
                        }
                    )

            if ln.item_type == "MOTORCYCLE_VARIANT":
                has_bike = True
            for gl in ln.grn_lines.all():
                if gl.grn.grn_number not in grn_numbers:
                    grn_numbers.append(gl.grn.grn_number)

            line_items.append(
                {
                    "line": ln,
                    "line_total": money(ln.ordered_qty * ln.unit_price),
                    "remaining_qty": max(Decimal("0"), rem),
                    "line_status": line_status,
                    "receive_url": receive_url,
                }
            )
        ordered_total = sum((ln.ordered_qty for ln in lines), Decimal("0"))
        received_total = sum((ln.received_qty for ln in lines), Decimal("0"))
        records.append(
            {
                "po": po,
                "lines": line_items,
                "ordered_total": ordered_total,
                "received_total": received_total,
                "remaining_total": max(Decimal("0"), ordered_total - received_total),
                "grn_numbers": grn_numbers,
                "has_bike": has_bike,
            }
        )

    return render(
        request,
        "web/po_list.html",
        {
            "records": records,
            "filter_type": filter_type,
            "filter_status": filter_status,
            "all_count": all_count,
            "open_count": open_count,
            "completed_count": completed_count,
        },
    )


@login_required
def po_create(request):
    """Create a multi-line Purchase Order (Bikes or Spare Parts) with auto-generated PO #."""
    from apps.purchasing.models import PurchaseOrder, PurchaseOrderLine

    if request.method == "POST":
        try:
            supplier_id = request.POST.get("supplier_id", "").strip()
            if supplier_id and supplier_id != "__OTHER__":
                supplier = get_object_or_404(Supplier, pk=supplier_id)
            else:
                new_sup_name = request.POST.get("new_supplier_name", "").strip()
                new_sup_phone = request.POST.get("new_supplier_phone", "").strip()
                if not new_sup_name:
                    raise BusinessRuleError("Please select a supplier or enter the supplier name.")
                supplier = Supplier.objects.filter(name__iexact=new_sup_name).first()
                if not supplier:
                    seq_n = Supplier.objects.count() + 1
                    code = f"S-{seq_n:04d}"
                    while Supplier.objects.filter(code=code).exists():
                        seq_n += 1
                        code = f"S-{seq_n:04d}"
                    supplier = Supplier.objects.create(
                        code=code, name=new_sup_name, phone=new_sup_phone or "0000-0000000"
                    )

            order_date = parse_date(request.POST.get("order_date", "")) or date.today()
            expected_date = parse_date(request.POST.get("expected_delivery_date", "") or "") or None
            order_type = request.POST.get("order_type", "MOTORCYCLE_VARIANT")
            notes = request.POST.get("notes", "").strip()

            qtys = request.POST.getlist("line_qty")
            prices = request.POST.getlist("line_unit_price")

            line_specs = []
            grand_total = Decimal("0.00")

            if order_type == "MOTORCYCLE_VARIANT":
                variant_ids = request.POST.getlist("line_variant_id")
                for idx in range(len(variant_ids)):
                    vid = variant_ids[idx].strip()
                    if not vid:
                        continue
                    qty = Decimal(qtys[idx] or "0")
                    price = money(Decimal(prices[idx] or "0"))
                    if qty <= 0 or qty != int(qty):
                        raise BusinessRuleError(f"Row #{idx + 1}: Bike quantity must be a whole number ≥ 1.")
                    variant = get_object_or_404(MotorcycleVariant, pk=vid)
                    grand_total += money(qty * price)
                    line_specs.append(
                        {
                            "item_type": PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT,
                            "variant": variant,
                            "spare_part": None,
                            "ordered_qty": qty,
                            "unit_price": price,
                            "description": str(variant),
                        }
                    )
            else:
                part_codes = request.POST.getlist("line_part_code")
                part_names = request.POST.getlist("line_part_name")
                for idx in range(max(len(part_codes), len(part_names))):
                    code = part_codes[idx].strip().upper() if idx < len(part_codes) else ""
                    pname = part_names[idx].strip() if idx < len(part_names) else ""
                    if not code and not pname:
                        continue
                    qty = Decimal(qtys[idx] or "0")
                    price = money(Decimal(prices[idx] or "0"))
                    if qty <= 0:
                        raise BusinessRuleError(f"Row #{idx + 1}: Quantity must be greater than zero.")
                    part = None
                    if code:
                        part = SparePart.objects.filter(item_code__iexact=code).first()
                    if part is None and pname:
                        part = SparePart.objects.filter(name__iexact=pname).first()
                    if part is None:
                        from apps.spare_parts.models import PartCategory, UnitOfMeasure

                        cat, _ = PartCategory.objects.get_or_create(name="General")
                        uom, _ = UnitOfMeasure.objects.get_or_create(
                            code="PCS", defaults={"name": "Pieces", "allow_decimal": False}
                        )
                        if not code:
                            seq_n = SparePart.objects.count() + 1
                            code = f"SP-{seq_n:04d}"
                            while SparePart.objects.filter(item_code=code).exists():
                                seq_n += 1
                                code = f"SP-{seq_n:04d}"
                        part = SparePart.objects.create(
                            item_code=code,
                            name=pname or code,
                            category=cat,
                            uom=uom,
                            default_purchase_price=price,
                        )
                    grand_total += money(qty * price)
                    line_specs.append(
                        {
                            "item_type": PurchaseOrderLine.ItemType.SPARE_PART,
                            "variant": None,
                            "spare_part": part,
                            "ordered_qty": qty,
                            "unit_price": price,
                            "description": f"{part.item_code} - {part.name}",
                        }
                    )

            if not line_specs:
                raise BusinessRuleError("Add at least one item line to the order.")

            payment_mode = request.POST.get("payment_mode", PurchaseOrder.PaymentMode.CREDIT).strip()
            if payment_mode not in dict(PurchaseOrder.PaymentMode.choices):
                raise BusinessRuleError("Please choose a valid payment source (Cash, Credit, or Bank Transfer).")

            cb = None
            if payment_mode == PurchaseOrder.PaymentMode.CASH:
                cb_id = request.POST.get("cash_account_id", "").strip()
                cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.CASH).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
                if cb is None:
                    raise BusinessRuleError("No active Cash account configured.")
            elif payment_mode == PurchaseOrder.PaymentMode.BANK_TRANSFER:
                cb_id = request.POST.get("bank_account_id", "").strip()
                cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()
                if cb is None:
                    raise BusinessRuleError("No active Bank account configured.")

            from apps.purchasing.services import post_purchase_order_payment

            with transaction.atomic():
                po = PurchaseOrder.objects.create(
                    po_number=next_document_number(DocumentSequence.DocType.PO, doc_date=order_date),
                    supplier=supplier,
                    order_date=order_date,
                    expected_delivery_date=expected_date,
                    status=PurchaseOrder.Status.APPROVED,
                    payment_mode=payment_mode,
                    cash_bank_account=cb,
                    total_amount=money(grand_total),
                    notes=notes,
                    created_by=request.user,
                    approved_by=request.user,
                )
                for spec in line_specs:
                    PurchaseOrderLine.objects.create(po=po, **spec)
                if payment_mode in (PurchaseOrder.PaymentMode.CASH, PurchaseOrder.PaymentMode.BANK_TRANSFER):
                    post_purchase_order_payment(po, actor=request.user, cash_bank_account=cb)

            total_qty = sum((s["ordered_qty"] for s in line_specs), Decimal("0"))
            if payment_mode == PurchaseOrder.PaymentMode.CASH and cb:
                pay_note = f" Paid PKR {grand_total:,.2f} from {cb.display_name} (Cash Ledger & {supplier.name}'s Party Ledger)."
            elif payment_mode == PurchaseOrder.PaymentMode.BANK_TRANSFER and cb:
                bank_label = cb.bank_name or cb.display_name
                pay_note = f" Paid PKR {grand_total:,.2f} via {bank_label} (Bank Transfer Ledger & {supplier.name}'s Party Ledger)."
            else:
                pay_note = f" Placed on Credit (Supplier Party Ledger updates on GRN receipt)."
            messages.success(
                request,
                f"Order {po.po_number} placed with {supplier.name} — {total_qty} unit(s), Total PKR {grand_total:,.2f}.{pay_note}",
            )
            if request.POST.get("print_after_save") == "1":
                return redirect(reverse("web:po_detail", args=[po.pk]) + "?print=1")
            return redirect("web:po_list")
        except Exception as exc:
            messages.error(request, str(exc))

    # Next PO preview
    today = date.today()
    start_year = today.year if today.month >= 7 else today.year - 1
    fy_tag = f"{str(start_year)[-2:]}{str(start_year + 1)[-2:]}"
    seq = DocumentSequence.objects.filter(
        doc_type=DocumentSequence.DocType.PO,
        fiscal_year__start_date__lte=today,
        fiscal_year__end_date__gte=today,
    ).first()
    po_preview = f"PO-{fy_tag}-{str(seq.next_number if seq else 1).zfill(seq.padding if seq else 6)}"

    return render(
        request,
        "web/po_form.html",
        {
            "po_preview": po_preview,
            "suppliers": Supplier.objects.filter(is_active=True).order_by("name"),
            "variants": MotorcycleVariant.objects.filter(is_active=True).select_related("model__brand"),
            "spare_parts": SparePart.objects.filter(is_active=True).order_by("item_code"),
            "cash_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True),
            "bank_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True),
            "today": today.isoformat(),
        },
    )


@login_required
def po_detail(request, pk: int):
    """Saved Purchase Order detail & print slip showing only filled fields and figures."""
    from apps.purchasing.models import PurchaseOrder

    po = get_object_or_404(
        PurchaseOrder.objects.select_related("supplier", "created_by", "cash_bank_account", "voucher")
        .prefetch_related("lines__variant__model__brand", "lines__spare_part__uom"),
        pk=pk,
    )
    raw_lines = list(po.lines.all())
    lines = []
    has_bike = False
    total_qty = Decimal("0")
    for ln in raw_lines:
        if ln.item_type == "MOTORCYCLE_VARIANT":
            has_bike = True
        total_qty += ln.ordered_qty
        lines.append(
            {
                "line": ln,
                "line_total": money(ln.ordered_qty * ln.unit_price),
            }
        )
    return render(
        request,
        "web/po_detail.html",
        {
            "po": po,
            "lines": lines,
            "has_bike": has_bike,
            "total_qty": total_qty,
            "auto_print": request.GET.get("print") == "1",
        },
    )


@login_required
def variant_price_lookup(request):
    """Look up a motorcycle variant's latest unit price from DB for autofill on PO creation.

    Priority for an existing supplier:
      1. Latest Purchase Order line price for this supplier + variant
      2. Latest GRN provisional unit cost for this supplier + variant
      3. Variant's saved default price (if > 0)
    For supplier == "__OTHER__", returns manual mode so the user enters unit price themselves.
    """
    from apps.purchasing.models import PurchaseOrderLine

    supplier_id = request.GET.get("supplier_id", "").strip()
    variant_id = request.GET.get("variant_id", "").strip()
    if supplier_id == "__OTHER__":
        return JsonResponse({"found": False, "source": "manual", "unit_price": ""})
    if not variant_id or not variant_id.isdigit():
        return JsonResponse({"found": False, "error": "Invalid variant ID."}, status=400)

    variant = get_object_or_404(MotorcycleVariant, pk=int(variant_id))

    if supplier_id.isdigit():
        sid = int(supplier_id)
        last_po_line = (
            PurchaseOrderLine.objects.filter(
                po__supplier_id=sid,
                variant_id=variant.id,
                item_type=PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT,
            )
            .select_related("po")
            .order_by("-po__order_date", "-po__id", "-id")
            .first()
        )
        if last_po_line is not None and last_po_line.unit_price > 0:
            return JsonResponse(
                {
                    "found": True,
                    "source": "po",
                    "label": f"From {last_po_line.po.po_number}",
                    "unit_price": str(money(last_po_line.unit_price)),
                }
            )

        last_grn_line = (
            GRNLine.objects.filter(
                grn__supplier_id=sid,
                variant_id=variant.id,
                item_type=GRNLine.ItemType.MOTORCYCLE_VARIANT,
            )
            .select_related("grn")
            .order_by("-grn__receipt_date", "-grn__id", "-id")
            .first()
        )
        if last_grn_line is not None and last_grn_line.provisional_unit_cost > 0:
            return JsonResponse(
                {
                    "found": True,
                    "source": "grn",
                    "label": f"From {last_grn_line.grn.grn_number}",
                    "unit_price": str(money(last_grn_line.provisional_unit_cost)),
                }
            )

    if variant.default_selling_price and variant.default_selling_price > 0:
        return JsonResponse(
            {
                "found": True,
                "source": "model_default",
                "label": "From model price",
                "unit_price": str(money(variant.default_selling_price)),
            }
        )

    return JsonResponse({"found": False, "source": "none", "unit_price": ""})


@login_required
def po_allocation_preview(request):
    """JSON preview showing FIFO oldest-order-first price allocation for receiving."""
    from apps.purchasing.services import preview_fifo_po_allocation

    supplier_id = request.GET.get("supplier_id", "").strip()
    item_type = request.GET.get("item_type", "MOTORCYCLE_VARIANT").strip()
    qty_raw = request.GET.get("qty", "0").strip()
    try:
        qty = Decimal(qty_raw)
        if qty <= 0:
            return JsonResponse({"ok": False, "error": "Quantity must be positive."}, status=400)
        supplier = get_object_or_404(Supplier, pk=supplier_id)
        if item_type == "MOTORCYCLE_VARIANT":
            variant = get_object_or_404(MotorcycleVariant, pk=request.GET.get("variant_id"))
            result = preview_fifo_po_allocation(
                supplier=supplier, item_type=item_type, variant=variant, qty=qty
            )
        else:
            part = None
            pid = request.GET.get("spare_part_id", "").strip()
            pcode = request.GET.get("spare_part_code", "").strip()
            if pid:
                part = get_object_or_404(SparePart, pk=pid)
            elif pcode:
                part = SparePart.objects.filter(item_code__iexact=pcode).first()
            if not part:
                return JsonResponse({"ok": False, "error": "Select a valid spare part."}, status=404)
            result = preview_fifo_po_allocation(
                supplier=supplier, item_type=item_type, spare_part=part, qty=qty
            )

        return JsonResponse(
            {
                "ok": True,
                "sufficient": result["sufficient"],
                "total_available": str(result["total_available"]),
                "shortage": str(result["shortage"]),
                "total_qty": str(result["total_qty"]),
                "total_amount": str(result["total_amount"]),
                "slices": [
                    {
                        "po_number": s["po_number"],
                        "order_date": s["order_date"],
                        "qty": str(s["qty"]),
                        "unit_price": str(s["unit_price"]),
                        "subtotal": str(s["subtotal"]),
                        "line_remaining_after": str(s["line_remaining_after"]),
                    }
                    for s in result["slices"]
                ],
            }
        )
    except Exception as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)


@login_required
def po_receive(request):
    """Receive bikes or spare parts FIFO across open Purchase Orders -> posts to Supplier Ledger."""
    from apps.purchasing.services import receive_against_open_orders

    if request.method == "POST":
        try:
            supplier = get_object_or_404(Supplier, pk=request.POST["supplier_id"])
            receipt_date = parse_date(request.POST.get("receipt_date", "")) or date.today()
            item_type = request.POST.get("item_type", "MOTORCYCLE_VARIANT")
            delivery_note_ref = request.POST.get("delivery_note_ref", "").strip()
            notes = request.POST.get("notes", "").strip()

            if item_type == "MOTORCYCLE_VARIANT":
                variant = get_object_or_404(MotorcycleVariant, pk=request.POST["variant_id"])
                qty = int(request.POST.get("qty") or "0")
                if qty < 1:
                    raise BusinessRuleError("Number of bikes received must be at least 1.")
                colors = request.POST.getlist("bike_color")
                chassis_list = request.POST.getlist("bike_chassis")
                engine_list = request.POST.getlist("bike_engine")
                w_provider = request.POST.get("warranty_provider", "").strip()
                unit_specs = [
                    {
                        "color": colors[i].strip() if i < len(colors) else "",
                        "chassis_number": chassis_list[i].strip() if i < len(chassis_list) else "",
                        "engine_number": engine_list[i].strip() if i < len(engine_list) else "",
                        "warranty_provider": w_provider,
                    }
                    for i in range(qty)
                ]
                grn, summary = receive_against_open_orders(
                    supplier=supplier,
                    receipt_date=receipt_date,
                    item_type="MOTORCYCLE_VARIANT",
                    variant=variant,
                    motorcycle_units=unit_specs,
                    delivery_note_ref=delivery_note_ref,
                    notes=notes,
                    actor=request.user,
                )
            else:
                part = _resolve_spare_part_from_post(request)
                qty_dec = Decimal(request.POST.get("sp_qty") or "0")
                grn, summary = receive_against_open_orders(
                    supplier=supplier,
                    receipt_date=receipt_date,
                    item_type="SPARE_PART",
                    spare_part=part,
                    qty=qty_dec,
                    delivery_note_ref=delivery_note_ref,
                    notes=notes,
                    actor=request.user,
                )

            from apps.purchasing.models import PurchaseOrder

            total_val = sum((s["subtotal"] for s in summary), Decimal("0.00"))
            total_qty_rec = sum((s["qty"] for s in summary), Decimal("0"))
            po_numbers = list(dict.fromkeys(s["po_number"] for s in summary))
            po_statuses = {
                p.po_number: p.status
                for p in PurchaseOrder.objects.filter(po_number__in=po_numbers)
            }
            parts_txt = ", ".join(
                f"{s['qty']} from {s['po_number']} ({po_statuses.get(s['po_number'], '')}) @ PKR {s['unit_price']:,.2f}"
                for s in summary
            )
            stock_txt = (
                f"{int(total_qty_rec)} bike(s) added to Motorcycle Stock (IN_STOCK)"
                if item_type == "MOTORCYCLE_VARIANT"
                else f"{total_qty_rec} unit(s) added to Spare Parts Stock (FIFO)"
            )
            messages.success(
                request,
                f"GRN {grn.grn_number} posted — {stock_txt}. "
                f"Total PKR {total_val:,.2f} posted to {supplier.name}'s Party Ledger ({parts_txt}).",
            )
            return redirect("web:po_list")
        except Exception as exc:
            messages.error(request, str(exc))

    prefill_supplier_id = request.GET.get("supplier_id", "").strip()
    prefill_item_type = request.GET.get("item_type", "MOTORCYCLE_VARIANT").strip()
    if prefill_item_type not in ("MOTORCYCLE_VARIANT", "SPARE_PART"):
        prefill_item_type = "MOTORCYCLE_VARIANT"
    prefill_variant_id = request.GET.get("variant_id", "").strip()
    prefill_qty = request.GET.get("qty", "1").strip() or "1"
    prefill_sp_id = request.GET.get("spare_part_id", "").strip()
    prefill_sp_code = request.GET.get("spare_part_code", "").strip()
    prefill_sp_name = ""
    if prefill_sp_id:
        sp = SparePart.objects.filter(pk=prefill_sp_id).first()
        if sp:
            prefill_sp_code = sp.item_code
            prefill_sp_name = sp.name
    elif prefill_sp_code:
        sp = SparePart.objects.filter(item_code__iexact=prefill_sp_code).first()
        if sp:
            prefill_sp_id = str(sp.id)
            prefill_sp_code = sp.item_code
            prefill_sp_name = sp.name

    return render(
        request,
        "web/po_receive.html",
        {
            "suppliers": Supplier.objects.filter(is_active=True).order_by("name"),
            "variants": MotorcycleVariant.objects.filter(is_active=True).select_related("model__brand"),
            "spare_parts": SparePart.objects.filter(is_active=True).order_by("item_code"),
            "today": date.today().isoformat(),
            "prefill_supplier_id": prefill_supplier_id,
            "prefill_item_type": prefill_item_type,
            "prefill_variant_id": prefill_variant_id,
            "prefill_qty": prefill_qty,
            "prefill_sp_id": prefill_sp_id,
            "prefill_sp_code": prefill_sp_code,
            "prefill_sp_name": prefill_sp_name,
        },
    )


@login_required
def grn_list(request):
    filter_type = request.GET.get("type", "all").strip().lower()
    if filter_type not in ("all", "bike", "spare_part"):
        filter_type = "all"

    qs = (
        GoodsReceivedNote.objects.select_related("supplier", "po", "voucher")
        .prefetch_related(
            "lines__variant__model__brand",
            "lines__spare_part__uom",
            "lines__received_motorcycles",
        )
        .order_by("-receipt_date", "-id")
    )
    if filter_type == "bike":
        qs = qs.filter(lines__item_type=GRNLine.ItemType.MOTORCYCLE_VARIANT).distinct()
    elif filter_type == "spare_part":
        qs = qs.filter(lines__item_type=GRNLine.ItemType.SPARE_PART).distinct()

    records = []
    grand_total = Decimal("0.00")
    for grn in qs[:150]:
        mc_lines = []
        sp_lines = []
        grn_total = Decimal("0.00")
        for ln in grn.lines.all():
            line_total = money(ln.accepted_qty * ln.provisional_unit_cost)
            grn_total += line_total
            if ln.item_type == GRNLine.ItemType.MOTORCYCLE_VARIANT:
                mc_lines.append(
                    {
                        "line": ln,
                        "total": line_total,
                        "units": list(ln.received_motorcycles.all()),
                    }
                )
            else:
                sp_lines.append(
                    {
                        "line": ln,
                        "total": line_total,
                    }
                )
        grand_total += grn_total
        records.append(
            {
                "grn": grn,
                "mc_lines": mc_lines,
                "sp_lines": sp_lines,
                "total": money(grn_total),
            }
        )

    return render(
        request,
        "web/grn_list.html",
        {
            "records": records,
            "filter_type": filter_type,
            "grand_total": money(grand_total),
        },
    )


@login_required
def grn_create(request):
    if request.method == "POST":
        try:
            supplier_id = request.POST.get("supplier_id", "").strip()
            if supplier_id and supplier_id != "__OTHER__":
                supplier = get_object_or_404(Supplier, pk=supplier_id)
            else:
                new_sup_name = request.POST.get("new_supplier_name", "").strip()
                new_sup_phone = request.POST.get("new_supplier_phone", "").strip()
                if not new_sup_name:
                    raise BusinessRuleError("Please select a supplier or enter the supplier name for 'Other'.")
                existing_sup = Supplier.objects.filter(name__iexact=new_sup_name).first()
                if existing_sup:
                    supplier = existing_sup
                else:
                    seq_n = Supplier.objects.count() + 1
                    code = f"S-{seq_n:04d}"
                    while Supplier.objects.filter(code=code).exists():
                        seq_n += 1
                        code = f"S-{seq_n:04d}"
                    supplier = Supplier.objects.create(
                        code=code, name=new_sup_name, phone=new_sup_phone or "0000-0000000"
                    )

            receipt_date = parse_date(request.POST.get("receipt_date", "")) or date.today()
            item_type = request.POST["item_type"]
            unit_cost = Decimal(request.POST["unit_cost"])

            with transaction.atomic():
                grn = GoodsReceivedNote.objects.create(
                    grn_number=next_document_number(DocumentSequence.DocType.GRN, doc_date=receipt_date),
                    supplier=supplier,
                    receipt_date=receipt_date,
                    delivery_note_ref=request.POST.get("delivery_note_ref", ""),
                    notes=request.POST.get("notes", ""),
                    received_by=request.user,
                )
                if item_type in ("MOTORCYCLE_VARIANT", "MOTORCYCLE_BATCH"):
                    variant_id = request.POST.get("variant_id", "").strip()
                    if variant_id:
                        variant = get_object_or_404(MotorcycleVariant, pk=variant_id)
                    else:
                        from apps.motorcycles.models import MotorcycleBrand, MotorcycleModel

                        brand_name = request.POST.get("new_brand", "").strip() or "Honda"
                        model_name = request.POST.get("new_model", "").strip()
                        variant_name = request.POST.get("new_variant", "").strip() or "Standard"
                        year_raw = request.POST.get("model_year", "").strip()
                        if not model_name:
                            raise BusinessRuleError(
                                "Select an existing motorcycle model or enter a Model name."
                            )
                        model_year = int(year_raw) if year_raw else receipt_date.year
                        brand, _ = MotorcycleBrand.objects.get_or_create(name=brand_name)
                        model, _ = MotorcycleModel.objects.get_or_create(brand=brand, name=model_name)
                        inline_color = (
                            request.POST.get("color", "").strip()
                            or (request.POST.getlist("batch_color")[0].strip() if request.POST.getlist("batch_color") else "")
                        )
                        variant, _ = MotorcycleVariant.objects.get_or_create(
                            model=model,
                            name=variant_name,
                            model_year=model_year,
                            default_color=inline_color,
                        )

                    w_provider = request.POST.get("warranty_provider", "").strip()
                    w_start = parse_date(request.POST.get("warranty_start_date", "") or "") or None
                    w_end = parse_date(request.POST.get("warranty_end_date", "") or "") or None

                    if item_type == "MOTORCYCLE_BATCH":
                        batch_qty = int(request.POST.get("batch_qty") or "0")
                        if batch_qty < 1:
                            raise BusinessRuleError("Batch quantity must be at least 1.")
                        colors = request.POST.getlist("batch_color")
                        chassis_list = request.POST.getlist("batch_chassis")
                        engine_list = request.POST.getlist("batch_engine")
                        if not (len(colors) == len(chassis_list) == len(engine_list) == batch_qty):
                            raise BusinessRuleError(
                                f"Please fill details for all {batch_qty} motorcycle(s) in the batch."
                            )
                        unit_specs = []
                        seen_ch, seen_en = set(), set()
                        for idx in range(batch_qty):
                            c = colors[idx].strip()
                            ch = chassis_list[idx].strip().upper()
                            en = engine_list[idx].strip().upper()
                            if not c or not ch or not en:
                                raise BusinessRuleError(
                                    f"Unit #{idx + 1}: Color, Chassis Number, and Engine Number are required."
                                )
                            if ch in seen_ch:
                                raise BusinessRuleError(f"Duplicate chassis number in batch: {ch}")
                            if en in seen_en:
                                raise BusinessRuleError(f"Duplicate engine number in batch: {en}")
                            seen_ch.add(ch)
                            seen_en.add(en)
                            unit_specs.append(
                                {
                                    "color": c,
                                    "chassis_number": ch,
                                    "engine_number": en,
                                    "warranty_provider": w_provider,
                                    "warranty_start_date": w_start,
                                    "warranty_end_date": w_end,
                                }
                            )
                        qty_dec = Decimal(batch_qty)
                    else:
                        chassis = request.POST.get("chassis_number", "").strip()
                        engine = request.POST.get("engine_number", "").strip()
                        color = request.POST.get("color", "").strip()
                        if not chassis or not engine or not color:
                            raise BusinessRuleError(
                                "Chassis number, engine number, and color are required for a motorcycle."
                            )
                        unit_specs = [
                            {
                                "color": color,
                                "chassis_number": chassis,
                                "engine_number": engine,
                                "warranty_provider": w_provider,
                                "warranty_start_date": w_start,
                                "warranty_end_date": w_end,
                            }
                        ]
                        qty_dec = Decimal("1.000")

                    ln = GRNLine.objects.create(
                        grn=grn,
                        item_type=GRNLine.ItemType.MOTORCYCLE_VARIANT,
                        variant=variant,
                        received_qty=qty_dec,
                        accepted_qty=qty_dec,
                        provisional_unit_cost=unit_cost,
                    )
                    post_grn(
                        grn,
                        actor=request.user,
                        motorcycle_units_by_line={ln.id: unit_specs},
                    )
                    total_amt = money(qty_dec * unit_cost)
                    messages.success(
                        request,
                        f"GRN {grn.grn_number} posted — {int(qty_dec)} motorcycle(s), Total PKR {total_amt:,.2f} (Dr MC Inventory / Cr GRNI).",
                    )
                    return redirect("web:grn_list")
                else:
                    part = _resolve_spare_part_from_post(
                        request, allow_create=True, default_cost=unit_cost
                    )
                    qty = Decimal(request.POST["qty"])
                    GRNLine.objects.create(
                        grn=grn,
                        item_type=GRNLine.ItemType.SPARE_PART,
                        spare_part=part,
                        received_qty=qty,
                        accepted_qty=qty,
                        provisional_unit_cost=unit_cost,
                    )
                    post_grn(grn, actor=request.user)
                    total_amt = money(qty * unit_cost)
                    messages.success(
                        request,
                        f"GRN {grn.grn_number} posted — {qty} x {part.name}, Total PKR {total_amt:,.2f} (Dr SP Inventory / Cr GRNI).",
                    )
                    return redirect("web:grn_list")
        except Exception as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "web/grn_form.html",
        {
            "suppliers": Supplier.objects.filter(is_active=True),
            "variants": MotorcycleVariant.objects.filter(is_active=True).select_related("model__brand"),
            "spare_parts": SparePart.objects.filter(is_active=True),
            "today": date.today().isoformat(),
        },
    )


@login_required
def bill_list(request):
    bills = list(
        SupplierBill.objects.select_related("supplier", "voucher").order_by("-bill_date", "-id")[:100]
    )
    rows = [{"bill": b, "paid": get_bill_allocated_total(b.id)} for b in bills]
    return render(request, "web/bill_list.html", {"rows": rows})


# ---------------------------------------------------------------------------
# Sales Invoices
# ---------------------------------------------------------------------------


@login_required
def invoice_list(request):
    invoices = list(
        SalesInvoice.objects.select_related("customer", "voucher").order_by("-invoice_date", "-id")[:100]
    )
    rows = [{"invoice": inv, "paid": get_invoice_allocated_total(inv.id)} for inv in invoices]
    return render(request, "web/invoice_list.html", {"rows": rows})


def _resolve_or_create_customer(request) -> Customer:
    """Resolve existing customer by ID or name+phone, or create a new walk-in customer."""
    customer_id = request.POST.get("customer_id", "").strip()
    name = request.POST.get("customer_name", "").strip()
    address = request.POST.get("customer_address", "").strip()
    cnic = request.POST.get("customer_cnic", "").strip()
    mobile = request.POST.get("customer_mobile", "").strip()

    if customer_id:
        customer = get_object_or_404(Customer, pk=customer_id)
        updated_fields = []
        if address and address != customer.address:
            customer.address = address
            updated_fields.append("address")
        if cnic and cnic != customer.cnic:
            customer.cnic = cnic
            updated_fields.append("cnic")
        if mobile and mobile != customer.phone:
            customer.phone = mobile
            updated_fields.append("phone")
        if updated_fields:
            customer.save(update_fields=updated_fields)
        return customer

    if not name:
        raise BusinessRuleError("Customer name is required.")
    if not mobile:
        raise BusinessRuleError("Mobile number is required.")

    existing = Customer.objects.filter(name__iexact=name, phone=mobile).first()
    if existing:
        if address:
            existing.address = address
        if cnic:
            existing.cnic = cnic
        existing.save(update_fields=["address", "cnic"])
        return existing

    # Generate unique customer code
    seq_num = Customer.objects.count() + 1
    code = f"C-{seq_num:04d}"
    while Customer.objects.filter(code=code).exists():
        seq_num += 1
        code = f"C-{seq_num:04d}"

    return Customer.objects.create(
        code=code,
        name=name,
        address=address,
        cnic=cnic,
        phone=mobile,
    )


def _calc_tax_inclusive(
    *,
    incl_gross: Decimal,
    discount_incl: Decimal,
    tax_rate_pct: Decimal,
    nev_rate_pct: Decimal = Decimal("1"),
) -> dict[str, Decimal]:
    """Compute tax-inclusive breakdown: deduct discount first, then split excl/tax and 1% NEV."""
    incl_gross = money(incl_gross)
    discount_incl = money(discount_incl)
    rate = Decimal(tax_rate_pct)
    nev_rate = Decimal(nev_rate_pct)
    if rate < 0 or rate > 100:
        raise BusinessRuleError("Sales tax rate must be between 0% and 100%.")
    if nev_rate < 0 or nev_rate > 100:
        raise BusinessRuleError("NEV rate must be between 0% and 100%.")
    if discount_incl < 0 or incl_gross < 0:
        raise BusinessRuleError("Amounts cannot be negative.")
    if discount_incl > incl_gross:
        raise BusinessRuleError("Discount cannot exceed the Including Sales Tax price.")

    divisor = Decimal("1") + (rate / Decimal("100"))
    net_incl = money(incl_gross - discount_incl)
    excl_gross = money(incl_gross / divisor)
    excl_net = money(net_incl / divisor)
    sales_tax = money(net_incl - excl_net)
    disc_excl = money(excl_gross - excl_net)
    # NEV is 1% of net Including Sales Tax
    nev_amount = money(net_incl * (nev_rate / Decimal("100")))
    grand_total = money(net_incl + nev_amount)

    return {
        "incl_gross": incl_gross,
        "discount_incl": discount_incl,
        "net_incl": net_incl,
        "excl_gross": excl_gross,
        "excl_net": excl_net,
        "disc_excl": disc_excl,
        "sales_tax": sales_tax,
        "nev_amount": nev_amount,
        "grand_total": grand_total,
    }


@login_required
def invoice_create(request):
    if request.method == "POST":
        try:
            inv_date = parse_date(request.POST.get("invoice_date", "")) or date.today()
            due_date = parse_date(request.POST.get("due_date", "")) or inv_date
            sale_type = request.POST.get("sale_type", SalesInvoice.SaleType.CASH)
            party_ledger_id = request.POST.get("party_ledger_customer_id", "").strip()
            if sale_type == SalesInvoice.SaleType.CREDIT and party_ledger_id:
                customer = get_object_or_404(Customer, pk=party_ledger_id)
            else:
                customer = _resolve_or_create_customer(request)
            item_type = request.POST.get("item_type", "MOTORCYCLE")

            discount_incl = money(request.POST.get("discount_amount") or "0")
            nev_amount = money(request.POST.get("nev_amount") or "0")
            cb_id = request.POST.get("cash_bank_account_id")
            if sale_type == SalesInvoice.SaleType.BANK_TRANSFER:
                bank_id = request.POST.get("bank_account_id") or cb_id
                cb = CashBankAccount.objects.filter(pk=bank_id, kind=CashBankAccount.Kind.BANK).first() if bank_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(
                        kind=CashBankAccount.Kind.BANK, is_active=True
                    ).first()
                if cb is None:
                    raise BusinessRuleError(
                        "No active Bank account configured. Create a Bank account first."
                    )
            else:
                cb = CashBankAccount.objects.filter(pk=cb_id).first() if cb_id else None
                if sale_type == SalesInvoice.SaleType.CASH and cb is None:
                    cb = CashBankAccount.objects.filter(
                        kind=CashBankAccount.Kind.CASH, is_active=True
                    ).first()
                    if cb is None:
                        raise BusinessRuleError(
                            "No active Cash account configured. Create a Cash account first."
                        )

            # Primary flow: user provides Including Sales Tax + Sales Tax Rate + Discount.
            # Discount is deducted FIRST from Including Sales Tax, then Excluding, Tax & 1% NEV calculate.
            if "incl_sales_tax" in request.POST and request.POST.get("incl_sales_tax") != "":
                tax_rate = Decimal(request.POST.get("sales_tax_rate") or "18")
                nev_rate = Decimal(request.POST.get("nev_rate") or "1")
                calc = _calc_tax_inclusive(
                    incl_gross=Decimal(request.POST["incl_sales_tax"]),
                    discount_incl=discount_incl,
                    tax_rate_pct=tax_rate,
                    nev_rate_pct=nev_rate,
                )
                line_qty = Decimal("1.000") if item_type == "MOTORCYCLE" else Decimal(request.POST["qty"])
                line_unit_price = (
                    calc["excl_gross"]
                    if item_type == "MOTORCYCLE"
                    else money(calc["excl_gross"] / line_qty)
                )
                line_discount = calc["disc_excl"]
                line_tax = calc["sales_tax"]
                line_total = calc["net_incl"]
                nev_amount = calc["nev_amount"]
            else:
                # Legacy fallback when unit_price (excl. tax) is posted directly
                line_qty = Decimal("1.000") if item_type == "MOTORCYCLE" else Decimal(request.POST["qty"])
                line_unit_price = money(request.POST.get("unit_price") or "0")
                line_discount = discount_incl
                line_tax = money(request.POST.get("sales_tax") or "0")
                line_total = money(line_qty * line_unit_price - line_discount + line_tax)

            # Optional third-party invoice/transfer-to details
            raw_same = request.POST.get("same_as_customer")
            is_third_party = raw_same == "0" or (
                raw_same is None and bool(request.POST.get("invoice_to_name", "").strip())
            )
            invoice_to_name = request.POST.get("invoice_to_name", "").strip() if is_third_party else ""
            invoice_to_cnic = request.POST.get("invoice_to_cnic", "").strip() if is_third_party else ""
            invoice_to_phone = request.POST.get("invoice_to_phone", "").strip() if is_third_party else ""
            invoice_to_address = request.POST.get("invoice_to_address", "").strip() if is_third_party else ""
            if is_third_party and not invoice_to_name:
                raise BusinessRuleError(
                    "Enter the Invoice To name, or check 'Same as Customer Details'."
                )

            with transaction.atomic():
                # Receipt number is ALWAYS auto-generated server-side
                invoice_number = next_document_number(
                    DocumentSequence.DocType.INV, doc_date=inv_date
                )
                inv = SalesInvoice.objects.create(
                    invoice_number=invoice_number,
                    customer=customer,
                    invoice_to_name=invoice_to_name,
                    invoice_to_cnic=invoice_to_cnic,
                    invoice_to_phone=invoice_to_phone,
                    invoice_to_address=invoice_to_address,
                    invoice_date=inv_date,
                    due_date=due_date,
                    sale_type=sale_type,
                    nev_amount=nev_amount,
                    notes=request.POST.get("notes", ""),
                    created_by=request.user,
                )
                if item_type == "MOTORCYCLE":
                    mc_id = request.POST.get("motorcycle_id", "").strip()
                    chassis_input = request.POST.get("chassis_number", "").strip().upper()
                    mc = None
                    if mc_id:
                        mc = get_object_or_404(Motorcycle, pk=mc_id)
                    elif chassis_input:
                        mc = Motorcycle.objects.filter(chassis_number__iexact=chassis_input).first()
                    if mc is None:
                        raise BusinessRuleError(
                            f"No motorcycle found with chassis number '{chassis_input}'."
                            if chassis_input
                            else "Please enter or select a valid chassis number."
                        )
                    SalesInvoiceLine.objects.create(
                        invoice=inv,
                        line_type=SalesInvoiceLine.LineType.MOTORCYCLE,
                        motorcycle=mc,
                        description=(
                            f"{mc.variant.model} {mc.variant.name} ({mc.variant.model_year}) "
                            f"| Color: {mc.color} | EN: {mc.engine_number} | CH: {mc.chassis_number}"
                        ),
                        qty=Decimal("1.000"),
                        unit_price=line_unit_price,
                        discount_amount=line_discount,
                        tax_amount=line_tax,
                        line_total=line_total,
                    )
                else:
                    part = _resolve_spare_part_from_post(request)
                    SalesInvoiceLine.objects.create(
                        invoice=inv,
                        line_type=SalesInvoiceLine.LineType.SPARE_PART,
                        spare_part=part,
                        description=f"{part.item_code} - {part.name}",
                        qty=line_qty,
                        unit_price=line_unit_price,
                        discount_amount=line_discount,
                        tax_amount=line_tax,
                        line_total=line_total,
                    )
                post_sales_invoice(inv, actor=request.user, cash_bank_account=cb)

            if sale_type == SalesInvoice.SaleType.CASH and cb:
                messages.success(
                    request,
                    f"Sale {inv.invoice_number} saved — PKR {inv.grand_total:,.2f} recorded in {cb.display_name} (Cash Ledger).",
                )
            elif sale_type == SalesInvoice.SaleType.BANK_TRANSFER and cb:
                bank_label = cb.bank_name or cb.display_name
                messages.success(
                    request,
                    f"Bank transfer sale {inv.invoice_number} saved — PKR {inv.grand_total:,.2f} recorded in {bank_label} (Bank Transfer Ledger).",
                )
            elif sale_type == SalesInvoice.SaleType.CREDIT:
                messages.success(
                    request,
                    f"Credit sale {inv.invoice_number} saved — PKR {inv.grand_total:,.2f} posted to {customer.name}'s Party Ledger.",
                )
            else:
                messages.success(request, f"Sale {inv.invoice_number} saved and posted successfully.")
            return redirect("web:invoice_detail", pk=inv.pk)
        except Exception as exc:
            messages.error(request, str(exc))

    # Build safe next-receipt preview without incrementing sequence
    today = date.today()
    start_year = today.year if today.month >= 7 else today.year - 1
    fy_tag = f"{str(start_year)[-2:]}{str(start_year + 1)[-2:]}"
    seq = DocumentSequence.objects.filter(
        doc_type=DocumentSequence.DocType.INV,
        fiscal_year__start_date__lte=today,
        fiscal_year__end_date__gte=today,
    ).first()
    next_num = seq.next_number if seq else 1
    pad = seq.padding if seq else 6
    receipt_preview = f"INV-{fy_tag}-{str(next_num).zfill(pad)}"

    return render(
        request,
        "web/invoice_form.html",
        {
            "customers": Customer.objects.filter(is_active=True).order_by("name"),
            "motorcycles": Motorcycle.objects.filter(
                status__in=[Motorcycle.Status.IN_STOCK, Motorcycle.Status.RESERVED]
            ).select_related("variant__model__brand"),
            "spare_parts": SparePart.objects.filter(is_active=True, quantity_on_hand__gt=0),
            "cash_bank_accounts": CashBankAccount.objects.filter(is_active=True),
            "bank_accounts": CashBankAccount.objects.filter(
                kind=CashBankAccount.Kind.BANK, is_active=True
            ),
            "today": today.isoformat(),
            "receipt_preview": receipt_preview,
            "is_admin_role": request.user.is_admin_role,
            "ar_acct": Account.objects.filter(system_role=Account.SystemRole.AR).first(),
        },
    )


@login_required
def invoice_detail(request, pk: int):
    inv = get_object_or_404(
        SalesInvoice.objects.select_related("customer", "voucher", "discount_approved_by"),
        pk=pk,
    )
    lines = inv.lines.select_related("motorcycle", "spare_part", "reservation").all()
    paid = get_invoice_allocated_total(inv.id)
    return render(
        request,
        "web/invoice_detail.html",
        {"invoice": inv, "lines": lines, "paid": paid, "balance": money(inv.grand_total - paid)},
    )


# ---------------------------------------------------------------------------
# Vouchers & Parties
# ---------------------------------------------------------------------------


@login_required
def custom_ledger(request, account_id: int):
    """Dedicated Cash/Bank-style ledger view for any custom or pinned Account, linked to Trial Balance."""
    from apps.accounting.models import GeneralBookEntry
    from apps.accounting.services import post_general_book_entry

    account = get_object_or_404(Account, pk=account_id, is_postable=True)

    if request.method == "POST":
        try:
            entry_date = parse_date(request.POST.get("entry_date", "")) or date.today()
            name = request.POST.get("name", "").strip()
            where_spent = request.POST.get("where_spent", "").strip()
            entry_type = request.POST.get("entry_type", GeneralBookEntry.EntryType.SPENT)
            payment_mode = request.POST.get("payment_mode", GeneralBookEntry.PaymentMode.CASH)
            amount = money(Decimal(request.POST.get("amount") or "0"))

            if not name:
                raise BusinessRuleError("Name / Party is required.")
            if not where_spent:
                raise BusinessRuleError("Details / Description is required.")
            if amount <= 0:
                raise BusinessRuleError("Amount must be greater than zero.")

            cb = None
            party_type, party_id = "", None
            if payment_mode == GeneralBookEntry.PaymentMode.CASH:
                cb_id = request.POST.get("cash_account_id")
                cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.CASH).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
            elif payment_mode == GeneralBookEntry.PaymentMode.BANK_TRANSFER:
                cb_id = request.POST.get("bank_account_id")
                cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()
            elif payment_mode == GeneralBookEntry.PaymentMode.CREDIT:
                party_raw = request.POST.get("party_key", "").strip()
                if ":" in party_raw:
                    pt, pid = party_raw.split(":", 1)
                    if pt in ("CUSTOMER", "SUPPLIER") and pid.isdigit():
                        party_type, party_id = pt, int(pid)

            gb = GeneralBookEntry.objects.create(
                entry_number=next_document_number(DocumentSequence.DocType.GB, doc_date=entry_date),
                entry_date=entry_date,
                name=name,
                where_spent=where_spent,
                entry_type=entry_type,
                payment_mode=payment_mode,
                cash_bank_account=cb,
                target_account=account,
                party_type=party_type,
                party_id=party_id,
                amount=amount,
                created_by=request.user,
            )
            post_general_book_entry(gb, actor=request.user)
            messages.success(
                request,
                f"Posted PKR {amount:,.2f} to {account.name} ({gb.entry_number}) — synced to Trial Balance & offset ledger.",
            )
        except Exception as exc:
            messages.error(request, str(exc))
        return redirect("web:custom_ledger", account_id=account.id)

    start_date = _get_date_param(request, "start_date")
    end_date = _get_date_param(request, "end_date")
    raw_data = account_ledger_data(account, start_date=start_date, end_date=end_date)

    all_lines = [r["line"] for r in raw_data["rows"]]
    cust_ids = {ln.party_id for ln in all_lines if ln.party_type == "CUSTOMER" and ln.party_id}
    sup_ids = {ln.party_id for ln in all_lines if ln.party_type == "SUPPLIER" and ln.party_id}
    cust_map = {c.id: c.name for c in Customer.objects.filter(id__in=cust_ids)}
    sup_map = {s.id: s.name for s in Supplier.objects.filter(id__in=sup_ids)}
    model_map, receipt_map = _resolve_bike_models_for_vouchers(all_lines)
    gb_ids = {
        ln.voucher.source_id
        for ln in all_lines
        if ln.voucher.source_type == "GENERAL_BOOK" and ln.voucher.source_id
    }
    gb_name_map = {g.id: g.name for g in GeneralBookEntry.objects.filter(id__in=gb_ids)}

    rows = []
    total_debit = Decimal("0.00")
    total_credit = Decimal("0.00")
    for r in raw_data["rows"]:
        ln = r["line"]
        v = ln.voucher
        total_debit += ln.debit
        total_credit += ln.credit
        party_name = ""
        if ln.party_type == "CUSTOMER":
            party_name = cust_map.get(ln.party_id, "")
        elif ln.party_type == "SUPPLIER":
            party_name = sup_map.get(ln.party_id, "")
        elif v.source_type == "GENERAL_BOOK" and v.source_id in gb_name_map:
            party_name = gb_name_map[v.source_id]
        rows.append(
            {
                "line": ln,
                "party_name": party_name,
                "receipt_no": receipt_map.get(v.id, ""),
                "details": model_map.get(v.id, ""),
                "running_balance": r["running_balance"],
            }
        )

    return render(
        request,
        "web/reports/custom_ledger.html",
        {
            "account": account,
            "rows": rows,
            "opening_balance": raw_data["opening_balance"],
            "closing_balance": raw_data["closing_balance"],
            "total_debit": money(total_debit),
            "total_credit": money(total_credit),
            "start_date": start_date,
            "end_date": end_date,
            "cash_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True),
            "bank_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True),
            "suppliers": [{"obj": s, "key": f"SUPPLIER:{s.id}"} for s in Supplier.objects.order_by("name")],
            "customers": [{"obj": c, "key": f"CUSTOMER:{c.id}"} for c in Customer.objects.order_by("name")],
            "today": date.today().isoformat(),
        },
    )


@login_required
def custom_ledger_toggle_sidebar(request, account_id: int):
    """Pin or unpin an account ledger in the left sidebar."""
    account = get_object_or_404(Account, pk=account_id, is_postable=True)
    if request.method == "POST":
        account.show_in_sidebar = not account.show_in_sidebar
        account.save(update_fields=["show_in_sidebar"])
        if account.show_in_sidebar:
            messages.success(request, f"Pinned '{account.name}' to the left sidebar.")
        else:
            messages.info(request, f"Removed '{account.name}' from the left sidebar.")
    return redirect(request.POST.get("next") or reverse("web:custom_ledger", args=[account.id]))


@login_required
def ledger_create(request):
    """Create a new custom Ledger (Account) in PostgreSQL, optionally with its first entry."""
    from apps.accounting.models import GeneralBookEntry
    from apps.accounting.services import post_general_book_entry

    type_prefix = {
        Account.AccountType.ASSET: "1",
        Account.AccountType.LIABILITY: "2",
        Account.AccountType.EQUITY: "3",
        Account.AccountType.INCOME: "4",
        Account.AccountType.EXPENSE: "5",
    }

    if request.method == "POST":
        try:
            name = request.POST.get("name", "").strip()
            acct_type = request.POST.get("account_type", Account.AccountType.EXPENSE)
            code = request.POST.get("code", "").strip().upper()
            person = request.POST.get("person", "").strip()
            details = request.POST.get("details", "").strip()
            amount = money(Decimal(request.POST.get("amount") or "0"))
            entry_type = request.POST.get("entry_type", GeneralBookEntry.EntryType.SPENT)
            payment_mode = request.POST.get("payment_mode", GeneralBookEntry.PaymentMode.CASH)
            entry_date = parse_date(request.POST.get("entry_date", "")) or date.today()
            next_dest = request.POST.get("next", "general_book")

            if not name:
                raise BusinessRuleError("Ledger name is required.")
            if acct_type not in dict(Account.AccountType.choices):
                raise BusinessRuleError("Invalid ledger type.")

            # Auto-generate next unique numeric code for this account type if blank
            if not code:
                prefix = type_prefix[acct_type]
                existing_codes = [
                    int(c)
                    for c in Account.objects.filter(code__startswith=prefix).values_list("code", flat=True)
                    if c.isdigit()
                ]
                code = str(max(existing_codes) + 10) if existing_codes else f"{prefix}600"
                while Account.objects.filter(code=code).exists():
                    code = str(int(code) + 1)

            if Account.objects.filter(code__iexact=code).exists():
                raise BusinessRuleError(f"Ledger code '{code}' already exists.")

            normal_bal = (
                Account.NormalBalance.DR
                if acct_type in (Account.AccountType.ASSET, Account.AccountType.EXPENSE)
                else Account.NormalBalance.CR
            )

            with transaction.atomic():
                show_in_sidebar = request.POST.get("show_in_sidebar") == "1"
                acct = Account.objects.create(
                    code=code,
                    name=name,
                    account_type=acct_type,
                    normal_balance=normal_bal,
                    is_postable=True,
                    allow_manual_posting=True,
                    show_in_sidebar=show_in_sidebar,
                    is_active=True,
                )

                amount_in = money(Decimal(request.POST.get("amount_in") or "0"))
                amount_out = money(Decimal(request.POST.get("amount_out") or "0"))
                details_in = request.POST.get("details_in", "").strip()
                details_out = request.POST.get("details_out", "").strip()

                entries_to_post = []
                if entry_type == "BOTH":
                    if amount_in > 0:
                        entries_to_post.append(
                            (GeneralBookEntry.EntryType.RECEIVED, amount_in, details_in or details or f"Received in {name}")
                        )
                    if amount_out > 0:
                        entries_to_post.append(
                            (GeneralBookEntry.EntryType.SPENT, amount_out, details_out or details or f"Spent / paid out for {name}")
                        )
                elif amount > 0:
                    entries_to_post.append(
                        (entry_type, amount, details or f"Initial entry for {name}")
                    )

                if entries_to_post:
                    cb = None
                    party_type, party_id = "", None
                    if payment_mode == GeneralBookEntry.PaymentMode.CASH:
                        cb_id = request.POST.get("cash_account_id")
                        cb = CashBankAccount.objects.filter(pk=cb_id).first() if cb_id else None
                        if cb is None:
                            cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
                    elif payment_mode == GeneralBookEntry.PaymentMode.BANK_TRANSFER:
                        cb_id = request.POST.get("bank_account_id")
                        cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
                        if cb is None:
                            cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()
                    elif payment_mode == GeneralBookEntry.PaymentMode.CREDIT:
                        party_raw = request.POST.get("party_key", "").strip()
                        if ":" in party_raw:
                            pt, pid = party_raw.split(":", 1)
                            if pt in ("CUSTOMER", "SUPPLIER") and pid.isdigit():
                                party_type, party_id = pt, int(pid)

                    posted_refs = []
                    for etype, eamt, edesc in entries_to_post:
                        gb = GeneralBookEntry.objects.create(
                            entry_number=next_document_number(DocumentSequence.DocType.GB, doc_date=entry_date),
                            entry_date=entry_date,
                            name=person or name,
                            where_spent=edesc,
                            entry_type=etype,
                            payment_mode=payment_mode,
                            cash_bank_account=cb,
                            target_account=acct,
                            party_type=party_type,
                            party_id=party_id,
                            amount=eamt,
                            created_by=request.user,
                        )
                        post_general_book_entry(gb, actor=request.user)
                        posted_refs.append(f"{gb.entry_number}: PKR {eamt:,.2f} ({etype})")
                    messages.success(
                        request,
                        f"Created ledger '{acct.code} — {acct.name}' and posted {', '.join(posted_refs)}.",
                    )
                else:
                    messages.success(
                        request,
                        f"Created new ledger '{acct.code} — {acct.name}' in PostgreSQL. It is now ready to use.",
                    )

            if next_dest == "ledger":
                return redirect("web:custom_ledger", account_id=acct.id)
            return redirect(f"/general-book/?target_account={acct.id}")
        except Exception as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "web/ledger_create.html",
        {
            "account_types": Account.AccountType.choices,
            "cash_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True),
            "bank_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True),
            "suppliers": [{"obj": s, "key": f"SUPPLIER:{s.id}"} for s in Supplier.objects.order_by("name")],
            "customers": [{"obj": c, "key": f"CUSTOMER:{c.id}"} for c in Customer.objects.order_by("name")],
            "today": date.today().isoformat(),
            "prefill_name": request.GET.get("name", ""),
        },
    )


@login_required
def general_book(request):
    """General Book: multi-row Dr (Debitor) / Cr (Creditor) entries & legacy single-entry support."""
    from apps.accounting.models import GeneralBookEntry
    from apps.accounting.services import post_general_book_entry

    if request.method == "POST":
        try:
            action = request.POST.get("action", "transfer")

            # Compound balanced General Book voucher (1 Debitor -> N Creditors, 1 Creditor -> N Debitors, or N -> M)
            if "dr_account_id" in request.POST or "cr_account_id" in request.POST:
                from apps.accounting.services import LedgerLineSpec, create_and_post_voucher

                batch_date = parse_date(request.POST.get("batch_date", "")) or date.today()
                batch_narration = request.POST.get("batch_narration", "").strip() or "General Book Compound Entry"
                batch_type = request.POST.get("batch_type", "RECEIVED").strip().upper()
                if batch_type not in ("RECEIVED", "SPENT"):
                    batch_type = "RECEIVED"
                v_type = (
                    Voucher.VoucherType.RECEIPT
                    if batch_type == "RECEIVED"
                    else Voucher.VoucherType.PAYMENT
                )

                def _parse_side(prefix: str, is_debit: bool):
                    accts = request.POST.getlist(f"{prefix}_account_id")
                    amts = request.POST.getlist(f"{prefix}_amount")
                    descs = request.POST.getlist(f"{prefix}_description")
                    parties = request.POST.getlist(f"{prefix}_party_key")
                    parsed = []
                    total = Decimal("0.00")
                    for i in range(max(len(accts), len(amts))):
                        aid = accts[i].strip() if i < len(accts) else ""
                        amt_raw = amts[i].strip() if i < len(amts) else ""
                        dsc = descs[i].strip() if i < len(descs) else ""
                        if not aid and not amt_raw and not dsc:
                            continue
                        if not aid:
                            side_name = "Debitor (Dr)" if is_debit else "Creditor (Cr)"
                            raise BusinessRuleError(f"{side_name} row #{i + 1}: Please select an account.")
                        amt = money(Decimal(amt_raw or "0"))
                        if amt <= 0:
                            side_name = "Debitor (Dr)" if is_debit else "Creditor (Cr)"
                            raise BusinessRuleError(f"{side_name} row #{i + 1}: Amount must be greater than zero.")
                        acct = get_object_or_404(Account, pk=aid)
                        party_raw = parties[i].strip() if i < len(parties) else ""
                        ptype, pid = "", None
                        if ":" in party_raw:
                            pt, p_id = party_raw.split(":", 1)
                            if pt in ("CUSTOMER", "SUPPLIER") and p_id.isdigit():
                                ptype, pid = pt, int(p_id)
                        total += amt
                        parsed.append(
                            LedgerLineSpec(
                                account=acct,
                                debit=amt if is_debit else Decimal("0.00"),
                                credit=Decimal("0.00") if is_debit else amt,
                                party_type=ptype,
                                party_id=pid,
                                description=dsc or batch_narration,
                            )
                        )
                    return parsed, money(total)

                dr_specs, dr_total = _parse_side("dr", is_debit=True)
                cr_specs, cr_total = _parse_side("cr", is_debit=False)

                if not dr_specs or not cr_specs:
                    raise BusinessRuleError("Enter at least one Debitor (Dr) row and one Creditor (Cr) row.")
                if dr_total != cr_total:
                    diff = abs(dr_total - cr_total)
                    raise BusinessRuleError(
                        f"General Book is NOT balanced! Total Debitor (Dr) = PKR {dr_total:,.2f}, "
                        f"Total Creditor (Cr) = PKR {cr_total:,.2f} (Difference: PKR {diff:,.2f}). "
                        f"Adjust amounts until Dr equals Cr before posting."
                    )

                voucher = create_and_post_voucher(
                    voucher_type=v_type,
                    voucher_date=batch_date,
                    narration=batch_narration,
                    lines=dr_specs + cr_specs,
                    posted_by=request.user,
                    source_type="GENERAL_BOOK_BATCH",
                )
                type_label = "Received In" if batch_type == "RECEIVED" else "Spent / Paid Out"
                messages.success(
                    request,
                    f"General Book ({type_label}) balanced & posted! Voucher {voucher.voucher_number} — "
                    f"{len(dr_specs)} Debitor line(s) = {len(cr_specs)} Creditor line(s) = PKR {dr_total:,.2f} "
                    f"transferred to all respective ledgers.",
                )
                return redirect("web:general_book")

            # New multi-row Debitor (Dr) / Creditor (Cr) submission
            if "row_debit_account_id" in request.POST:
                dates = request.POST.getlist("row_date")
                dr_ids = request.POST.getlist("row_debit_account_id")
                cr_ids = request.POST.getlist("row_credit_account_id")
                names = request.POST.getlist("row_name")
                wheres = request.POST.getlist("row_where_spent")
                amounts = request.POST.getlist("row_amount")
                parties = request.POST.getlist("row_party_key")

                cb_by_acct = {cb.account_id: cb for cb in CashBankAccount.objects.all()}
                specs = []
                row_count = max(len(dr_ids), len(cr_ids), len(amounts))
                for idx in range(row_count):
                    dr_id = dr_ids[idx].strip() if idx < len(dr_ids) else ""
                    cr_id = cr_ids[idx].strip() if idx < len(cr_ids) else ""
                    amt_raw = amounts[idx].strip() if idx < len(amounts) else ""
                    nm = names[idx].strip() if idx < len(names) else ""
                    wh = wheres[idx].strip() if idx < len(wheres) else ""
                    if not dr_id and not cr_id and not amt_raw and not nm and not wh:
                        continue
                    if not dr_id or not cr_id:
                        raise BusinessRuleError(f"Row #{idx + 1}: Please select both Debitor (Dr) and Creditor (Cr) accounts.")
                    if dr_id == cr_id:
                        raise BusinessRuleError(f"Row #{idx + 1}: Debitor (Dr) and Creditor (Cr) cannot be the same account.")
                    amt = money(Decimal(amt_raw or "0"))
                    if amt <= 0:
                        raise BusinessRuleError(f"Row #{idx + 1}: Amount must be greater than zero.")
                    if not nm:
                        raise BusinessRuleError(f"Row #{idx + 1}: Name / Person is required.")
                    if not wh:
                        raise BusinessRuleError(f"Row #{idx + 1}: Details / Description is required.")

                    dr_acct = get_object_or_404(Account, pk=dr_id)
                    cr_acct = get_object_or_404(Account, pk=cr_id)
                    edate = (parse_date(dates[idx]) if idx < len(dates) else None) or date.today()
                    party_raw = parties[idx].strip() if idx < len(parties) else ""
                    party_type, party_id = "", None
                    if ":" in party_raw:
                        pt, pid = party_raw.split(":", 1)
                        if pt in ("CUSTOMER", "SUPPLIER") and pid.isdigit():
                            party_type, party_id = pt, int(pid)

                    cb = cb_by_acct.get(dr_acct.id) or cb_by_acct.get(cr_acct.id)
                    if cb:
                        pmode = (
                            GeneralBookEntry.PaymentMode.BANK_TRANSFER
                            if cb.kind == CashBankAccount.Kind.BANK
                            else GeneralBookEntry.PaymentMode.CASH
                        )
                    else:
                        pmode = GeneralBookEntry.PaymentMode.CREDIT

                    specs.append(
                        {
                            "entry_date": edate,
                            "name": nm,
                            "where_spent": wh,
                            "entry_type": GeneralBookEntry.EntryType.RECEIVED
                            if cb and cb.account_id == dr_acct.id
                            else GeneralBookEntry.EntryType.SPENT,
                            "payment_mode": pmode,
                            "cash_bank_account": cb,
                            "target_account": dr_acct,
                            "debit_account": dr_acct,
                            "credit_account": cr_acct,
                            "party_type": party_type,
                            "party_id": party_id,
                            "amount": amt,
                        }
                    )

                if not specs:
                    raise BusinessRuleError("Add at least one complete General Book entry row.")

                created_entries = []
                with transaction.atomic():
                    for sp in specs:
                        entry = GeneralBookEntry.objects.create(
                            entry_number=next_document_number(
                                DocumentSequence.DocType.GB, doc_date=sp["entry_date"]
                            ),
                            created_by=request.user,
                            **sp,
                        )
                        if action == "transfer":
                            post_general_book_entry(entry, actor=request.user)
                        created_entries.append(entry)

                tot_amt = sum((e.amount for e in created_entries), Decimal("0.00"))
                if action == "transfer":
                    messages.success(
                        request,
                        f"Posted {len(created_entries)} General Book entr{'y' if len(created_entries) == 1 else 'ies'} totaling PKR {tot_amt:,.2f} to their Debitor & Creditor ledgers.",
                    )
                else:
                    messages.success(
                        request,
                        f"Saved {len(created_entries)} draft General Book entr{'y' if len(created_entries) == 1 else 'ies'} totaling PKR {tot_amt:,.2f}.",
                    )
                return redirect("web:general_book")

            # Legacy single-entry submission (keeps existing integrations/tests working seamlessly)
            entry_date = parse_date(request.POST.get("entry_date", "")) or date.today()
            name = request.POST.get("name", "").strip()
            where_spent = request.POST.get("where_spent", "").strip()
            entry_type = request.POST.get("entry_type", GeneralBookEntry.EntryType.SPENT)
            payment_mode = request.POST.get("payment_mode", GeneralBookEntry.PaymentMode.CASH)
            amount = money(Decimal(request.POST.get("amount") or "0"))
            target_account = get_object_or_404(Account, pk=request.POST["target_account_id"])

            if not name:
                raise BusinessRuleError("Name is required.")
            if not where_spent:
                raise BusinessRuleError("'Where it spent' description is required.")
            if amount <= 0:
                raise BusinessRuleError("Amount must be greater than zero.")

            cb = None
            if payment_mode == GeneralBookEntry.PaymentMode.CASH:
                cb_id = request.POST.get("cash_account_id")
                cb = CashBankAccount.objects.filter(pk=cb_id).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
            elif payment_mode == GeneralBookEntry.PaymentMode.BANK_TRANSFER:
                cb_id = request.POST.get("bank_account_id")
                cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
                if cb is None:
                    cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()

            party_raw = request.POST.get("party_key", "").strip()
            party_type, party_id = "", None
            if ":" in party_raw:
                pt, pid = party_raw.split(":", 1)
                if pt in ("CUSTOMER", "SUPPLIER") and pid.isdigit():
                    party_type, party_id = pt, int(pid)

            entry = GeneralBookEntry.objects.create(
                entry_number=next_document_number(DocumentSequence.DocType.GB, doc_date=entry_date),
                entry_date=entry_date,
                name=name,
                where_spent=where_spent,
                entry_type=entry_type,
                payment_mode=payment_mode,
                cash_bank_account=cb,
                target_account=target_account,
                party_type=party_type,
                party_id=party_id,
                amount=amount,
                created_by=request.user,
            )

            if action == "transfer":
                post_general_book_entry(entry, actor=request.user)
                messages.success(
                    request,
                    f"General Book entry {entry.entry_number} balanced and transferred to {target_account.name} & respective ledger.",
                )
            else:
                messages.success(
                    request,
                    f"General Book entry {entry.entry_number} saved as Draft. Click 'Transfer' to post to ledgers.",
                )
        except Exception as exc:
            messages.error(request, str(exc))
        return redirect("web:general_book")

    entries = list(
        GeneralBookEntry.objects.select_related(
            "target_account", "debit_account", "credit_account", "cash_bank_account", "voucher"
        ).order_by("-entry_date", "-id")[:150]
    )
    total_in = money(sum((e.amount for e in entries if e.entry_type == GeneralBookEntry.EntryType.RECEIVED), Decimal("0.00")))
    total_out = money(sum((e.amount for e in entries if e.entry_type == GeneralBookEntry.EntryType.SPENT), Decimal("0.00")))
    net_balance = money(total_in - total_out)

    cust_map = {c.id: c.name for c in Customer.objects.all()}
    sup_map = {s.id: s.name for s in Supplier.objects.all()}
    rows = []
    for e in entries:
        pname = (
            sup_map.get(e.party_id, "")
            if e.party_type == "SUPPLIER"
            else cust_map.get(e.party_id, "")
        )
        rows.append({"entry": e, "party_name": pname})

    accounts = list(Account.objects.filter(is_postable=True, is_active=True).order_by("code"))
    batch_vouchers = list(
        Voucher.objects.filter(source_type="GENERAL_BOOK_BATCH")
        .prefetch_related("lines__account")
        .order_by("-voucher_date", "-id")[:50]
    )
    total_in = money(
        total_in
        + sum((v.total_debit for v in batch_vouchers if v.voucher_type == Voucher.VoucherType.RECEIPT), Decimal("0.00"))
    )
    total_out = money(
        total_out
        + sum((v.total_debit for v in batch_vouchers if v.voucher_type == Voucher.VoucherType.PAYMENT), Decimal("0.00"))
    )
    net_balance = money(total_in - total_out)
    return render(
        request,
        "web/general_book.html",
        {
            "rows": rows,
            "batch_vouchers": batch_vouchers,
            "total_in": total_in,
            "total_out": total_out,
            "net_balance": net_balance,
            "pending_count": sum(1 for e in entries if e.status == GeneralBookEntry.Status.DRAFT),
            "accounts": accounts,
            "cash_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True),
            "bank_accounts": CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True),
            "suppliers": [{"obj": s, "key": f"SUPPLIER:{s.id}"} for s in Supplier.objects.order_by("name")],
            "customers": [{"obj": c, "key": f"CUSTOMER:{c.id}"} for c in Customer.objects.order_by("name")],
            "today": date.today().isoformat(),
            "selected_target_id": int(request.GET["target_account"])
            if request.GET.get("target_account", "").isdigit()
            else None,
        },
    )


@login_required
def general_book_transfer(request, pk: int):
    """Balance and transfer a draft General Book entry into its specific ledgers."""
    from apps.accounting.models import GeneralBookEntry
    from apps.accounting.services import post_general_book_entry

    if request.method == "POST":
        entry = get_object_or_404(GeneralBookEntry, pk=pk)
        try:
            post_general_book_entry(entry, actor=request.user)
            messages.success(
                request,
                f"Entry {entry.entry_number} balanced and transferred to {entry.target_account.name} & respective ledger.",
            )
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:general_book")


@login_required
def general_book_edit(request, pk: int):
    """Edit a Draft or Posted General Book entry (reverses & reposts if already transferred)."""
    from apps.accounting.models import GeneralBookEntry
    from apps.accounting.services import edit_general_book_entry

    if request.method == "POST":
        entry = get_object_or_404(GeneralBookEntry, pk=pk)
        try:
            entry_date = parse_date(request.POST.get("entry_date", "")) or entry.entry_date
            name = request.POST.get("name", "").strip()
            where_spent = request.POST.get("where_spent", "").strip()
            entry_type = request.POST.get("entry_type", entry.entry_type)
            payment_mode = request.POST.get("payment_mode", entry.payment_mode)
            amount = money(Decimal(request.POST.get("amount") or "0"))
            action = request.POST.get("action", "save")
            reason = request.POST.get("reason", "").strip()

            dr_id = request.POST.get("debit_account_id", "").strip()
            cr_id = request.POST.get("credit_account_id", "").strip()
            debit_account = None
            credit_account = None
            cb = None

            if dr_id and cr_id:
                debit_account = get_object_or_404(Account, pk=dr_id)
                credit_account = get_object_or_404(Account, pk=cr_id)
                target_account = debit_account
                cb = (
                    CashBankAccount.objects.filter(account_id=debit_account.id).first()
                    or CashBankAccount.objects.filter(account_id=credit_account.id).first()
                )
                if cb:
                    payment_mode = (
                        GeneralBookEntry.PaymentMode.BANK_TRANSFER
                        if cb.kind == CashBankAccount.Kind.BANK
                        else GeneralBookEntry.PaymentMode.CASH
                    )
            else:
                target_account = get_object_or_404(Account, pk=request.POST["target_account_id"])
                if payment_mode == GeneralBookEntry.PaymentMode.CASH:
                    cb_id = request.POST.get("cash_account_id")
                    cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.CASH).first() if cb_id else None
                    if cb is None:
                        cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.CASH, is_active=True).first()
                elif payment_mode == GeneralBookEntry.PaymentMode.BANK_TRANSFER:
                    cb_id = request.POST.get("bank_account_id")
                    cb = CashBankAccount.objects.filter(pk=cb_id, kind=CashBankAccount.Kind.BANK).first() if cb_id else None
                    if cb is None:
                        cb = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK, is_active=True).first()

            party_raw = request.POST.get("party_key", "").strip()
            party_type, party_id = "", None
            if ":" in party_raw:
                pt, pid = party_raw.split(":", 1)
                if pt in ("CUSTOMER", "SUPPLIER") and pid.isdigit():
                    party_type, party_id = pt, int(pid)

            was_posted = entry.status == GeneralBookEntry.Status.POSTED
            updated = edit_general_book_entry(
                entry,
                actor=request.user,
                entry_date=entry_date,
                name=name,
                where_spent=where_spent,
                entry_type=entry_type,
                payment_mode=payment_mode,
                target_account=target_account,
                debit_account=debit_account,
                credit_account=credit_account,
                amount=amount,
                cash_bank_account=cb,
                party_type=party_type,
                party_id=party_id,
                transfer_now=(action == "transfer"),
                reason=reason,
            )
            if was_posted:
                messages.success(
                    request,
                    f"Updated {updated.entry_number} — reversed old voucher and posted replacement {updated.voucher.voucher_number} (PKR {updated.amount:,.2f}).",
                )
            elif action == "transfer":
                messages.success(
                    request,
                    f"Updated and transferred {updated.entry_number} to {updated.target_account.name} & respective ledger.",
                )
            else:
                messages.success(request, f"Updated draft General Book entry {updated.entry_number}.")
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:general_book")


@login_required
def general_book_delete(request, pk: int):
    """Delete a General Book entry (automatically reverses its voucher if already transferred)."""
    from apps.accounting.models import GeneralBookEntry
    from apps.accounting.services import delete_general_book_entry

    if request.method == "POST":
        entry = get_object_or_404(GeneralBookEntry, pk=pk)
        try:
            entry_number, rev_no = delete_general_book_entry(entry, actor=request.user)
            if rev_no:
                messages.success(
                    request,
                    f"Deleted {entry_number} and posted reversal voucher {rev_no} so all ledgers are rebalanced.",
                )
            else:
                messages.success(request, f"Deleted draft General Book entry {entry_number}.")
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:general_book")


@login_required
def voucher_list(request):
    vouchers = Voucher.objects.select_related("period", "posted_by").order_by(
        "-voucher_date", "-id"
    )[:150]
    return render(request, "web/voucher_list.html", {"vouchers": vouchers})


@login_required
def voucher_detail(request, pk: int):
    voucher = get_object_or_404(
        Voucher.objects.select_related("period", "created_by", "posted_by", "reverses_voucher"),
        pk=pk,
    )
    lines = voucher.lines.select_related("account").order_by("line_no")
    return render(request, "web/voucher_detail.html", {"voucher": voucher, "lines": lines})


@login_required
def motorcycle_models(request):
    """Full CRUD list/create for Motorcycle Models (Brand, Model, Variant, Color, Year, Price)."""
    from django.db.models import Count

    from apps.motorcycles.models import MotorcycleBrand, MotorcycleModel

    if request.method == "POST":
        try:
            brand_name = request.POST.get("brand_name", "").strip() or "Honda"
            model_name = request.POST.get("model_name", "").strip()
            variant_name = request.POST.get("variant_name", "").strip() or "Standard"
            default_color = request.POST.get("default_color", "").strip()
            year_raw = request.POST.get("model_year", "").strip()
            price_raw = request.POST.get("default_selling_price", "").strip() or "0"
            if not model_name:
                raise BusinessRuleError("Model name is required.")
            if not default_color:
                raise BusinessRuleError("Color is required.")
            model_year = int(year_raw) if year_raw else date.today().year
            default_price = money(Decimal(price_raw))
            if default_price < 0:
                raise BusinessRuleError("Price cannot be negative.")

            brand, _ = MotorcycleBrand.objects.get_or_create(name=brand_name)
            model, _ = MotorcycleModel.objects.get_or_create(brand=brand, name=model_name)
            existing = MotorcycleVariant.objects.filter(
                model=model,
                name__iexact=variant_name,
                model_year=model_year,
                default_color__iexact=default_color,
            ).first()
            if existing is None:
                variant = MotorcycleVariant.objects.create(
                    model=model,
                    name=variant_name,
                    model_year=model_year,
                    default_color=default_color,
                    default_selling_price=default_price,
                    is_active=True,
                )
                created = True
            else:
                variant = existing
                created = False
            if not created:
                variant.is_active = True
                if default_price > 0:
                    variant.default_selling_price = default_price
                variant.save(update_fields=["default_selling_price", "is_active"])
                messages.success(
                    request,
                    f"Updated model '{brand.name} {model.name} {variant.name} ({model_year}, {default_color})' in database.",
                )
            else:
                messages.success(
                    request,
                    f"Added new model '{brand.name} {model.name} {variant.name} ({model_year}, {default_color})' to database.",
                )
        except Exception as exc:
            messages.error(request, str(exc))
        return redirect("web:motorcycle_models")

    q = request.GET.get("q", "").strip()
    qs = MotorcycleVariant.objects.select_related("model__brand").order_by(
        "-is_active", "model__brand__name", "model__name", "-model_year"
    )
    if q:
        q_filter = (
            Q(model__brand__name__icontains=q)
            | Q(model__name__icontains=q)
            | Q(name__icontains=q)
            | Q(default_color__icontains=q)
        )
        if q.isdigit():
            q_filter |= Q(model_year=int(q))
        qs = qs.filter(q_filter)
    variants = list(qs)

    stock_counts = {
        row["variant_id"]: row["cnt"]
        for row in Motorcycle.objects.filter(
            status__in=[Motorcycle.Status.IN_STOCK, Motorcycle.Status.RESERVED]
        )
        .values("variant_id")
        .annotate(cnt=Count("id"))
    }
    models_list = [
        {"variant": v, "in_stock": stock_counts.get(v.id, 0)} for v in variants
    ]
    return render(
        request,
        "web/motorcycle_models.html",
        {"models": models_list, "current_year": date.today().year, "q": q},
    )


@login_required
def motorcycle_model_edit(request, pk: int):
    """Update an existing Motorcycle Model/Variant in PostgreSQL."""
    from apps.motorcycles.models import MotorcycleBrand, MotorcycleModel

    variant = get_object_or_404(MotorcycleVariant.objects.select_related("model__brand"), pk=pk)
    if request.method == "POST":
        try:
            brand_name = request.POST.get("brand_name", "").strip() or "Honda"
            model_name = request.POST.get("model_name", "").strip()
            variant_name = request.POST.get("variant_name", "").strip() or "Standard"
            default_color = request.POST.get("default_color", "").strip()
            year_raw = request.POST.get("model_year", "").strip()
            price_raw = request.POST.get("default_selling_price", "").strip() or "0"
            is_active = request.POST.get("is_active") == "1"

            if not model_name:
                raise BusinessRuleError("Model name is required.")
            if not default_color:
                raise BusinessRuleError("Color is required.")
            model_year = int(year_raw) if year_raw else variant.model_year
            default_price = money(Decimal(price_raw))
            if default_price < 0:
                raise BusinessRuleError("Price cannot be negative.")

            brand, _ = MotorcycleBrand.objects.get_or_create(name=brand_name)
            model, _ = MotorcycleModel.objects.get_or_create(brand=brand, name=model_name)

            conflict = (
                MotorcycleVariant.objects.filter(
                    model=model,
                    name__iexact=variant_name,
                    model_year=model_year,
                    default_color__iexact=default_color,
                )
                .exclude(pk=variant.pk)
                .exists()
            )
            if conflict:
                raise BusinessRuleError(
                    f"Another model entry already exists for '{brand.name} {model.name} {variant_name} ({model_year}, {default_color})'."
                )

            variant.model = model
            variant.name = variant_name
            variant.model_year = model_year
            variant.default_color = default_color
            variant.default_selling_price = default_price
            variant.is_active = is_active
            variant.save()
            messages.success(
                request,
                f"Updated '{brand.name} {model.name} {variant.name} ({model_year})' successfully.",
            )
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:motorcycle_models")


@login_required
def motorcycle_model_delete(request, pk: int):
    """Delete an unused model, or safely deactivate if referenced by stock/orders/GRNs."""
    from django.db.models import ProtectedError

    variant = get_object_or_404(MotorcycleVariant.objects.select_related("model__brand"), pk=pk)
    if request.method == "POST":
        label = f"{variant.model.brand.name} {variant.model.name} {variant.name} ({variant.model_year})"
        try:
            variant.delete()
            messages.success(request, f"Deleted model '{label}' from database.")
        except ProtectedError:
            variant.is_active = False
            variant.save(update_fields=["is_active"])
            messages.warning(
                request,
                f"'{label}' is already used in stock, orders, or GRNs, so it was deactivated (hidden from new forms) instead of deleted to keep accounting history intact.",
            )
        except Exception as exc:
            messages.error(request, str(exc))
    return redirect("web:motorcycle_models")


@login_required
def parties(request):
    customers = Customer.objects.order_by("name")
    suppliers = Supplier.objects.order_by("name")
    return render(request, "web/parties.html", {"customers": customers, "suppliers": suppliers})
