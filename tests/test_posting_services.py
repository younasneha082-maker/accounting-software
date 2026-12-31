"""End-to-end tests for transactional posting services, FIFO, GRNI & PostgreSQL triggers."""
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.test import TestCase

from apps.accounting.models import Account, AccountingPeriod, CashBankAccount, Voucher
from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation
from apps.accounting.services import close_period, reopen_period, reverse_voucher
from apps.core.exceptions import (
    ClosedPeriodError,
    DuplicatePostingError,
    InsufficientStockError,
    PermissionDeniedRuleError,
)
from apps.core.models import AuditLog, Role, User, UserRole
from apps.motorcycles.models import (
    Motorcycle,
    MotorcycleBrand,
    MotorcycleModel,
    MotorcycleReservation,
    MotorcycleVariant,
)
from apps.motorcycles.services import cancel_reservation, reserve_motorcycle
from apps.parties.models import Customer, Supplier
from apps.purchasing.models import (
    GoodsReceivedNote,
    GRNLine,
    PurchaseOrder,
    PurchaseOrderLine,
    SupplierBill,
    SupplierBillLine,
)
from apps.purchasing.services import post_grn, post_supplier_bill
from apps.sales.models import SalesInvoice, SalesInvoiceLine, SalesReturn, SalesReturnLine
from apps.sales.services import post_sales_invoice, post_sales_return
from apps.settlements.models import DocumentAllocation, PartyPayment
from apps.settlements.services import allocate_to_document, post_party_payment
from apps.spare_parts.models import (
    FIFOConsumption,
    PartCategory,
    SparePart,
    StockAdjustment,
    StockAdjustmentLine,
    UnitOfMeasure,
)
from apps.spare_parts.services import post_stock_adjustment


class PostingServicesEndToEndTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        if connection.vendor == "postgresql":
            sql_path = Path(__file__).resolve().parent.parent / "db" / "postgresql_triggers.sql"
            with connection.cursor() as cur:
                cur.execute(sql_path.read_text(encoding="utf-8"))
        call_command("seed_defaults")

        cls.admin = User.objects.create_user(username="admin_u", password="StrongPassword!1")
        admin_role = Role.objects.get(code=Role.Code.ADMIN)
        UserRole.objects.create(user=cls.admin, role=admin_role)

        cls.staff = User.objects.create_user(username="staff_u", password="StrongPassword!1")
        staff_role = Role.objects.get(code=Role.Code.STAFF)
        UserRole.objects.create(user=cls.staff, role=staff_role)

        cls.cash, _ = CashBankAccount.objects.get_or_create(
            account=Account.objects.get(system_role=Account.SystemRole.CASH),
            defaults={
                "kind": CashBankAccount.Kind.CASH,
                "display_name": "Main Cash Drawer",
            },
        )
        cls.customer = Customer.objects.create(code="C-100", name="Bilal Traders", phone="03001112222")
        cls.supplier = Supplier.objects.create(code="S-100", name="Honda Atlas", phone="03219998888")

        brand = MotorcycleBrand.objects.create(name="Honda")
        model = MotorcycleModel.objects.create(brand=brand, name="CG 125", engine_cc=125)
        cls.variant = MotorcycleVariant.objects.create(
            model=model, name="Self Start", model_year=2026, default_selling_price=Decimal("280000.00")
        )
        cat = PartCategory.objects.create(name="Maintenance")
        uom = UnitOfMeasure.objects.get(code="PCS")
        cls.part = SparePart.objects.create(
            item_code="OIL-01",
            name="Engine Oil 1L",
            category=cat,
            uom=uom,
            default_purchase_price=Decimal("1000.00"),
            default_selling_price=Decimal("1400.00"),
            reorder_level=Decimal("5.000"),
        )
        cls.period = AccountingPeriod.objects.order_by("start_date").first()
        cls.txn_date = cls.period.start_date

    def _receive_sample_stock(self):
        """PO + GRN #1 (2 bikes @ 230,000 + 5 oil @ 1,000) + GRN #2 (5 oil @ 1,200)."""
        po = PurchaseOrder.objects.create(
            po_number="PO-2627-000001",
            supplier=self.supplier,
            order_date=self.txn_date,
            status=PurchaseOrder.Status.APPROVED,
            created_by=self.staff,
        )
        po_mc = PurchaseOrderLine.objects.create(
            po=po,
            item_type=PurchaseOrderLine.ItemType.MOTORCYCLE_VARIANT,
            variant=self.variant,
            ordered_qty=Decimal("2.000"),
            unit_price=Decimal("230000.00"),
        )
        po_sp = PurchaseOrderLine.objects.create(
            po=po,
            item_type=PurchaseOrderLine.ItemType.SPARE_PART,
            spare_part=self.part,
            ordered_qty=Decimal("10.000"),
            unit_price=Decimal("1000.00"),
        )

        # GRN #1
        grn1 = GoodsReceivedNote.objects.create(
            grn_number="GRN-2627-000001",
            supplier=self.supplier,
            po=po,
            receipt_date=self.txn_date,
            received_by=self.staff,
        )
        g1_mc = GRNLine.objects.create(
            grn=grn1,
            po_line=po_mc,
            item_type=GRNLine.ItemType.MOTORCYCLE_VARIANT,
            variant=self.variant,
            received_qty=Decimal("2.000"),
            accepted_qty=Decimal("2.000"),
            provisional_unit_cost=Decimal("230000.0000"),
        )
        GRNLine.objects.create(
            grn=grn1,
            po_line=po_sp,
            item_type=GRNLine.ItemType.SPARE_PART,
            spare_part=self.part,
            received_qty=Decimal("5.000"),
            accepted_qty=Decimal("5.000"),
            provisional_unit_cost=Decimal("1000.0000"),
        )
        grn1 = post_grn(
            grn1,
            actor=self.staff,
            motorcycle_units_by_line={
                g1_mc.id: [
                    {"color": "Red", "chassis_number": "CG-CH-001", "engine_number": "CG-EN-001"},
                    {"color": "Black", "chassis_number": "CG-CH-002", "engine_number": "CG-EN-002"},
                ]
            },
        )
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.Status.PARTIALLY_RECEIVED)

        # GRN #2 (second FIFO layer at higher cost: 1,200)
        grn2 = GoodsReceivedNote.objects.create(
            grn_number="GRN-2627-000002",
            supplier=self.supplier,
            po=po,
            receipt_date=self.txn_date,
            received_by=self.staff,
        )
        GRNLine.objects.create(
            grn=grn2,
            po_line=po_sp,
            item_type=GRNLine.ItemType.SPARE_PART,
            spare_part=self.part,
            received_qty=Decimal("5.000"),
            accepted_qty=Decimal("5.000"),
            provisional_unit_cost=Decimal("1200.0000"),
        )
        grn2 = post_grn(grn2, actor=self.staff)
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.Status.COMPLETED)
        return grn1, grn2, g1_mc

    def test_full_lifecycle_grni_fifo_reservation_discount_return_and_reconciliation(self):
        grn1, grn2, g1_mc = self._receive_sample_stock()
        g1_sp = grn1.lines.get(item_type=GRNLine.ItemType.SPARE_PART)
        g2_sp = grn2.lines.get(item_type=GRNLine.ItemType.SPARE_PART)

        # Verify GRNI credited = 2*230,000 + 5*1,000 + 5*1,200 = 471,000
        self.assertEqual(gl_account_net_debit("GRNI"), Decimal("-471000.00"))

        # Separate Supplier Bill clearing GRNI + PPV (+200) + separate Freight (8,000) & Registration (4,500)
        bill = SupplierBill.objects.create(
            bill_number="BILL-2627-000001",
            supplier=self.supplier,
            supplier_invoice_no="HA-INV-501",
            bill_date=self.txn_date,
            due_date=self.txn_date,
            created_by=self.admin,
        )
        SupplierBillLine.objects.create(
            bill=bill,
            line_type=SupplierBillLine.LineType.MOTORCYCLE_GRN,
            grn_line=g1_mc,
            description="2x CG 125",
            qty=Decimal("2.000"),
            unit_price=Decimal("230000.00"),
            line_total=Decimal("460000.00"),
        )
        SupplierBillLine.objects.create(
            bill=bill,
            line_type=SupplierBillLine.LineType.SPARE_PART_GRN,
            grn_line=g1_sp,
            description="5x Oil batch 1 (billed +40 each)",
            qty=Decimal("5.000"),
            unit_price=Decimal("1040.00"),
            line_total=Decimal("5200.00"),
        )
        SupplierBillLine.objects.create(
            bill=bill,
            line_type=SupplierBillLine.LineType.SPARE_PART_GRN,
            grn_line=g2_sp,
            description="5x Oil batch 2",
            qty=Decimal("5.000"),
            unit_price=Decimal("1200.00"),
            line_total=Decimal("6000.00"),
        )
        SupplierBillLine.objects.create(
            bill=bill,
            line_type=SupplierBillLine.LineType.FREIGHT,
            expense_account=Account.objects.get(system_role="FREIGHT_IN_EXPENSE"),
            description="Truck freight",
            qty=Decimal("1.000"),
            unit_price=Decimal("8000.00"),
            line_total=Decimal("8000.00"),
        )
        SupplierBillLine.objects.create(
            bill=bill,
            line_type=SupplierBillLine.LineType.REGISTRATION,
            expense_account=Account.objects.get(system_role="REGISTRATION_EXPENSE"),
            description="Registration fee",
            qty=Decimal("1.000"),
            unit_price=Decimal("4500.00"),
            line_total=Decimal("4500.00"),
        )
        post_supplier_bill(bill, actor=self.admin)

        # GRNI cleared to zero; motorcycle acquisition_cost unaffected by freight/reg!
        self.assertEqual(gl_account_net_debit("GRNI"), Decimal("0.00"))
        self.assertEqual(gl_account_net_debit("PURCHASE_PRICE_VARIANCE"), Decimal("200.00"))
        self.assertEqual(gl_account_net_debit("FREIGHT_IN_EXPENSE"), Decimal("8000.00"))
        self.assertEqual(gl_account_net_debit("REGISTRATION_EXPENSE"), Decimal("4500.00"))
        mc1 = Motorcycle.objects.get(chassis_number="CG-CH-001")
        self.assertEqual(mc1.acquisition_cost, Decimal("230000.00"))

        # Reservation deposit -> cancel & refund -> back to IN_STOCK
        res1 = reserve_motorcycle(
            motorcycle=mc1,
            customer=self.customer,
            deposit_amount=Decimal("30000.00"),
            cash_bank_account=self.cash,
            reservation_date=self.txn_date,
            actor=self.staff,
        )
        self.assertEqual(mc1.status, Motorcycle.Status.IN_STOCK)  # stale before refresh
        mc1.refresh_from_db()
        self.assertEqual(mc1.status, Motorcycle.Status.RESERVED)
        self.assertEqual(gl_account_net_debit("CUSTOMER_ADVANCE"), Decimal("-30000.00"))

        cancel_reservation(
            res1,
            cash_bank_account=self.cash,
            refund_date=self.txn_date,
            reason="Customer changed color",
            actor=self.staff,
        )
        mc1.refresh_from_db()
        self.assertEqual(mc1.status, Motorcycle.Status.IN_STOCK)
        self.assertEqual(gl_account_net_debit("CUSTOMER_ADVANCE"), Decimal("0.00"))

        # Re-reserve mc1 with 50,000 deposit and convert via mixed sales invoice
        res2 = reserve_motorcycle(
            motorcycle=mc1,
            customer=self.customer,
            deposit_amount=Decimal("50000.00"),
            cash_bank_account=self.cash,
            reservation_date=self.txn_date,
            actor=self.staff,
        )

        # Mixed invoice: 1 reserved MC (280,000 - 5,000 discount) + 7 oil (5@1000 + 2@1200 = 7,400 FIFO COGS!)
        inv = SalesInvoice.objects.create(
            invoice_number="INV-2627-000001",
            customer=self.customer,
            invoice_date=self.txn_date,
            due_date=self.txn_date,
            sale_type=SalesInvoice.SaleType.CREDIT,
            created_by=self.staff,
        )
        SalesInvoiceLine.objects.create(
            invoice=inv,
            line_type=SalesInvoiceLine.LineType.MOTORCYCLE,
            motorcycle=mc1,
            description="CG 125 Red CG-CH-001",
            qty=Decimal("1.000"),
            unit_price=Decimal("280000.00"),
            discount_amount=Decimal("5000.00"),
            line_total=Decimal("275000.00"),
        )
        oil_line = SalesInvoiceLine.objects.create(
            invoice=inv,
            line_type=SalesInvoiceLine.LineType.SPARE_PART,
            spare_part=self.part,
            description="Engine Oil 1L",
            qty=Decimal("7.000"),
            unit_price=Decimal("1400.00"),
            line_total=Decimal("9800.00"),
        )

        # Non-admin CANNOT post a discounted invoice
        with self.assertRaises(PermissionDeniedRuleError):
            post_sales_invoice(inv, actor=self.staff)

        # Admin approves & posts!
        post_sales_invoice(inv, actor=self.admin)
        inv.refresh_from_db()
        mc1.refresh_from_db()
        oil_line.refresh_from_db()
        res2.refresh_from_db()
        self.part.refresh_from_db()

        self.assertEqual(inv.status, SalesInvoice.Status.POSTED)
        self.assertEqual(inv.grand_total, Decimal("284800.00"))
        self.assertEqual(inv.payment_status, SalesInvoice.PaymentStatus.PARTIAL)  # 50,000 deposit applied!
        self.assertEqual(mc1.status, Motorcycle.Status.SOLD)
        self.assertEqual(res2.status, MotorcycleReservation.Status.CONVERTED)
        self.assertEqual(gl_account_net_debit("CUSTOMER_ADVANCE"), Decimal("0.00"))

        # FIFO check: 7 units = 5 * 1000 + 2 * 1200 = 7,400.00 COGS; 3 left @ 1200
        self.assertEqual(oil_line.cogs_amount, Decimal("7400.00"))
        self.assertEqual(self.part.quantity_on_hand, Decimal("3.000"))
        self.assertEqual(FIFOConsumption.objects.count(), 2)

        # Attempting to sell 4 oil when only 3 remain -> InsufficientStockError, atomic rollback
        bad_inv = SalesInvoice.objects.create(
            invoice_number="INV-2627-BAD",
            customer=self.customer,
            invoice_date=self.txn_date,
            due_date=self.txn_date,
            created_by=self.staff,
        )
        SalesInvoiceLine.objects.create(
            invoice=bad_inv,
            line_type=SalesInvoiceLine.LineType.SPARE_PART,
            spare_part=self.part,
            description="Too much oil",
            qty=Decimal("4.000"),
            unit_price=Decimal("1400.00"),
            line_total=Decimal("5600.00"),
        )
        with self.assertRaises(InsufficientStockError):
            post_sales_invoice(bad_inv, actor=self.staff)
        self.part.refresh_from_db()
        self.assertEqual(self.part.quantity_on_hand, Decimal("3.000"))

        # Sales Return of 2 oil (resellable) -> restores FIFO & offsets invoice
        sr = SalesReturn.objects.create(
            credit_note_number="SR-2627-000001",
            invoice=inv,
            customer=self.customer,
            return_date=self.txn_date,
            reason="Customer returned 2 unopened bottles",
            created_by=self.staff,
        )
        SalesReturnLine.objects.create(
            sales_return=sr,
            invoice_line=oil_line,
            item_type=SalesReturnLine.ItemType.SPARE_PART,
            spare_part=self.part,
            condition=SalesReturnLine.Condition.RESELLABLE,
            qty=Decimal("2.000"),
            unit_price=Decimal("1400.00"),
            line_total=Decimal("2800.00"),
        )
        post_sales_return(sr, actor=self.staff)
        self.part.refresh_from_db()
        self.assertEqual(self.part.quantity_on_hand, Decimal("5.000"))

        # Damaged write-off of 1 oil -> Dr STOCK_LOSS_EXPENSE / Cr SP_INVENTORY
        adj = StockAdjustment.objects.create(
            adjustment_number="ADJ-2627-000001",
            adjustment_date=self.txn_date,
            reason_type=StockAdjustment.ReasonType.DAMAGED,
            notes="Cracked bottle",
            created_by=self.admin,
        )
        StockAdjustmentLine.objects.create(
            adjustment=adj,
            item_type=StockAdjustmentLine.ItemType.SPARE_PART,
            spare_part=self.part,
            qty_change=Decimal("-1.000"),
            line_reason="Dropped on floor",
        )
        post_stock_adjustment(adj, actor=self.admin)
        self.part.refresh_from_db()
        self.assertEqual(self.part.quantity_on_hand, Decimal("4.000"))

        # Customer pays remaining balance (284,800 - 50,000 deposit - 2,800 return = 232,000)
        pay = PartyPayment.objects.create(
            payment_number="PAY-2627-000001",
            direction=PartyPayment.Direction.RECEIPT,
            party_type=PartyPayment.PartyType.CUSTOMER,
            party_id=self.customer.id,
            cash_bank_account=self.cash,
            payment_date=self.txn_date,
            payment_method=PartyPayment.PaymentMethod.CASH,
            amount=Decimal("232000.00"),
            created_by=self.admin,
        )
        post_party_payment(pay, actor=self.admin)
        allocate_to_document(
            source_type=DocumentAllocation.SourceType.PAYMENT,
            source_id=pay.id,
            target_type=DocumentAllocation.TargetType.SALES_INVOICE,
            target_id=inv.id,
            amount=Decimal("232000.00"),
            allocated_date=self.txn_date,
            actor=self.admin,
        )
        inv.refresh_from_db()
        self.assertEqual(inv.payment_status, SalesInvoice.PaymentStatus.PAID)

        # FULL RECONCILIATION CHECK!
        report = run_reconciliation()
        self.assertTrue(report.trial_balance_ok, f"TB mismatch: {report}")
        self.assertTrue(report.balance_sheet_ok, f"BS mismatch: {report}")
        self.assertTrue(report.mc_reconciled, f"MC mismatch: {report}")
        self.assertTrue(report.sp_reconciled, f"SP mismatch: {report}")
        self.assertTrue(report.all_ok)

    def test_reversal_and_period_close_reopen(self):
        grn1, _, _ = self._receive_sample_stock()
        v = grn1.voucher
        rev = reverse_voucher(v, reversal_date=self.txn_date, reason="Test reversal", actor=self.admin)
        v.refresh_from_db()
        self.assertEqual(v.status, Voucher.Status.REVERSED)
        self.assertEqual(rev.total_debit, v.total_debit)
        with self.assertRaises(DuplicatePostingError):
            reverse_voucher(v, reversal_date=self.txn_date, reason="Double reverse", actor=self.admin)

        # Period close blocks posting; only Admin can reopen
        close_period(self.period, actor=self.admin, reason="Month end close")
        with self.assertRaises(ClosedPeriodError):
            reserve_motorcycle(
                motorcycle=Motorcycle.objects.first(),
                customer=self.customer,
                deposit_amount=Decimal("5000.00"),
                cash_bank_account=self.cash,
                reservation_date=self.txn_date,
                actor=self.staff,
            )
        with self.assertRaises(PermissionDeniedRuleError):
            reopen_period(self.period, actor=self.staff, reason="Unauthorized reopen")
        reopen_period(self.period, actor=self.admin, reason="Adjustment required")

    def test_postgresql_triggers_enforce_immutability(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL-only trigger verification")
        grn1, _, _ = self._receive_sample_stock()
        v = grn1.voucher

        # 1. Cannot delete posted voucher
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("DELETE FROM vouchers WHERE id = %s", [v.id])

        # 2. Cannot edit total_debit on posted voucher
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("UPDATE vouchers SET total_debit = 1 WHERE id = %s", [v.id])

        # 3. Cannot modify voucher_lines on posted voucher
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("DELETE FROM voucher_lines WHERE voucher_id = %s", [v.id])

        # 4. Cannot update append-only audit_logs
        log = AuditLog.objects.first()
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("UPDATE audit_logs SET reason = 'tampered' WHERE id = %s", [log.id])

        # 5. Cannot post into CLOSED period even via raw SQL
        close_period(self.period, actor=self.admin)
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO vouchers (
                            voucher_number, voucher_type, voucher_date, period_id,
                            status, source_type, posting_role, narration,
                            total_debit, total_credit, created_by_id, created_at, updated_at
                        ) VALUES (
                            'JV-BYPASS', 'JOURNAL', %s, %s,
                            'POSTED', '', 'MAIN', 'Should fail',
                            10, 10, %s, now(), now()
                        )
                        """,
                        [self.txn_date, self.period.id, self.admin.id],
                    )
