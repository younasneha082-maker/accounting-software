"""Schema constraint & confirmed business-rule verification tests."""
from datetime import date
from decimal import Decimal

from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from apps.accounting.models import Account, AccountingPeriod, FiscalYear, Voucher, VoucherLine
from apps.core.models import CompanySettings, Role, User
from apps.motorcycles.models import (
    Motorcycle,
    MotorcycleBrand,
    MotorcycleModel,
    MotorcycleReservation,
    MotorcycleVariant,
)
from apps.parties.models import Customer, Supplier
from apps.purchasing.models import SupplierBill, SupplierBillLine
from apps.sales.models import SalesInvoice, SalesInvoiceLine
from apps.spare_parts.models import FIFOLayer, PartCategory, SparePart, UnitOfMeasure


class SchemaConstraintsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_defaults")
        cls.user = User.objects.create_user(username="tester", password="strong-password-123")
        cls.period = AccountingPeriod.objects.order_by("start_date").first()
        cls.customer = Customer.objects.create(code="c-001", name="Ali Khan", phone="03001234567")
        cls.supplier = Supplier.objects.create(code="s-001", name="Atlas Dealer", phone="03211234567")
        brand = MotorcycleBrand.objects.create(name="Honda")
        model = MotorcycleModel.objects.create(brand=brand, name="CD 70", engine_cc=70)
        cls.variant = MotorcycleVariant.objects.create(model=model, name="Standard", model_year=2026)
        cls.mc = Motorcycle.objects.create(
            internal_id="mc-000001",
            variant=cls.variant,
            color="Red",
            chassis_number=" ch-001 ",
            engine_number=" eng-001 ",
            purchase_date=date(2026, 7, 5),
            acquisition_cost=Decimal("150000.00"),
            supplier=cls.supplier,
        )
        cat = PartCategory.objects.create(name="Engine")
        uom = UnitOfMeasure.objects.get(code="PCS")
        cls.part = SparePart.objects.create(
            item_code="sp-001",
            name="Spark Plug",
            category=cat,
            uom=uom,
            quantity_on_hand=Decimal("10.000"),
        )

    def test_seed_creates_july_to_june_fiscal_year(self):
        fy = FiscalYear.objects.get()
        self.assertEqual(fy.start_date.month, 7)
        self.assertEqual(fy.end_date.month, 6)
        self.assertEqual(fy.periods.count(), 12)
        self.assertEqual(Role.objects.count(), 5)
        cfg = CompanySettings.objects.get(id=1)
        self.assertEqual(cfg.currency_code, "PKR")
        self.assertFalse(cfg.allow_negative_stock)

    def test_motorcycle_identifiers_normalized_and_unique(self):
        self.assertEqual(self.mc.chassis_number, "CH-001")
        self.assertEqual(self.mc.engine_number, "ENG-001")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Motorcycle.objects.create(
                    internal_id="MC-000002",
                    variant=self.variant,
                    color="Black",
                    chassis_number="CH-001",  # duplicate
                    engine_number="ENG-002",
                    purchase_date=date(2026, 7, 6),
                    acquisition_cost=Decimal("150000.00"),
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Motorcycle.objects.create(
                    internal_id="MC-000003",
                    variant=self.variant,
                    color="Black",
                    chassis_number="CH-003",
                    engine_number="ENG-001",  # duplicate
                    purchase_date=date(2026, 7, 6),
                    acquisition_cost=Decimal("150000.00"),
                )

    def test_negative_stock_blocked(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SparePart.objects.filter(pk=self.part.pk).update(quantity_on_hand=Decimal("-1.000"))

    def test_fifo_layer_bounds(self):
        layer = FIFOLayer.objects.create(
            spare_part=self.part,
            source_type=FIFOLayer.SourceType.OPENING,
            source_id=1,
            received_at=timezone.now(),
            unit_cost=Decimal("250.5000"),
            original_qty=Decimal("10.000"),
            remaining_qty=Decimal("10.000"),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                FIFOLayer.objects.filter(pk=layer.pk).update(remaining_qty=Decimal("-0.500"))
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                FIFOLayer.objects.filter(pk=layer.pk).update(remaining_qty=Decimal("11.000"))

    def test_reservation_requires_positive_deposit_and_single_active(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MotorcycleReservation.objects.create(
                    reservation_number="RES-000001",
                    motorcycle=self.mc,
                    customer=self.customer,
                    deposit_amount=Decimal("0.00"),
                    deposit_remaining=Decimal("0.00"),
                    created_by=self.user,
                )
        MotorcycleReservation.objects.create(
            reservation_number="RES-000002",
            motorcycle=self.mc,
            customer=self.customer,
            deposit_amount=Decimal("20000.00"),
            deposit_remaining=Decimal("20000.00"),
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MotorcycleReservation.objects.create(
                    reservation_number="RES-000003",
                    motorcycle=self.mc,
                    customer=self.customer,
                    deposit_amount=Decimal("10000.00"),
                    deposit_remaining=Decimal("10000.00"),
                    created_by=self.user,
                )

    def test_posted_voucher_must_balance_and_no_duplicate_source(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Voucher.objects.create(
                    voucher_number="JV-BAD-1",
                    voucher_type=Voucher.VoucherType.JOURNAL,
                    voucher_date=date(2026, 7, 10),
                    period=self.period,
                    status=Voucher.Status.POSTED,
                    narration="Unbalanced",
                    total_debit=Decimal("100.00"),
                    total_credit=Decimal("90.00"),
                    created_by=self.user,
                )
        Voucher.objects.create(
            voucher_number="JV-OK-1",
            voucher_type=Voucher.VoucherType.SYSTEM,
            voucher_date=date(2026, 7, 10),
            period=self.period,
            status=Voucher.Status.POSTED,
            source_type="GRN",
            source_id=99,
            posting_role=Voucher.PostingRole.MAIN,
            narration="Balanced GRN",
            total_debit=Decimal("150000.00"),
            total_credit=Decimal("150000.00"),
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Voucher.objects.create(
                    voucher_number="JV-DUP-1",
                    voucher_type=Voucher.VoucherType.SYSTEM,
                    voucher_date=date(2026, 7, 10),
                    period=self.period,
                    status=Voucher.Status.POSTED,
                    source_type="GRN",
                    source_id=99,
                    posting_role=Voucher.PostingRole.MAIN,
                    narration="Duplicate posting",
                    total_debit=Decimal("150000.00"),
                    total_credit=Decimal("150000.00"),
                    created_by=self.user,
                )

    def test_voucher_line_xor_debit_credit(self):
        acct = Account.objects.get(system_role=Account.SystemRole.CASH)
        v = Voucher.objects.create(
            voucher_number="JV-DRAFT-1",
            voucher_type=Voucher.VoucherType.JOURNAL,
            voucher_date=date(2026, 7, 10),
            period=self.period,
            status=Voucher.Status.DRAFT,
            narration="Draft test",
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                VoucherLine.objects.create(
                    voucher=v, line_no=1, account=acct, debit=Decimal("10.00"), credit=Decimal("10.00")
                )

    def test_duplicate_supplier_bill_invoice_blocked(self):
        SupplierBill.objects.create(
            bill_number="BILL-1",
            supplier=self.supplier,
            supplier_invoice_no="INV-SUP-1",
            bill_date=date(2026, 7, 10),
            due_date=date(2026, 8, 10),
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SupplierBill.objects.create(
                    bill_number="BILL-2",
                    supplier=self.supplier,
                    supplier_invoice_no="INV-SUP-1",
                    bill_date=date(2026, 7, 11),
                    due_date=date(2026, 8, 11),
                    created_by=self.user,
                )

    def test_supplier_bill_freight_requires_expense_account(self):
        bill = SupplierBill.objects.create(
            bill_number="BILL-3",
            supplier=self.supplier,
            supplier_invoice_no="INV-SUP-3",
            bill_date=date(2026, 7, 10),
            due_date=date(2026, 8, 10),
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SupplierBillLine.objects.create(
                    bill=bill,
                    line_type=SupplierBillLine.LineType.FREIGHT,
                    description="Freight charge without account",
                    qty=Decimal("1.000"),
                    unit_price=Decimal("5000.00"),
                    line_total=Decimal("5000.00"),
                )

    def test_posted_invoice_discount_requires_approver(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SalesInvoice.objects.create(
                    invoice_number="INV-DISC-1",
                    customer=self.customer,
                    invoice_date=date(2026, 7, 10),
                    due_date=date(2026, 7, 10),
                    status=SalesInvoice.Status.POSTED,
                    subtotal=Decimal("1000.00"),
                    invoice_discount_amount=Decimal("100.00"),
                    grand_total=Decimal("900.00"),
                    created_by=self.user,
                )

    def test_sales_invoice_line_motorcycle_qty_must_be_one(self):
        inv = SalesInvoice.objects.create(
            invoice_number="INV-QTY-1",
            customer=self.customer,
            invoice_date=date(2026, 7, 10),
            due_date=date(2026, 7, 10),
            created_by=self.user,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SalesInvoiceLine.objects.create(
                    invoice=inv,
                    line_type=SalesInvoiceLine.LineType.MOTORCYCLE,
                    motorcycle=self.mc,
                    description="CD 70 Red",
                    qty=Decimal("2.000"),
                    unit_price=Decimal("160000.00"),
                    line_total=Decimal("320000.00"),
                )
