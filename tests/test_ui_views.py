"""Smoke tests for login, dashboard, financial reports, HTMX partials & web ops views."""
from datetime import date
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounting.models import Account, CashBankAccount
from apps.core.models import Role, User, UserRole
from apps.motorcycles.models import Motorcycle, MotorcycleBrand, MotorcycleModel, MotorcycleVariant
from apps.parties.models import Customer, Supplier
from apps.spare_parts.models import PartCategory, SparePart, UnitOfMeasure


class WebUIViewsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_defaults")
        cls.admin = User.objects.create_user(username="ui_admin", password="StrongPassword!1")
        UserRole.objects.create(user=cls.admin, role=Role.objects.get(code=Role.Code.ADMIN))
        cls.cash, _ = CashBankAccount.objects.get_or_create(
            account=Account.objects.get(system_role=Account.SystemRole.CASH),
            defaults={
                "kind": CashBankAccount.Kind.CASH,
                "display_name": "Cash Drawer",
            },
        )
        cls.customer = Customer.objects.create(code="C-UI", name="UI Customer", phone="03000001111")
        cls.supplier = Supplier.objects.create(code="S-UI", name="UI Supplier", phone="03210001111")
        brand = MotorcycleBrand.objects.create(name="Yamaha")
        model = MotorcycleModel.objects.create(brand=brand, name="YBR 125", engine_cc=125)
        cls.variant = MotorcycleVariant.objects.create(model=model, name="G", model_year=2026)
        cat = PartCategory.objects.create(name="Filters")
        uom = UnitOfMeasure.objects.get(code="PCS")
        cls.part = SparePart.objects.create(item_code="FLT-01", name="Air Filter", category=cat, uom=uom)

    def test_anonymous_redirects_to_login(self):
        resp = self.client.get(reverse("web:dashboard"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])

    def test_all_pages_render_for_authenticated_user(self):
        self.client.force_login(self.admin)
        for name in [
            "dashboard",
            "trial_balance",
            "profit_loss",
            "balance_sheet",
            "ledger",
            "cash_ledger",
            "party_ledger",
            "bank_ledger",
            "purchased_accounts",
            "stock_reports",
            "motorcycles",
            "reservations",
            "spare_parts",
            "grn_list",
            "grn_create",
            "po_list",
            "po_create",
            "po_receive",
            "bill_list",
            "invoice_list",
            "invoice_create",
            "voucher_list",
            "parties",
            "motorcycle_models",
            "general_book",
            "ledger_create",
        ]:
            resp = self.client.get(reverse(f"web:{name}"))
            self.assertEqual(resp.status_code, 200, f"Page web:{name} failed with {resp.status_code}")

    def test_htmx_search_returns_partial(self):
        self.client.force_login(self.admin)
        resp = self.client.get(
            reverse("web:spare_parts") + "?q=FLT-01",
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Air Filter")
        self.assertNotContains(resp, "<!doctype html>")

    def test_grn_reservation_and_invoice_via_web_views(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()

        # 1. Post motorcycle GRN via web form
        resp = self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "400000.00",
                "color": "Blue",
                "chassis_number": "YBR-CH-900",
                "engine_number": "YBR-EN-900",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        mc = Motorcycle.objects.get(chassis_number="YBR-CH-900")
        self.assertEqual(mc.status, Motorcycle.Status.IN_STOCK)

        # 2. Reserve motorcycle with refundable deposit via web form
        resp = self.client.post(
            reverse("web:reservations"),
            {
                "motorcycle_id": mc.id,
                "customer_id": self.customer.id,
                "cash_bank_account_id": self.cash.id,
                "deposit_amount": "50000.00",
                "reservation_date": today,
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        self.assertEqual(mc.status, Motorcycle.Status.RESERVED)

        # 3. Sell reserved motorcycle via web form (with Admin discount)
        resp = self.client.post(
            reverse("web:invoice_create"),
            {
                "customer_id": self.customer.id,
                "sale_type": "CREDIT",
                "invoice_date": today,
                "due_date": today,
                "item_type": "MOTORCYCLE",
                "motorcycle_id": mc.id,
                "unit_price": "450000.00",
                "discount_amount": "5000.00",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "SALES INVOICE")
        mc.refresh_from_db()
        self.assertEqual(mc.status, Motorcycle.Status.SOLD)

        # 4. Verify dashboard & reports show reconciled books
        dash = self.client.get(reverse("web:dashboard"))
        self.assertContains(dash, "Reconciled")
        self.assertContains(dash, "New Sale")
        self.assertContains(dash, "New Order")
        bs = self.client.get(reverse("web:balance_sheet"))
        self.assertContains(bs, "Assets = Liabilities + Equity")
        tb = self.client.get(reverse("web:trial_balance"))
        self.assertContains(tb, "Balanced")

    def test_new_sale_walkin_customer_with_tax_and_nev(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        # Receive one motorcycle first
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "300000.00",
                "color": "Black",
                "chassis_number": "YBR-NEV-01",
                "engine_number": "YBR-NEV-E01",
            },
            follow=True,
        )
        mc = Motorcycle.objects.get(chassis_number="YBR-NEV-01")
        resp = self.client.post(
            reverse("web:new_sale"),
            {
                "invoice_date": today,
                "sale_type": "CASH",
                "cash_bank_account_id": self.cash.id,
                "customer_name": "Ahmed Raza",
                "customer_address": "Model Town, Lahore",
                "customer_cnic": "35202-1234567-1",
                "customer_mobile": "0301-5556667",
                "item_type": "MOTORCYCLE",
                "motorcycle_id": mc.id,
                "incl_sales_tax": "413000.00",
                "sales_tax_rate": "18",
                "notes": "Delivered with 2 keys",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        from apps.sales.models import SalesInvoice

        inv = SalesInvoice.objects.order_by("-id").first()
        self.assertTrue(inv.invoice_number.startswith("INV-"))  # auto-generated!
        self.assertContains(resp, inv.invoice_number)
        self.assertContains(resp, "Ahmed Raza")
        self.assertContains(resp, "35202-1234567-1")
        self.assertContains(resp, "413,000.00")  # including sales tax
        self.assertContains(resp, "417,130.00")  # total with 1% NEV
        self.assertContains(resp, "Delivered with 2 keys")

        # Cash Ledger MUST contain customer name, receipt number, bike model, and exact cash amount
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertEqual(cash_page.status_code, 200)
        self.assertContains(cash_page, "Ahmed Raza")
        self.assertContains(cash_page, inv.invoice_number)
        self.assertContains(cash_page, "Yamaha YBR 125 G (2026)")
        self.assertContains(cash_page, "417,130.00")
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(gl_account_net_debit("NEV_PAYABLE"), Decimal("0.00"))
        self.assertEqual(gl_account_net_debit("TAX_OUTPUT"), Decimal("0.00"))
        self.assertEqual(gl_account_net_debit("MC_SALES"), Decimal("-417130.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_chassis_lookup_endpoint_autofills_details(self):
        self.client.force_login(self.admin)
        mc = Motorcycle.objects.create(
            internal_id="MC-LOOK-01",
            variant=self.variant,
            color="Silver",
            chassis_number="YBR-AUTO-77",
            engine_number="YBR-ENG-77",
            purchase_date=date.today(),
            acquisition_cost=Decimal("320000.00"),
            supplier=self.supplier,
        )
        # Case-insensitive lookup returns full details
        resp = self.client.get(reverse("web:motorcycle_lookup_by_chassis") + "?chassis=ybr-auto-77")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["found"])
        self.assertEqual(data["id"], mc.id)
        self.assertEqual(data["color"], "Silver")
        self.assertEqual(data["engine_number"], "YBR-ENG-77")
        self.assertEqual(data["year"], 2026)
        self.assertEqual(data["status"], "IN_STOCK")
        self.assertIn("YBR 125", data["model"])

        # Sale Invoice form shows available chassis number inside a <select> dropdown
        sale_page = self.client.get(reverse("web:new_sale"))
        self.assertEqual(sale_page.status_code, 200)
        self.assertContains(sale_page, '<select id="mc_chassis" name="chassis_number"')
        self.assertContains(sale_page, "YBR-AUTO-77")

        # Missing chassis returns 404
        miss = self.client.get(reverse("web:motorcycle_lookup_by_chassis") + "?chassis=DOES-NOT-EXIST")
        self.assertEqual(miss.status_code, 404)
        self.assertFalse(miss.json()["found"])

    def test_tax_inclusive_with_discount_first_back_calculates_excl_and_tax(self):
        """Incl=236,000, Discount=11,800, Rate=18% -> NetIncl=224,200, Excl=190,000, Tax=34,200, NEV(1%)=2,242, Total=226,442."""
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "170000.00",
                "color": "Red",
                "chassis_number": "TAX-CH-01",
                "engine_number": "TAX-EN-01",
            },
            follow=True,
        )
        resp = self.client.post(
            reverse("web:new_sale"),
            {
                "invoice_date": today,
                "sale_type": "CASH",
                "cash_bank_account_id": self.cash.id,
                "customer_name": "Tax Test Buyer",
                "customer_mobile": "0300-7778889",
                "item_type": "MOTORCYCLE",
                "chassis_number": "TAX-CH-01",
                "incl_sales_tax": "236000.00",
                "discount_amount": "11800.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation
        from apps.sales.models import SalesInvoice

        inv = SalesInvoice.objects.order_by("-id").first()
        self.assertTrue(inv.invoice_number.startswith("INV-"))  # auto-generated!
        line = inv.lines.get()
        self.assertEqual(line.unit_price, Decimal("200000.00"))      # gross excl. tax
        self.assertEqual(line.discount_amount, Decimal("10000.00"))  # excl-tax discount
        self.assertEqual(line.tax_amount, Decimal("34200.00"))       # 18% of 190,000
        self.assertEqual(line.line_total, Decimal("224200.00"))      # net incl. tax
        self.assertEqual(inv.nev_amount, Decimal("2242.00"))         # 1% of 224,200
        self.assertEqual(inv.grand_total, Decimal("226442.00"))      # 224,200 + 2,242
        self.assertEqual(gl_account_net_debit("TAX_OUTPUT"), Decimal("0.00"))
        self.assertEqual(gl_account_net_debit("NEV_PAYABLE"), Decimal("0.00"))
        self.assertEqual(gl_account_net_debit("DISCOUNT_ALLOWED"), Decimal("10000.00"))
        self.assertEqual(gl_account_net_debit("MC_SALES"), Decimal("-236442.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_purchased_accounts_ledger_and_renamed_accounts(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        atlas = Supplier.objects.get(name="Atlas Honda")

        # Verify accounts 5110 and 5120 are renamed
        self.assertEqual(Account.objects.get(code="5110").name, "Purchased Account of Motorcycle")
        self.assertEqual(Account.objects.get(code="5120").name, "Purchased Account of Spare Parts")

        # Receive a bike + a spare part
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": atlas.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "185000.00",
                "color": "Red",
                "chassis_number": "PUR-CH-01",
                "engine_number": "PUR-EN-01",
            },
            follow=True,
        )
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": atlas.id,
                "receipt_date": today,
                "item_type": "SPARE_PART",
                "spare_part_code": self.part.item_code,
                "qty": "4",
                "unit_cost": "500.00",
            },
            follow=True,
        )

        # All view shows both motorcycles & spare parts with full details
        page_all = self.client.get(reverse("web:purchased_accounts"))
        self.assertEqual(page_all.status_code, 200)
        self.assertContains(page_all, "Purchased Account of Motorcycle")
        self.assertContains(page_all, "Purchased Account of Spare Parts")
        self.assertContains(page_all, "PUR-CH-01")
        self.assertContains(page_all, "PUR-EN-01")
        self.assertContains(page_all, "185,000.00")
        self.assertContains(page_all, "FLT-01")
        self.assertContains(page_all, "2,000.00")
        self.assertContains(page_all, "187,000.00")

        # Bike filter shows ONLY bike; Spare Part filter shows ONLY spare part
        page_bike = self.client.get(reverse("web:purchased_accounts") + "?type=bike")
        self.assertContains(page_bike, "PUR-CH-01")
        self.assertNotContains(page_bike, "FLT-01")

        page_sp = self.client.get(reverse("web:purchased_accounts") + "?type=spare_part")
        self.assertContains(page_sp, "FLT-01")
        self.assertNotContains(page_sp, "PUR-CH-01")

        # Trial Balance displays the new names
        tb = self.client.get(reverse("web:trial_balance"))
        self.assertEqual(tb.status_code, 200)
        self.assertNotContains(tb, "COGS - Motorcycles")
        self.assertNotContains(tb, "COGS - Spare Parts")

    def test_credit_sale_posts_to_concern_party_ledger_with_bike_model(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "300000.00",
                "color": "White",
                "chassis_number": "CRD-CH-01",
                "engine_number": "CRD-EN-01",
            },
            follow=True,
        )
        resp = self.client.post(
            reverse("web:new_sale"),
            {
                "invoice_date": today,
                "sale_type": "CREDIT",
                "party_ledger_customer_id": self.customer.id,
                "customer_name": self.customer.name,
                "customer_mobile": self.customer.phone,
                "item_type": "MOTORCYCLE",
                "chassis_number": "CRD-CH-01",
                "incl_sales_tax": "400000.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        from apps.sales.models import SalesInvoice

        inv = SalesInvoice.objects.order_by("-id").first()
        ar_acct = Account.objects.get(system_role=Account.SystemRole.AR)
        ar_page = self.client.get(reverse("web:ledger") + f"?account={ar_acct.id}")
        self.assertEqual(ar_page.status_code, 200)
        self.assertContains(ar_page, self.customer.name)
        self.assertContains(ar_page, inv.invoice_number)
        self.assertContains(ar_page, "Yamaha YBR 125 G (2026)")
        self.assertContains(ar_page, "404,000.00")  # 400,000 + 1% NEV (4,000)

        # Party Ledger is Suppliers-only — customers are NOT shown there
        party_page = self.client.get(reverse("web:party_ledger"))
        self.assertNotContains(party_page, self.customer.name)

    def test_bank_transfer_sale_posts_to_bank_ledger_with_bank_name_and_model(self):
        self.client.force_login(self.admin)
        bank = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK).first()
        bank.bank_name = "Meezan Bank"
        bank.save(update_fields=["bank_name"])

        today = date.today().isoformat()
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "310000.00",
                "color": "Grey",
                "chassis_number": "BNK-CH-01",
                "engine_number": "BNK-EN-01",
            },
            follow=True,
        )
        resp = self.client.post(
            reverse("web:new_sale"),
            {
                "invoice_date": today,
                "sale_type": "BANK_TRANSFER",
                "bank_account_id": bank.id,
                "customer_name": "Usman Tariq",
                "customer_mobile": "0333-4445556",
                "item_type": "MOTORCYCLE",
                "chassis_number": "BNK-CH-01",
                "incl_sales_tax": "500000.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        from apps.sales.models import SalesInvoice

        inv = SalesInvoice.objects.order_by("-id").first()
        self.assertEqual(inv.sale_type, SalesInvoice.SaleType.BANK_TRANSFER)
        self.assertEqual(inv.payment_status, SalesInvoice.PaymentStatus.PAID)

        bank_page = self.client.get(reverse("web:bank_ledger"))
        self.assertEqual(bank_page.status_code, 200)
        self.assertContains(bank_page, "Usman Tariq")
        self.assertContains(bank_page, inv.invoice_number)
        self.assertContains(bank_page, "Yamaha YBR 125 G (2026)")
        self.assertContains(bank_page, "Meezan Bank")
        self.assertContains(bank_page, "505,000.00")  # 500,000 + 1% NEV (5,000)

    def test_third_party_invoice_to_details(self):
        """Customer buys on Credit for someone else: ledger stays under Customer, invoice shows Transferee."""
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "250000.00",
                "color": "Red",
                "chassis_number": "TRF-CH-01",
                "engine_number": "TRF-EN-01",
            },
            follow=True,
        )
        resp = self.client.post(
            reverse("web:new_sale"),
            {
                "invoice_date": today,
                "sale_type": "CREDIT",
                "party_ledger_customer_id": self.customer.id,
                "customer_name": self.customer.name,
                "customer_mobile": self.customer.phone,
                "same_as_customer": "0",
                "invoice_to_name": "Salman Ahmed",
                "invoice_to_cnic": "42101-9876543-1",
                "invoice_to_phone": "0345-1112233",
                "invoice_to_address": "Gulshan, Karachi",
                "item_type": "MOTORCYCLE",
                "chassis_number": "TRF-CH-01",
                "incl_sales_tax": "300000.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        # Printable receipt shows BOTH Transferee and Buyer
        self.assertContains(resp, "Invoice Issued To (Transfer To)")
        self.assertContains(resp, "Salman Ahmed")
        self.assertContains(resp, "42101-9876543-1")
        self.assertContains(resp, "Purchased By (Customer / Ledger)")
        self.assertContains(resp, self.customer.name)

        # Accounts Receivable stays strictly under the purchasing Customer (NOT the transferee)
        ar_acct = Account.objects.get(system_role=Account.SystemRole.AR)
        ar_page = self.client.get(reverse("web:ledger") + f"?account={ar_acct.id}")
        self.assertContains(ar_page, "303,000.00")
        self.assertContains(ar_page, "Yamaha YBR 125 G (2026)")
        party_page = self.client.get(reverse("web:party_ledger"))
        self.assertNotContains(party_page, self.customer.name)

    def test_spare_part_lookup_bidirectional_code_and_name(self):
        self.client.force_login(self.admin)
        # Code -> derives Name
        by_code = self.client.get(reverse("web:spare_part_lookup") + "?code=flt-01")
        self.assertEqual(by_code.status_code, 200)
        self.assertEqual(by_code.json()["item_code"], "FLT-01")
        self.assertEqual(by_code.json()["name"], "Air Filter")

        # Name -> derives Code
        by_name = self.client.get(reverse("web:spare_part_lookup") + "?name=air filter")
        self.assertEqual(by_name.status_code, 200)
        self.assertEqual(by_name.json()["item_code"], "FLT-01")
        self.assertEqual(by_name.json()["name"], "Air Filter")

        # Unknown -> 404
        miss = self.client.get(reverse("web:spare_part_lookup") + "?code=UNKNOWN-99")
        self.assertEqual(miss.status_code, 404)
        self.assertFalse(miss.json()["found"])

    def test_grn_inline_new_supplier_and_motorcycle_model(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        resp = self.client.post(
            reverse("web:grn_create"),
            {
                "new_supplier_name": "Suzuki Dealer",
                "new_supplier_phone": "0300-8889999",
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "new_brand": "Suzuki",
                "new_model": "GD 110S",
                "new_variant": "Standard",
                "model_year": "2026",
                "unit_cost": "340000.00",
                "color": "Red",
                "chassis_number": "SZ-CH-100",
                "engine_number": "SZ-EN-100",
                "warranty_provider": "Pak Suzuki",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        mc = Motorcycle.objects.get(chassis_number="SZ-CH-100")
        self.assertEqual(mc.color, "Red")
        self.assertEqual(mc.engine_number, "SZ-EN-100")
        self.assertEqual(mc.variant.model_year, 2026)
        self.assertEqual(mc.variant.model.name, "GD 110S")
        self.assertEqual(mc.warranty_provider, "Pak Suzuki")
        self.assertEqual(mc.supplier.name, "Suzuki Dealer")

    def test_grn_motorcycle_batch_creates_multiple_units_and_exact_gl(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        resp = self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_BATCH",
                "variant_id": self.variant.id,
                "batch_qty": "3",
                "unit_cost": "250000.00",
                "batch_color": ["Red", "Black", "Blue"],
                "batch_chassis": ["BAT-CH-01", "BAT-CH-02", "BAT-CH-03"],
                "batch_engine": ["BAT-EN-01", "BAT-EN-02", "BAT-EN-03"],
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "3 motorcycle(s)")
        self.assertContains(resp, "750,000.00")
        self.assertEqual(
            Motorcycle.objects.filter(chassis_number__startswith="BAT-CH-").count(), 3
        )
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(gl_account_net_debit("MC_INVENTORY"), Decimal("750000.00"))
        self.assertEqual(gl_account_net_debit("GRNI"), Decimal("-750000.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_grn_list_filters_bikes_and_spare_parts_with_details(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        # 1. Bike GRN
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "delivery_note_ref": "DO-BIKE-77",
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "350000.00",
                "color": "Green",
                "chassis_number": "FLT-CH-77",
                "engine_number": "FLT-EN-77",
                "notes": "Fresh showroom unit",
            },
            follow=True,
        )
        # 2. Spare Part GRN
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "delivery_note_ref": "DO-PART-88",
                "item_type": "SPARE_PART",
                "spare_part_code": self.part.item_code,
                "qty": "5",
                "unit_cost": "400.00",
                "notes": "Box of filters",
            },
            follow=True,
        )

        # Filter = Bike
        bike_resp = self.client.get(reverse("web:grn_list") + "?type=bike")
        self.assertEqual(bike_resp.status_code, 200)
        self.assertContains(bike_resp, "FLT-CH-77")
        self.assertContains(bike_resp, "FLT-EN-77")
        self.assertContains(bike_resp, "Green")
        self.assertContains(bike_resp, "DO-BIKE-77")
        self.assertContains(bike_resp, "Fresh showroom unit")
        self.assertNotContains(bike_resp, "DO-PART-88")

        # Filter = Spare Part
        sp_resp = self.client.get(reverse("web:grn_list") + "?type=spare_part")
        self.assertEqual(sp_resp.status_code, 200)
        self.assertContains(sp_resp, "FLT-01")
        self.assertContains(sp_resp, "Air Filter")
        self.assertContains(sp_resp, "DO-PART-88")
        self.assertContains(sp_resp, "2,000.00")
        self.assertContains(sp_resp, "Box of filters")
        self.assertNotContains(sp_resp, "FLT-CH-77")

    def test_advance_booking_ledger_bank_deposit_and_complete_to_sales_invoice(self):
        self.client.force_login(self.admin)
        bank = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK).first()
        bank.bank_name = "HBL Bank"
        bank.save(update_fields=["bank_name"])
        today = date.today().isoformat()

        # Receive bike via GRN
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "300000.00",
                "color": "Black",
                "chassis_number": "ADV-CH-01",
                "engine_number": "ADV-EN-01",
            },
            follow=True,
        )
        mc = Motorcycle.objects.get(chassis_number="ADV-CH-01")

        # 1. Create Advance Booking via Bank Transfer
        resp = self.client.post(
            reverse("web:reservations"),
            {
                "customer_name": "Kamran Ali",
                "customer_mobile": "0302-9998877",
                "customer_cnic": "35201-1122334-5",
                "motorcycle_id": mc.id,
                "payment_mode": "BANK_TRANSFER",
                "bank_account_id": bank.id,
                "deposit_amount": "50000.00",
                "reservation_date": today,
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Kamran Ali")
        self.assertContains(resp, "ADV-CH-01")
        self.assertContains(resp, "HBL Bank")
        self.assertContains(resp, "50,000.00")

        # Deposit MUST appear in Bank Transfer Ledger!
        bank_page = self.client.get(reverse("web:bank_ledger"))
        self.assertContains(bank_page, "Kamran Ali")
        self.assertContains(bank_page, "50,000.00")

        # 2. Complete Booking -> creates Sales Invoice in Sales Ledger!
        from apps.motorcycles.models import MotorcycleReservation
        from apps.sales.models import SalesInvoice

        res = MotorcycleReservation.objects.get(motorcycle=mc)
        comp = self.client.post(
            reverse("web:reservation_complete", args=[res.pk]),
            {
                "invoice_date": today,
                "sale_type": "CASH",
                "cash_bank_account_id": self.cash.id,
                "incl_sales_tax": "400000.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )
        self.assertEqual(comp.status_code, 200)
        res.refresh_from_db()
        mc.refresh_from_db()
        self.assertEqual(res.status, MotorcycleReservation.Status.CONVERTED)
        self.assertEqual(mc.status, Motorcycle.Status.SOLD)
        self.assertIsNotNone(res.converted_invoice_id)

        inv = SalesInvoice.objects.get(pk=res.converted_invoice_id)
        # Appears in Sales Invoices (Sales Ledger)
        inv_list = self.client.get(reverse("web:invoice_list"))
        self.assertContains(inv_list, inv.invoice_number)
        self.assertContains(inv_list, "Kamran Ali")
        # Appears as COMPLETED in Advance Booking Ledger with invoice link
        adv_page = self.client.get(reverse("web:reservations"))
        self.assertContains(adv_page, "COMPLETED")
        self.assertContains(adv_page, inv.invoice_number)
        # Remaining cash balance (404,000 - 50,000 deposit = 354,000) went to Cash Ledger!
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertContains(cash_page, "354,000.00")

        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(gl_account_net_debit("CUSTOMER_ADVANCE"), Decimal("0.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_advance_booking_credit_posts_to_party_ledger_and_completes(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "280000.00",
                "color": "Blue",
                "chassis_number": "ACR-CH-01",
                "engine_number": "ACR-EN-01",
            },
            follow=True,
        )
        mc = Motorcycle.objects.get(chassis_number="ACR-CH-01")
        # 1. Create Advance Booking on CREDIT -> posts to Customer's Party Ledger!
        resp = self.client.post(
            reverse("web:reservations"),
            {
                "customer_id": self.customer.id,
                "motorcycle_id": mc.id,
                "payment_mode": "CREDIT",
                "party_ledger_customer_id": self.customer.id,
                "deposit_amount": "40000.00",
                "reservation_date": today,
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        ar_acct = Account.objects.get(system_role=Account.SystemRole.AR)
        ar_page = self.client.get(reverse("web:ledger") + f"?account={ar_acct.id}")
        self.assertContains(ar_page, self.customer.name)
        self.assertContains(ar_page, "40,000.00")
        self.assertContains(ar_page, "Yamaha YBR 125 G (2026)")
        party_page = self.client.get(reverse("web:party_ledger"))
        self.assertNotContains(party_page, self.customer.name)

        # 2. Complete to Sales Invoice (Credit) -> nets cleanly on Party Ledger & clears CUSTOMER_ADVANCE
        from apps.motorcycles.models import MotorcycleReservation
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        res = MotorcycleReservation.objects.get(motorcycle=mc)
        self.client.post(
            reverse("web:reservation_complete", args=[res.pk]),
            {
                "invoice_date": today,
                "sale_type": "CREDIT",
                "incl_sales_tax": "350000.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )
        self.assertEqual(gl_account_net_debit("CUSTOMER_ADVANCE"), Decimal("0.00"))
        self.assertEqual(gl_account_net_debit("AR"), Decimal("353500.00"))  # 350,000 + 1% NEV
        self.assertTrue(run_reconciliation().all_ok)

    def test_advance_booking_crud_edit_status_and_delete(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "250000.00",
                "color": "Black",
                "chassis_number": "CRUD-RES-01",
                "engine_number": "CRUD-RSE-01",
            },
            follow=True,
        )
        mc = Motorcycle.objects.get(chassis_number="CRUD-RES-01")
        self.client.post(
            reverse("web:reservations"),
            {
                "customer_name": "Bilal Test",
                "customer_mobile": "0300-1112233",
                "motorcycle_id": mc.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "deposit_amount": "30000.00",
                "reservation_date": today,
            },
            follow=True,
        )
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation
        from apps.motorcycles.models import MotorcycleReservation

        res = MotorcycleReservation.objects.get(motorcycle=mc)
        self.assertEqual(res.status, MotorcycleReservation.Status.ACTIVE)

        # Edit customer details, notes & change status ACTIVE -> CANCELLED (refunds & releases bike!)
        edit_resp = self.client.post(
            reverse("web:reservation_edit", args=[res.pk]),
            {
                "customer_name": "Bilal Updated",
                "customer_mobile": "0300-9998887",
                "customer_cnic": "35202-0001112-3",
                "customer_address": "Lahore",
                "expires_at": today,
                "notes": "Cancelled per call",
                "status": "CANCELLED",
                "reason": "Customer requested refund",
            },
            follow=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        res.refresh_from_db()
        mc.refresh_from_db()
        self.assertEqual(res.status, MotorcycleReservation.Status.CANCELLED)
        self.assertEqual(mc.status, Motorcycle.Status.IN_STOCK)
        self.assertEqual(res.customer.name, "Bilal Updated")
        self.assertEqual(res.cancel_reason, "Customer requested refund")
        self.assertEqual(gl_account_net_debit("CUSTOMER_ADVANCE"), Decimal("0.00"))

        # Delete cancelled booking removes it cleanly
        self.client.post(reverse("web:reservation_delete", args=[res.pk]), follow=True)
        self.assertFalse(MotorcycleReservation.objects.filter(pk=res.pk).exists())
        self.assertTrue(run_reconciliation().all_ok)

    def test_add_new_motorcycle_model_saved_with_color_and_year(self):
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("web:motorcycle_models"),
            {
                "brand_name": "Honda",
                "model_name": "Pridor",
                "default_color": "Red",
                "model_year": "2026",
                "default_selling_price": "208900.00",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Pridor")
        self.assertContains(resp, "Red")
        self.assertContains(resp, "2026")
        v = MotorcycleVariant.objects.get(model__name="Pridor", model_year=2026)
        self.assertEqual(v.default_color, "Red")
        self.assertEqual(v.default_selling_price, Decimal("208900.00"))
        # Also appears in GRN dropdown
        grn_page = self.client.get(reverse("web:grn_create"))
        self.assertContains(grn_page, "Honda Pridor Standard (2026)")

    def test_motorcycle_models_full_crud_edit_search_delete_and_protect(self):
        self.client.force_login(self.admin)

        # 1. Create an unused model with variant
        self.client.post(
            reverse("web:motorcycle_models"),
            {
                "brand_name": "Honda",
                "model_name": "CB 150F",
                "variant_name": "SE",
                "default_color": "Grey",
                "model_year": "2026",
                "default_selling_price": "493900.00",
            },
            follow=True,
        )
        v = MotorcycleVariant.objects.get(model__name="CB 150F", name="SE")

        # 2. Search finds it
        search_resp = self.client.get(reverse("web:motorcycle_models") + "?q=CB 150F")
        self.assertContains(search_resp, "CB 150F")
        self.assertContains(search_resp, "493,900.00")

        # 3. Edit updates color, year, price & active flag
        edit_resp = self.client.post(
            reverse("web:motorcycle_model_edit", args=[v.pk]),
            {
                "brand_name": "Honda",
                "model_name": "CB 150F",
                "variant_name": "Special",
                "default_color": "Matte Black",
                "model_year": "2027",
                "default_selling_price": "510000.00",
                "is_active": "1",
            },
            follow=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        v.refresh_from_db()
        self.assertEqual(v.name, "Special")
        self.assertEqual(v.default_color, "Matte Black")
        self.assertEqual(v.model_year, 2027)
        self.assertEqual(v.default_selling_price, Decimal("510000.00"))
        self.assertTrue(v.is_active)

        # 4. Delete unused model permanently removes it
        self.client.post(reverse("web:motorcycle_model_delete", args=[v.pk]), follow=True)
        self.assertFalse(MotorcycleVariant.objects.filter(pk=v.pk).exists())

        # 5. Deleting a model referenced by stock safely deactivates it instead of crashing
        Motorcycle.objects.create(
            internal_id="MC-PROT-01",
            variant=self.variant,
            color="Blue",
            chassis_number="PROT-CH-01",
            engine_number="PROT-EN-01",
            purchase_date=date.today(),
            acquisition_cost=Decimal("250000.00"),
            supplier=self.supplier,
        )
        del_prot = self.client.post(
            reverse("web:motorcycle_model_delete", args=[self.variant.pk]), follow=True
        )
        self.assertContains(del_prot, "deactivated")
        self.variant.refresh_from_db()
        self.assertFalse(self.variant.is_active)
        # Hidden from new PO dropdown
        po_new = self.client.get(reverse("web:po_create"))
        self.assertNotContains(po_new, "Yamaha YBR 125 G")

    def test_same_model_multiple_colors_all_preserved(self):
        self.client.force_login(self.admin)
        for color in ("Black", "Red", "Silver"):
            self.client.post(
                reverse("web:motorcycle_models"),
                {
                    "brand_name": "Honda",
                    "model_name": "CD 70",
                    "variant_name": "Standard",
                    "default_color": color,
                    "model_year": "2026",
                    "default_selling_price": "157900.00",
                },
                follow=True,
            )
        colors = sorted(
            MotorcycleVariant.objects.filter(model__name="CD 70", model_year=2026).values_list(
                "default_color", flat=True
            )
        )
        self.assertEqual(colors, ["Black", "Red", "Silver"])
        models_page = self.client.get(reverse("web:motorcycle_models"))
        self.assertContains(models_page, "Black")
        self.assertContains(models_page, "Red")
        self.assertContains(models_page, "Silver")
        po_page = self.client.get(reverse("web:po_create"))
        self.assertContains(po_page, "CD 70 Standard (2026) — Black")
        self.assertContains(po_page, "CD 70 Standard (2026) — Red")
        self.assertContains(po_page, "CD 70 Standard (2026) — Silver")

    def test_grn_new_spare_part_is_saved_to_database_automatically(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        resp = self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": today,
                "item_type": "SPARE_PART",
                "spare_part_code": "BRK-99",
                "spare_part_name": "Front Brake Shoe",
                "qty": "10",
                "unit_cost": "450.00",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        part = SparePart.objects.get(item_code="BRK-99")
        self.assertEqual(part.name, "Front Brake Shoe")
        self.assertEqual(part.quantity_on_hand, Decimal("10.000"))
        self.assertEqual(part.default_purchase_price, Decimal("450.00"))
        # Bidirectional lookup now finds the newly saved part immediately!
        lookup = self.client.get(reverse("web:spare_part_lookup") + "?name=Front Brake Shoe")
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(lookup.json()["item_code"], "BRK-99")
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(gl_account_net_debit("SP_INVENTORY"), Decimal("4500.00"))
        self.assertEqual(gl_account_net_debit("GRNI"), Decimal("-4500.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_party_ledger_filters_suppliers_customers_and_all(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        atlas = Supplier.objects.get(name="Atlas Honda")
        other_sup = Supplier.objects.create(code="S-OTH", name="Pak Parts", phone="0300-2223334")

        # GRN from Atlas Honda
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": atlas.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "300000.00",
                "color": "Red",
                "chassis_number": "ATL-CH-01",
                "engine_number": "ATL-EN-01",
            },
            follow=True,
        )
        # GRN from Pak Parts
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": other_sup.id,
                "receipt_date": today,
                "item_type": "SPARE_PART",
                "spare_part_code": "PLG-01",
                "spare_part_name": "Spark Plug",
                "qty": "5",
                "unit_cost": "200.00",
            },
            follow=True,
        )

        # Filter by Atlas Honda -> shows ONLY Atlas Honda records
        atlas_page = self.client.get(reverse("web:party_ledger") + f"?party=SUPPLIER:{atlas.id}")
        self.assertEqual(atlas_page.status_code, 200)
        self.assertContains(atlas_page, "Atlas Honda")
        self.assertContains(atlas_page, "300,000.00")
        self.assertNotContains(atlas_page, "PLG-01")

        # Filter by All -> shows BOTH suppliers
        all_page = self.client.get(reverse("web:party_ledger") + "?party=ALL")
        self.assertEqual(all_page.status_code, 200)
        self.assertContains(all_page, "Atlas Honda")
        self.assertContains(all_page, "Pak Parts")
        self.assertContains(all_page, "300,000.00")
        self.assertContains(all_page, "1,000.00")

    def test_general_book_draft_balance_and_transfer_to_ledgers(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        elec_acct = Account.objects.get(code="5510")

        # 1. Save as draft first
        self.client.post(
            reverse("web:general_book"),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "LESCO",
                "where_spent": "Showroom electricity bill",
                "amount": "12500.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "action": "draft",
            },
            follow=True,
        )
        from apps.accounting.models import GeneralBookEntry
        from apps.accounting.reconciliation import run_reconciliation

        gb = GeneralBookEntry.objects.get(name="LESCO")
        self.assertEqual(gb.status, GeneralBookEntry.Status.DRAFT)
        self.assertIsNone(gb.voucher_id)

        # 2. Transfer to specific & Cash ledgers
        resp = self.client.post(
            reverse("web:general_book_transfer", args=[gb.pk]),
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        gb.refresh_from_db()
        self.assertEqual(gb.status, GeneralBookEntry.Status.POSTED)
        self.assertIsNotNone(gb.voucher_id)

        # Appears in Cash Ledger AND specific Electricity Account Ledger!
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertContains(cash_page, "LESCO")
        self.assertContains(cash_page, "12,500.00")
        acct_page = self.client.get(reverse("web:ledger") + f"?account={elec_acct.id}")
        self.assertContains(acct_page, "Showroom electricity bill")
        self.assertContains(acct_page, "12,500.00")
        self.assertTrue(run_reconciliation().all_ok)

    def test_edit_general_book_draft_and_posted_rebalances_ledgers(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        elec_acct = Account.objects.get(code="5510")

        # 1. Create Draft
        self.client.post(
            reverse("web:general_book"),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "LESCO",
                "where_spent": "Initial draft desc",
                "amount": "10000.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "action": "draft",
            },
            follow=True,
        )
        from apps.accounting.models import GeneralBookEntry, Voucher
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        gb = GeneralBookEntry.objects.get(name="LESCO")
        self.assertEqual(gb.status, GeneralBookEntry.Status.DRAFT)

        # 2. Edit Draft and transfer immediately
        self.client.post(
            reverse("web:general_book_edit", args=[gb.pk]),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "LESCO",
                "where_spent": "Updated bill desc",
                "amount": "12500.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "action": "transfer",
            },
            follow=True,
        )
        gb.refresh_from_db()
        v1 = gb.voucher
        self.assertEqual(gb.status, GeneralBookEntry.Status.POSTED)
        self.assertEqual(gb.amount, Decimal("12500.00"))
        self.assertEqual(gb.where_spent, "Updated bill desc")

        # 3. Edit already-posted entry -> reverses v1, posts replacement v2 (14,000.00)
        self.client.post(
            reverse("web:general_book_edit", args=[gb.pk]),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "LESCO",
                "where_spent": "Corrected electricity bill",
                "amount": "14000.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "reason": "Entered wrong amount",
                "action": "save",
            },
            follow=True,
        )
        v1.refresh_from_db()
        gb.refresh_from_db()
        self.assertEqual(v1.status, Voucher.Status.REVERSED)
        self.assertEqual(gb.voucher.status, Voucher.Status.POSTED)
        self.assertNotEqual(gb.voucher_id, v1.id)
        self.assertEqual(gb.amount, Decimal("14000.00"))
        self.assertEqual(gb.where_spent, "Corrected electricity bill")
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("-14000.00"))

        # 4. Second edit works cleanly too (EDIT_2) -> net 15,500.00
        self.client.post(
            reverse("web:general_book_edit", args=[gb.pk]),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "LESCO",
                "where_spent": "Final electricity bill",
                "amount": "15500.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "action": "save",
            },
            follow=True,
        )
        gb.refresh_from_db()
        self.assertEqual(gb.amount, Decimal("15500.00"))
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("-15500.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_delete_general_book_draft_and_posted_unwinds_ledgers(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        elec_acct = Account.objects.get(code="5510")

        from apps.accounting.models import GeneralBookEntry, Voucher
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        # 1. Delete a Draft entry
        self.client.post(
            reverse("web:general_book"),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "Temp Draft",
                "where_spent": "Mistake entry",
                "amount": "500.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "action": "draft",
            },
            follow=True,
        )
        draft = GeneralBookEntry.objects.get(name="Temp Draft")
        self.client.post(reverse("web:general_book_delete", args=[draft.pk]), follow=True)
        self.assertFalse(GeneralBookEntry.objects.filter(pk=draft.pk).exists())

        # 2. Post an entry, then delete it -> reverses voucher & unwinds Cash balance to 0
        self.client.post(
            reverse("web:general_book"),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "Posted Mistake",
                "where_spent": "Wrong bill",
                "amount": "8000.00",
                "target_account_id": elec_acct.id,
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "action": "transfer",
            },
            follow=True,
        )
        posted = GeneralBookEntry.objects.get(name="Posted Mistake")
        orig_voucher = posted.voucher
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("-8000.00"))

        resp = self.client.post(reverse("web:general_book_delete", args=[posted.pk]), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "reversal voucher")
        self.assertFalse(GeneralBookEntry.objects.filter(pk=posted.pk).exists())
        orig_voucher.refresh_from_db()
        self.assertEqual(orig_voucher.status, Voucher.Status.REVERSED)
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("0.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_general_book_multi_row_debitor_creditor(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        elec = Account.objects.get(code="5510")
        rent = Account.objects.get(code="5520")
        bank = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK).first()

        # Submit 2 entries on one page with explicit Debitor (Dr) and Creditor (Cr)
        resp = self.client.post(
            reverse("web:general_book"),
            {
                "row_date": [today, today],
                "row_debit_account_id": [str(elec.id), str(rent.id)],
                "row_credit_account_id": [str(self.cash.account_id), str(bank.account_id)],
                "row_name": ["LESCO", "Landlord"],
                "row_where_spent": ["Electricity bill", "Shop monthly rent"],
                "row_amount": ["4000.00", "25000.00"],
                "row_party_key": ["", ""],
                "action": "transfer",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "LESCO")
        self.assertContains(resp, "Landlord")
        self.assertContains(resp, "4,000.00")
        self.assertContains(resp, "25,000.00")

        from apps.accounting.models import GeneralBookEntry
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(GeneralBookEntry.objects.count(), 2)
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("-4000.00"))

        # Check Cash Ledger & Bank Ledger both reflect their exact rows
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertContains(cash_page, "LESCO")
        self.assertContains(cash_page, "4,000.00")
        bank_page = self.client.get(reverse("web:bank_ledger") + f"?account={bank.id}")
        self.assertContains(bank_page, "Landlord")
        self.assertContains(bank_page, "25,000.00")

        # Edit one Dr/Cr row (change Electricity from 4,000 -> 4,500)
        gb1 = GeneralBookEntry.objects.get(name="LESCO")
        self.client.post(
            reverse("web:general_book_edit", args=[gb1.pk]),
            {
                "entry_date": today,
                "name": "LESCO",
                "where_spent": "Corrected electricity bill",
                "amount": "4500.00",
                "debit_account_id": str(elec.id),
                "credit_account_id": str(self.cash.account_id),
                "action": "save",
            },
            follow=True,
        )
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("-4500.00"))

        # Same Debitor == Creditor rejected cleanly
        bad = self.client.post(
            reverse("web:general_book"),
            {
                "row_date": [today],
                "row_debit_account_id": [str(elec.id)],
                "row_credit_account_id": [str(elec.id)],
                "row_name": ["Self"],
                "row_where_spent": ["Invalid"],
                "row_amount": ["100.00"],
                "row_party_key": [""],
                "action": "transfer",
            },
            follow=True,
        )
        self.assertContains(bad, "cannot be the same account")
        self.assertEqual(GeneralBookEntry.objects.count(), 2)
        self.assertTrue(run_reconciliation().all_ok)

    def test_general_book_compound_1_to_10_balanced_posting(self):
        """1 Debitor (100k) -> 10 Creditors (10k each) and 1 Creditor (100k) -> 10 Debitors (10k each)."""
        self.client.force_login(self.admin)
        gb_page = self.client.get(reverse("web:general_book"))
        self.assertNotContains(gb_page, "Line details / name (optional)")
        self.assertNotContains(gb_page, "_party_key")
        today = date.today().isoformat()
        bank = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK).first()
        from apps.accounting.models import Voucher
        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        # Create 10 distinct target accounts
        split_accts = [
            Account.objects.create(
                code=f"57{i:02d}",
                name=f"Split Account {i}",
                account_type=Account.AccountType.EXPENSE,
                normal_balance=Account.NormalBalance.DR,
            )
            for i in range(1, 11)
        ]

        # 1. Unbalanced submission is strictly rejected
        bad = self.client.post(
            reverse("web:general_book"),
            {
                "batch_date": today,
                "batch_narration": "Should fail",
                "dr_account_id": [str(self.cash.account_id)],
                "dr_amount": ["100000.00"],
                "dr_description": ["Cash in"],
                "cr_account_id": [str(split_accts[0].id)],
                "cr_amount": ["90000.00"],
                "cr_description": ["Short"],
            },
            follow=True,
        )
        self.assertContains(bad, "NOT balanced")
        self.assertEqual(Voucher.objects.filter(source_type="GENERAL_BOOK_BATCH").count(), 0)

        # 2. 1 Debitor (Cash 100,000) -> 10 Creditors (10,000 each) marked RECEIVED
        r1 = self.client.post(
            reverse("web:general_book"),
            {
                "batch_date": today,
                "batch_type": "RECEIVED",
                "batch_narration": "1 Lac Cash split into 10 accounts",
                "dr_account_id": [str(self.cash.account_id)],
                "dr_amount": ["100000.00"],
                "dr_description": ["1 Lac received"],
                "cr_account_id": [str(a.id) for a in split_accts],
                "cr_amount": ["10000.00"] * 10,
                "cr_description": [f"Split #{i}" for i in range(1, 11)],
            },
            follow=True,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertContains(r1, "BALANCED")
        self.assertContains(r1, "100,000.00")
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("100000.00"))

        # 3. 1 Creditor (Bank 100,000) -> 10 Debitors (10,000 each) marked SPENT / PAID OUT
        r2 = self.client.post(
            reverse("web:general_book"),
            {
                "batch_date": today,
                "batch_type": "SPENT",
                "batch_narration": "1 Lac Bank split to 10 debitor accounts",
                "dr_account_id": [str(a.id) for a in split_accts],
                "dr_amount": ["10000.00"] * 10,
                "dr_description": [f"Paid #{i}" for i in range(1, 11)],
                "cr_account_id": [str(bank.account_id)],
                "cr_amount": ["100000.00"],
                "cr_description": ["1 Lac paid from bank"],
            },
            follow=True,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertContains(r2, "RECEIVED IN")
        self.assertContains(r2, "PAID OUT")
        self.assertEqual(Voucher.objects.filter(source_type="GENERAL_BOOK_BATCH").count(), 2)
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertContains(cash_page, "100,000.00")
        bank_page = self.client.get(reverse("web:bank_ledger") + f"?account={bank.id}")
        self.assertContains(bank_page, "100,000.00")
        self.assertTrue(run_reconciliation().all_ok)

    def test_create_new_ledger_from_general_book_with_initial_entry(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        resp = self.client.post(
            reverse("web:ledger_create"),
            {
                "name": "Fuel Expense",
                "account_type": "EXPENSE",
                "show_in_sidebar": "1",
                "person": "PSO Pump",
                "amount": "3500.00",
                "entry_date": today,
                "entry_type": "SPENT",
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "details": "Generator diesel",
                "next": "ledger",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        acct = Account.objects.get(name="Fuel Expense")
        self.assertEqual(acct.account_type, Account.AccountType.EXPENSE)
        self.assertTrue(acct.show_in_sidebar)
        self.assertContains(resp, "Fuel Expense")
        self.assertContains(resp, "Generator diesel")
        self.assertContains(resp, "3,500.00")

        # Shows in left sidebar on Dashboard!
        dash = self.client.get(reverse("web:dashboard"))
        self.assertContains(dash, reverse("web:custom_ledger", args=[acct.id]))
        self.assertContains(dash, "Fuel Expense")

        # Record a second entry directly inside the custom ledger page (1,500.00) -> Total 5,000.00
        add_resp = self.client.post(
            reverse("web:custom_ledger", args=[acct.id]),
            {
                "entry_date": today,
                "entry_type": "SPENT",
                "name": "Shell Pump",
                "where_spent": "Bike fuel refill",
                "amount": "1500.00",
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
            },
            follow=True,
        )
        self.assertContains(add_resp, "5,000.00")
        self.assertContains(add_resp, "Shell Pump")

        # Shows in Trial Balance with exact 5,000.00 debit!
        tb = self.client.get(reverse("web:trial_balance"))
        self.assertContains(tb, "Fuel Expense")
        self.assertContains(tb, "5,000.00")

        # Also appears in Cash Ledger!
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertContains(cash_page, "PSO Pump")
        self.assertContains(cash_page, "Generator diesel")
        self.assertContains(cash_page, "3,500.00")
        self.assertContains(cash_page, "Shell Pump")
        self.assertContains(cash_page, "1,500.00")

        # Unpin hides it from sidebar
        self.client.post(reverse("web:custom_ledger_toggle_sidebar", args=[acct.id]), follow=True)
        acct.refresh_from_db()
        self.assertFalse(acct.show_in_sidebar)
        dash_after = self.client.get(reverse("web:dashboard"))
        self.assertNotContains(dash_after, reverse("web:custom_ledger", args=[acct.id]))

        from apps.accounting.reconciliation import run_reconciliation

        self.assertTrue(run_reconciliation().all_ok)

    def test_create_ledger_with_both_entry_type(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        resp = self.client.post(
            reverse("web:ledger_create"),
            {
                "name": "Petty Operations",
                "account_type": "ASSET",
                "show_in_sidebar": "1",
                "person": "Cashier",
                "entry_date": today,
                "entry_type": "BOTH",
                "amount_in": "10000.00",
                "details_in": "Received from owner",
                "amount_out": "3000.00",
                "details_out": "Paid courier",
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "next": "ledger",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Received from owner")
        self.assertContains(resp, "Paid courier")
        self.assertContains(resp, "10,000.00")
        self.assertContains(resp, "3,000.00")
        self.assertContains(resp, "7,000.00")
        tb = self.client.get(reverse("web:trial_balance"))
        self.assertContains(tb, "Petty Operations")
        self.assertContains(tb, "7,000.00")

        from apps.accounting.reconciliation import run_reconciliation

        self.assertTrue(run_reconciliation().all_ok)

    def test_multi_bank_filtering_and_balance_sheet_rollup(self):
        self.client.force_login(self.admin)
        today = date.today().isoformat()
        # Add UBL and HBL banks
        self.client.post(
            reverse("web:bank_account_create"),
            {"bank_name": "UBL", "account_number": "PK00UBL123"},
            follow=True,
        )
        self.client.post(
            reverse("web:bank_account_create"),
            {"bank_name": "HBL", "account_number": "PK00HBL456"},
            follow=True,
        )
        ubl = CashBankAccount.objects.get(bank_name="UBL")
        hbl = CashBankAccount.objects.get(bank_name="HBL")
        capital = Account.objects.create(
            code="3900",
            name="Owner Capital Test",
            account_type=Account.AccountType.EQUITY,
            normal_balance=Account.NormalBalance.CR,
        )

        # Deposit 100,000 into UBL and 50,000 into HBL via General Book
        self.client.post(
            reverse("web:general_book"),
            {
                "entry_date": today,
                "entry_type": "RECEIVED",
                "name": "Owner",
                "where_spent": "UBL deposit",
                "amount": "100000.00",
                "target_account_id": capital.id,
                "payment_mode": "BANK_TRANSFER",
                "bank_account_id": ubl.id,
                "action": "transfer",
            },
            follow=True,
        )
        self.client.post(
            reverse("web:general_book"),
            {
                "entry_date": today,
                "entry_type": "RECEIVED",
                "name": "Owner",
                "where_spent": "HBL deposit",
                "amount": "50000.00",
                "target_account_id": capital.id,
                "payment_mode": "BANK_TRANSFER",
                "bank_account_id": hbl.id,
                "action": "transfer",
            },
            follow=True,
        )

        # Bank Ledger: UBL only -> 100,000; HBL only -> 50,000; All -> 150,000
        ubl_page = self.client.get(reverse("web:bank_ledger") + f"?account={ubl.id}")
        self.assertContains(ubl_page, "100,000.00")
        self.assertNotContains(ubl_page, "HBL deposit")

        hbl_page = self.client.get(reverse("web:bank_ledger") + f"?account={hbl.id}")
        self.assertContains(hbl_page, "50,000.00")
        self.assertNotContains(hbl_page, "UBL deposit")

        all_page = self.client.get(reverse("web:bank_ledger") + "?account=ALL")
        self.assertContains(all_page, "150,000.00")

        # Trial Balance: filter by UBL shows ONLY UBL (100,000); unfiltered shows both individually
        tb_ubl = self.client.get(reverse("web:trial_balance") + f"?bank={ubl.id}")
        self.assertContains(tb_ubl, "Bank - UBL")
        self.assertContains(tb_ubl, "100,000.00")
        self.assertNotContains(tb_ubl, "Bank - HBL")

        tb_all = self.client.get(reverse("web:trial_balance"))
        self.assertContains(tb_all, "Bank - UBL")
        self.assertContains(tb_all, "Bank - HBL")

        # Balance Sheet: rolls up into ONE single "Bank" line = 150,000.00 (NO UBL/HBL subdivision!)
        bs = self.client.get(reverse("web:balance_sheet"))
        self.assertContains(bs, "Bank")
        self.assertContains(bs, "150,000.00")
        self.assertNotContains(bs, "Bank - UBL")
        self.assertNotContains(bs, "Bank - HBL")
        self.assertContains(bs, "Assets = Liabilities + Equity")

        from apps.accounting.reconciliation import run_reconciliation

        self.assertTrue(run_reconciliation().all_ok)

        # Rename HBL -> MCB and verify updated everywhere
        edit_resp = self.client.post(
            reverse("web:bank_account_edit", args=[hbl.id]),
            {"bank_name": "MCB", "account_number": "PK99MCB789"},
            follow=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        hbl.refresh_from_db()
        self.assertEqual(hbl.bank_name, "MCB")
        self.assertEqual(hbl.display_name, "MCB")
        self.assertEqual(hbl.account_number, "PK99MCB789")
        self.assertEqual(hbl.account.name, "Bank - MCB")
        tb_mcb = self.client.get(reverse("web:trial_balance"))
        self.assertContains(tb_mcb, "Bank - MCB")
        self.assertNotContains(tb_mcb, "Bank - HBL")

    def test_po_fifo_allocation_across_two_orders_to_supplier_ledger(self):
        """PO#1 (10 @ 230k + 2 CG125 @ 235k), PO#2 (20 @ 245k) -> receive 15 pulls 10 from PO#1 + 5 from PO#2."""
        self.client.force_login(self.admin)
        atlas = Supplier.objects.get(name="Atlas Honda")
        honda = MotorcycleBrand.objects.create(name="Honda")
        cg_model = MotorcycleModel.objects.create(brand=honda, name="CG 125", engine_cc=125)
        cg_variant = MotorcycleVariant.objects.create(
            model=cg_model, name="Standard", model_year=2026, default_color="Red"
        )

        # 1. Place PO #1 (multi-model order with different prices)
        r1 = self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-01",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id), str(cg_variant.id)],
                "line_qty": ["10", "2"],
                "line_unit_price": ["230000.00", "235000.00"],
                "notes": "First batch order",
            },
            follow=True,
        )
        self.assertEqual(r1.status_code, 200)

        # 2. Place PO #2 (newer order with changed price)
        r2 = self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-10",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["20"],
                "line_unit_price": ["245000.00"],
                "notes": "Second batch order (new price)",
            },
            follow=True,
        )
        self.assertEqual(r2.status_code, 200)

        from apps.purchasing.models import PurchaseOrder

        po1, po2 = list(PurchaseOrder.objects.order_by("order_date", "id"))
        self.assertTrue(po1.po_number.startswith("PO-"))
        self.assertTrue(po2.po_number.startswith("PO-"))
        self.assertEqual(po1.total_amount, Decimal("2770000.00"))  # 2,300,000 + 470,000
        self.assertEqual(po2.total_amount, Decimal("4900000.00"))

        # Check PO list renders exact computed Line Totals
        self.assertContains(r2, "2,300,000.00")
        self.assertContains(r2, "470,000.00")
        self.assertContains(r2, "4,900,000.00")

        # 3. Preview FIFO allocation for receiving 15 units of self.variant
        prev = self.client.get(
            reverse("web:po_allocation_preview"),
            {
                "supplier_id": atlas.id,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "qty": "15",
            },
        )
        self.assertEqual(prev.status_code, 200)
        pdata = prev.json()
        self.assertTrue(pdata["ok"])
        self.assertTrue(pdata["sufficient"])
        self.assertEqual(pdata["total_amount"], "3525000.00")
        self.assertEqual(len(pdata["slices"]), 2)
        self.assertEqual(pdata["slices"][0]["po_number"], po1.po_number)
        self.assertEqual(Decimal(pdata["slices"][0]["qty"]), Decimal("10"))
        self.assertEqual(pdata["slices"][0]["unit_price"], "230000.00")
        self.assertEqual(pdata["slices"][1]["po_number"], po2.po_number)
        self.assertEqual(Decimal(pdata["slices"][1]["qty"]), Decimal("5"))
        self.assertEqual(pdata["slices"][1]["unit_price"], "245000.00")

        # 4. Receive 15 bikes -> posts 1 GRN = 3,525,000.00 to Atlas Honda's Party Ledger
        rcv = self.client.post(
            reverse("web:po_receive"),
            {
                "supplier_id": atlas.id,
                "receipt_date": "2026-12-15",
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "qty": "15",
                "bike_color": ["Black"] * 15,
                "bike_chassis": [f"FIFO-CH-{i:02d}" for i in range(1, 16)],
                "bike_engine": [f"FIFO-EN-{i:02d}" for i in range(1, 16)],
                "delivery_note_ref": "DO-FIFO-15",
            },
            follow=True,
        )
        self.assertEqual(rcv.status_code, 200)
        self.assertContains(rcv, "3,525,000.00")
        self.assertContains(rcv, "Atlas Honda")

        self.assertEqual(
            Motorcycle.objects.filter(
                chassis_number__startswith="FIFO-CH-", acquisition_cost=Decimal("230000.00")
            ).count(),
            10,
        )
        self.assertEqual(
            Motorcycle.objects.filter(
                chassis_number__startswith="FIFO-CH-", acquisition_cost=Decimal("245000.00")
            ).count(),
            5,
        )
        po1.refresh_from_db()
        po2.refresh_from_db()
        self.assertEqual(po1.status, PurchaseOrder.Status.PARTIALLY_RECEIVED)  # 2 CG125 still open
        self.assertEqual(po2.status, PurchaseOrder.Status.PARTIALLY_RECEIVED)  # 15 left on PO2

        # 5. Receive the remaining 2 CG 125 from PO #1 -> PO #1 becomes COMPLETED
        self.client.post(
            reverse("web:po_receive"),
            {
                "supplier_id": atlas.id,
                "receipt_date": "2026-12-16",
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": cg_variant.id,
                "qty": "2",
                "bike_color": ["Red", "Red"],
                "bike_chassis": ["CG-FIFO-01", "CG-FIFO-02"],
                "bike_engine": ["CGE-FIFO-01", "CGE-FIFO-02"],
            },
            follow=True,
        )
        po1.refresh_from_db()
        self.assertEqual(po1.status, PurchaseOrder.Status.COMPLETED)

        # PO #1 appears under Completed Orders filter with GRN trace
        completed_page = self.client.get(reverse("web:po_list") + "?status=completed")
        self.assertContains(completed_page, po1.po_number)
        self.assertContains(completed_page, "COMPLETED")
        self.assertContains(completed_page, "<th>Model</th>")
        self.assertContains(completed_page, "<th>Color</th>")
        self.assertContains(completed_page, "<td><strong>CG 125</strong></td>")
        self.assertContains(completed_page, "<td>Red</td>")
        self.assertNotContains(completed_page, "Honda CG 125 Standard (2026)")
        self.assertContains(completed_page, '<td class="num">10</td>')
        self.assertContains(completed_page, '<td class="num">2</td>')
        self.assertNotContains(completed_page, '<th class="num">Received</th>')
        self.assertNotContains(completed_page, '<th class="num">Remaining</th>')
        self.assertNotContains(completed_page, ".000")
        self.assertNotContains(completed_page, po2.po_number)

        # Received bikes are immediately visible in Motorcycle Stock searchable by PO #
        stock_page = self.client.get(reverse("web:motorcycles") + f"?q={po1.po_number}")
        self.assertContains(stock_page, "FIFO-CH-01")
        self.assertContains(stock_page, "CG-FIFO-01")
        self.assertContains(stock_page, "IN_STOCK")
        self.assertContains(stock_page, "Atlas Honda")
        self.assertContains(stock_page, po1.po_number)
        self.assertContains(stock_page, "230,000.00")

        # Open PO #2 shows prefilled Receive button
        open_page = self.client.get(reverse("web:po_list") + "?status=open")
        self.assertContains(open_page, po2.po_number)
        self.assertContains(open_page, f"variant_id={self.variant.id}&amp;qty=15")

        party_page = self.client.get(reverse("web:party_ledger") + f"?party=SUPPLIER:{atlas.id}")
        self.assertContains(party_page, "3,525,000.00")
        self.assertContains(party_page, "470,000.00")

        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(gl_account_net_debit("MC_INVENTORY"), Decimal("3995000.00"))
        self.assertEqual(gl_account_net_debit("GRNI"), Decimal("-3995000.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_po_receive_shortage_rolls_back_and_spare_parts_fifo(self):
        self.client.force_login(self.admin)
        atlas = Supplier.objects.get(name="Atlas Honda")
        # Order 4 @ 300, then 6 @ 350
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-01",
                "order_type": "SPARE_PART",
                "line_part_code": [self.part.item_code],
                "line_part_name": [self.part.name],
                "line_qty": ["4"],
                "line_unit_price": ["300.00"],
            },
            follow=True,
        )
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-05",
                "order_type": "SPARE_PART",
                "line_part_code": [self.part.item_code],
                "line_part_name": [self.part.name],
                "line_qty": ["6"],
                "line_unit_price": ["350.00"],
            },
            follow=True,
        )
        from apps.purchasing.models import GoodsReceivedNote, PurchaseOrder

        # Try receiving 12 (shortage of 2) -> rejected cleanly with no GRN created
        bad = self.client.post(
            reverse("web:po_receive"),
            {
                "supplier_id": atlas.id,
                "receipt_date": "2026-12-08",
                "item_type": "SPARE_PART",
                "spare_part_code": self.part.item_code,
                "sp_qty": "12",
            },
            follow=True,
        )
        self.assertContains(bad, "cannot receive 12")
        self.assertEqual(GoodsReceivedNote.objects.count(), 0)

        # Receive 7 -> 4 @ 300 (1,200) + 3 @ 350 (1,050) = 2,250.00
        ok = self.client.post(
            reverse("web:po_receive"),
            {
                "supplier_id": atlas.id,
                "receipt_date": "2026-12-08",
                "item_type": "SPARE_PART",
                "spare_part_code": self.part.item_code,
                "sp_qty": "7",
            },
            follow=True,
        )
        self.assertEqual(ok.status_code, 200)
        self.assertContains(ok, "2,250.00")
        po1, po2 = list(PurchaseOrder.objects.order_by("order_date", "id"))
        self.assertEqual(po1.status, PurchaseOrder.Status.COMPLETED)
        self.assertEqual(po2.status, PurchaseOrder.Status.PARTIALLY_RECEIVED)

        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation

        self.assertEqual(gl_account_net_debit("SP_INVENTORY"), Decimal("2250.00"))
        self.assertEqual(gl_account_net_debit("GRNI"), Decimal("-2250.00"))
        self.assertTrue(run_reconciliation().all_ok)

    def test_po_payment_mode_cash_bank_and_credit_double_entry(self):
        """Placing PO via Cash, Bank Transfer, or Credit posts to the exact matching ledger."""
        self.client.force_login(self.admin)
        atlas = Supplier.objects.get(name="Atlas Honda")
        bank = CashBankAccount.objects.filter(kind=CashBankAccount.Kind.BANK).first()
        bank.bank_name = "Meezan Bank"
        bank.save(update_fields=["bank_name"])

        # 1. CASH order: 2 bikes @ 200,000 = 400,000
        r_cash = self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-20",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["2"],
                "line_unit_price": ["200000.00"],
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
            },
            follow=True,
        )
        self.assertEqual(r_cash.status_code, 200)
        self.assertContains(r_cash, "CASH")

        # 2. BANK_TRANSFER order: 5 spare parts @ 1,000 = 5,000
        r_bank = self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-21",
                "order_type": "SPARE_PART",
                "line_part_code": [self.part.item_code],
                "line_part_name": [self.part.name],
                "line_qty": ["5"],
                "line_unit_price": ["1000.00"],
                "payment_mode": "BANK_TRANSFER",
                "bank_account_id": bank.id,
            },
            follow=True,
        )
        self.assertEqual(r_bank.status_code, 200)
        self.assertContains(r_bank, "BANK")
        self.assertContains(r_bank, "Meezan Bank")

        # 3. CREDIT order: 1 bike @ 210,000 -> no payment voucher at placement
        r_cred = self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-22",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["1"],
                "line_unit_price": ["210000.00"],
                "payment_mode": "CREDIT",
            },
            follow=True,
        )
        self.assertEqual(r_cred.status_code, 200)
        self.assertContains(r_cred, "CREDIT")

        from apps.accounting.reconciliation import gl_account_net_debit, run_reconciliation
        from apps.purchasing.models import PurchaseOrder

        po_cash, po_bank, po_cred = list(PurchaseOrder.objects.order_by("order_date", "id"))
        self.assertIsNotNone(po_cash.voucher_id)
        self.assertIsNotNone(po_bank.voucher_id)
        self.assertIsNone(po_cred.voucher_id)

        # Cash Ledger shows PO # + Atlas Honda + 400,000.00
        cash_page = self.client.get(reverse("web:cash_ledger"))
        self.assertContains(cash_page, po_cash.po_number)
        self.assertContains(cash_page, "Atlas Honda")
        self.assertContains(cash_page, "400,000.00")

        # Bank Transfer Ledger shows PO # + Meezan Bank + Atlas Honda + 5,000.00
        bank_page = self.client.get(reverse("web:bank_ledger") + f"?account={bank.id}")
        self.assertContains(bank_page, po_bank.po_number)
        self.assertContains(bank_page, "Meezan Bank")
        self.assertContains(bank_page, "Atlas Honda")
        self.assertContains(bank_page, "5,000.00")

        # Supplier Party Ledger shows ONLY order advances (400,000 + 5,000), NOT Cash/Bank statement lines
        party_page = self.client.get(reverse("web:party_ledger") + f"?party=SUPPLIER:{atlas.id}")
        self.assertContains(party_page, po_cash.po_number)
        self.assertContains(party_page, po_bank.po_number)
        self.assertContains(party_page, "400,000.00")
        self.assertContains(party_page, "5,000.00")
        self.assertContains(party_page, "Supplier Advances")
        self.assertNotContains(party_page, "1120")
        self.assertNotContains(party_page, "1100")
        # Sidebar renders every ledger link inside scrollable sidebar
        self.assertContains(party_page, "Cash Ledger")
        self.assertContains(party_page, "Party Ledger")
        self.assertContains(party_page, "Bank Ledger")
        self.assertContains(party_page, "Account Ledger")
        self.assertContains(party_page, "height: 100vh;")

        self.assertEqual(gl_account_net_debit("SUPPLIER_ADVANCE"), Decimal("405000.00"))
        self.assertEqual(gl_account_net_debit("CASH"), Decimal("-400000.00"))
        self.assertTrue(run_reconciliation().all_ok)

        # Trial Balance displays supplier name (Atlas Honda) alongside Supplier Advances
        tb_adv = self.client.get(reverse("web:trial_balance"))
        self.assertContains(tb_adv, "Supplier Advances")
        self.assertContains(tb_adv, "Atlas Honda")
        self.assertContains(tb_adv, "405,000.00")

    def test_stock_reports_company_inventory_sales_and_graphs(self):
        self.client.force_login(self.admin)
        atlas = Supplier.objects.get(name="Atlas Honda")
        today = date.today().isoformat()

        # Place PO for 5 bikes @ 200,000 = 1,000,000
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": today,
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["5"],
                "line_unit_price": ["200000.00"],
                "payment_mode": "CREDIT",
            },
            follow=True,
        )
        # Receive 3 bikes (leaves 2 at company!)
        self.client.post(
            reverse("web:po_receive"),
            {
                "supplier_id": atlas.id,
                "receipt_date": today,
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "qty": "3",
                "bike_color": ["Black", "Black", "Black"],
                "bike_chassis": ["RPT-CH-01", "RPT-CH-02", "RPT-CH-03"],
                "bike_engine": ["RPT-EN-01", "RPT-EN-02", "RPT-EN-03"],
            },
            follow=True,
        )
        # Sell 1 bike @ 230,000 incl. tax (leaves 2 in inventory!)
        self.client.post(
            reverse("web:new_sale"),
            {
                "invoice_date": today,
                "sale_type": "CASH",
                "cash_bank_account_id": self.cash.id,
                "customer_name": "Report Buyer",
                "customer_mobile": "0300-5551234",
                "item_type": "MOTORCYCLE",
                "chassis_number": "RPT-CH-01",
                "incl_sales_tax": "230000.00",
                "sales_tax_rate": "18",
            },
            follow=True,
        )

        # Report 1: Company Stock (2 pending = 400,000 | 3 received = 600,000)
        r_comp = self.client.get(reverse("web:stock_reports") + "?report=company&view=both")
        self.assertEqual(r_comp.status_code, 200)
        self.assertContains(r_comp, "size: A4 landscape;")
        self.assertContains(r_comp, "400,000.00")
        self.assertContains(r_comp, "600,000.00")
        self.assertContains(r_comp, "1,000,000.00")
        self.assertContains(r_comp, "chart.js")

        # Report 2: Inventory & Sales (2 in inventory = 400,000 cost | 1 sold = 230,000)
        r_inv = self.client.get(reverse("web:stock_reports") + "?report=inventory&view=graphs")
        self.assertEqual(r_inv.status_code, 200)
        self.assertContains(r_inv, "400,000.00")
        self.assertContains(r_inv, "230,000.00")
        self.assertContains(r_inv, "unitsChart")
        self.assertContains(r_inv, "amountChart")
        self.assertContains(r_inv, "shareChart")

        r_inv_tbl = self.client.get(reverse("web:stock_reports") + "?report=inventory&view=table")
        self.assertContains(r_inv_tbl, "Black")
        self.assertContains(r_inv_tbl, "230,000.00")

    def test_variant_price_lookup_prefers_po_then_grn_then_model_default(self):
        self.client.force_login(self.admin)
        atlas = Supplier.objects.get(name="Atlas Honda")
        self.variant.default_selling_price = Decimal("208900.00")
        self.variant.save(update_fields=["default_selling_price"])
        url = reverse("web:variant_price_lookup")

        # 1. Supplier == __OTHER__ -> manual mode (never autofill)
        other_resp = self.client.get(url, {"supplier_id": "__OTHER__", "variant_id": self.variant.id})
        self.assertEqual(other_resp.status_code, 200)
        self.assertFalse(other_resp.json()["found"])
        self.assertEqual(other_resp.json()["source"], "manual")

        # 2. No PO/GRN yet -> falls back to model default price
        def_resp = self.client.get(url, {"supplier_id": atlas.id, "variant_id": self.variant.id})
        self.assertEqual(def_resp.status_code, 200)
        self.assertTrue(def_resp.json()["found"])
        self.assertEqual(def_resp.json()["source"], "model_default")
        self.assertEqual(def_resp.json()["unit_price"], "208900.00")

        # 3. After a GRN from Atlas Honda -> GRN cost wins over model default
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": atlas.id,
                "receipt_date": "2026-12-01",
                "item_type": "MOTORCYCLE_VARIANT",
                "variant_id": self.variant.id,
                "unit_cost": "225000.00",
                "color": "Red",
                "chassis_number": "PRC-CH-01",
                "engine_number": "PRC-EN-01",
            },
            follow=True,
        )
        grn_resp = self.client.get(url, {"supplier_id": atlas.id, "variant_id": self.variant.id})
        self.assertEqual(grn_resp.json()["source"], "grn")
        self.assertEqual(grn_resp.json()["unit_price"], "225000.00")

        # 4. After a PO for Atlas Honda -> latest PO price wins over GRN
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-05",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["3"],
                "line_unit_price": ["232500.00"],
                "payment_mode": "CREDIT",
            },
            follow=True,
        )
        po_resp = self.client.get(url, {"supplier_id": atlas.id, "variant_id": self.variant.id})
        self.assertEqual(po_resp.json()["source"], "po")
        self.assertEqual(po_resp.json()["unit_price"], "232500.00")

    def test_po_save_and_print_shows_only_filled_fields(self):
        from apps.purchasing.models import PurchaseOrder

        self.client.force_login(self.admin)
        form_page = self.client.get(reverse("web:po_create"))
        self.assertEqual(form_page.status_code, 200)
        self.assertContains(form_page, "printPoForm()")
        self.assertContains(form_page, "Save &amp; Print")
        self.assertContains(form_page, "Save Order")
        self.assertContains(form_page, 'id="po-print-preview"')

        atlas = Supplier.objects.get(name="Atlas Honda")
        self.variant.default_color = "Red"
        self.variant.save(update_fields=["default_color"])

        # Save & Print with optional fields left blank
        resp = self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-28",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["3"],
                "line_unit_price": ["200000.00"],
                "payment_mode": "CREDIT",
                "print_after_save": "1",
            },
            follow=False,
        )
        po = PurchaseOrder.objects.get(supplier=atlas, order_date=date(2026, 12, 28))
        expected_url = reverse("web:po_detail", args=[po.pk]) + "?print=1"
        self.assertRedirects(resp, expected_url)

        detail_page = self.client.get(expected_url)
        self.assertEqual(detail_page.status_code, 200)
        self.assertContains(detail_page, po.po_number)
        self.assertContains(detail_page, "<th>Model</th>")
        self.assertContains(detail_page, "<th>Color</th>")
        self.assertContains(detail_page, "Red")
        self.assertContains(detail_page, '<td class="num">3</td>')
        self.assertContains(detail_page, "600,000.00")
        self.assertContains(detail_page, "window.print()")
        self.assertNotContains(detail_page, ".000")
        self.assertNotContains(detail_page, "Expected Delivery:")
        self.assertNotContains(detail_page, "Account:")
        self.assertNotContains(detail_page, "Notes")

        # Save with optional fields filled -> they appear on print slip
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-29",
                "expected_delivery_date": "2027-01-05",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["1"],
                "line_unit_price": ["205000.00"],
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
                "notes": "Urgent showroom stock",
            },
        )
        po2 = PurchaseOrder.objects.get(supplier=atlas, order_date=date(2026, 12, 29))
        detail2 = self.client.get(reverse("web:po_detail", args=[po2.pk]))
        self.assertContains(detail2, "Expected Delivery:")
        self.assertContains(detail2, "Account:")
        self.assertContains(detail2, "Urgent showroom stock")

        list_page = self.client.get(reverse("web:po_list"))
        self.assertContains(list_page, reverse("web:po_detail", args=[po.pk]))

    def test_ledger_account_selector_has_search_option(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse("web:ledger"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="ledger-account-picker"')
        self.assertContains(page, 'id="ledger-account-select"')
        self.assertContains(page, "ledger-account-search")
        self.assertContains(page, 'data-search="')
        self.assertContains(page, "Search account code, name, or type...")

    def test_erase_all_data_wipes_transactions_preserves_setup_and_triggers(self):
        from django.contrib.auth import get_user_model
        from django.db import connection

        from apps.accounting.models import Account, CashBankAccount, FiscalYear, GeneralBookEntry, Voucher, VoucherLine
        from apps.accounting.reconciliation import run_reconciliation
        from apps.core.models import AuditLog, DocumentSequence
        from apps.motorcycles.models import Motorcycle, MotorcycleVariant
        from apps.purchasing.models import GoodsReceivedNote, PurchaseOrder
        from apps.sales.models import SalesInvoice
        from apps.spare_parts.models import FIFOLayer, SparePart, StockMovement

        self.client.force_login(self.admin)
        dash = self.client.get(reverse("web:dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Erase All Data")
        self.assertContains(dash, 'id="eraseAllDataModal"')
        self.assertContains(dash, "All entered data will be permanently erased.")

        # Load real PostgreSQL triggers in test DB so we verify trigger disable/re-enable end-to-end
        if connection.vendor == "postgresql":
            from pathlib import Path

            sql_path = Path(__file__).resolve().parent.parent / "db" / "postgresql_triggers.sql"
            with connection.cursor() as cur:
                cur.execute("SET CONSTRAINTS ALL IMMEDIATE;")
                cur.execute(sql_path.read_text(encoding="utf-8"))

        # Seed some transactional data (Cash PO + GRN of spare parts)
        atlas = Supplier.objects.get(name="Atlas Honda")
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-28",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["2"],
                "line_unit_price": ["200000.00"],
                "payment_mode": "CASH",
                "cash_account_id": self.cash.id,
            },
        )
        self.client.post(
            reverse("web:grn_create"),
            {
                "supplier_id": self.supplier.id,
                "receipt_date": "2026-12-28",
                "item_type": "SPARE_PART",
                "spare_part_code": self.part.item_code,
                "spare_part_name": self.part.name,
                "qty": "5",
                "unit_cost": "1000.00",
            },
        )
        self.assertGreater(PurchaseOrder.objects.count(), 0)
        self.assertGreater(Voucher.objects.count(), 0)
        self.assertGreater(FIFOLayer.objects.count(), 0)

        # Missing checkbox -> refused, nothing erased
        self.client.post(reverse("web:erase_all_data"), {}, follow=True)
        self.assertGreater(PurchaseOrder.objects.count(), 0)
        self.assertGreater(Voucher.objects.count(), 0)

        # Non-staff user -> refused, nothing erased
        User = get_user_model()
        clerk = User.objects.create_user(username="clerk_test", password="pw", is_staff=False, is_superuser=False)
        self.client.force_login(clerk)
        self.client.post(reverse("web:erase_all_data"), {"confirm_erase": "YES"}, follow=True)
        self.assertGreater(PurchaseOrder.objects.count(), 0)

        acct_count = Account.objects.count()
        cb_count = CashBankAccount.objects.count()
        fy_count = FiscalYear.objects.count()
        sup_count = Supplier.objects.count()
        cust_count = Customer.objects.count()
        var_count = MotorcycleVariant.objects.count()
        part_count = SparePart.objects.count()

        # Admin confirmed erase -> wipes all entered data, keeps setup & triggers
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("web:erase_all_data"), {"confirm_erase": "YES"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "All entered transactions, stock, and ledger entries have been erased.")

        for model in (
            VoucherLine, Voucher, PurchaseOrder, GoodsReceivedNote,
            SalesInvoice, Motorcycle, FIFOLayer, StockMovement, GeneralBookEntry, AuditLog,
        ):
            self.assertEqual(model.objects.count(), 0, f"{model.__name__} was not cleared")

        self.part.refresh_from_db()
        self.assertEqual(self.part.quantity_on_hand, Decimal("0.000"))
        self.assertEqual(self.part.quantity_reserved, Decimal("0.000"))
        self.assertFalse(DocumentSequence.objects.exclude(next_number=1).exists())

        # Master/software setup preserved
        self.assertEqual(Account.objects.count(), acct_count)
        self.assertEqual(CashBankAccount.objects.count(), cb_count)
        self.assertEqual(FiscalYear.objects.count(), fy_count)
        self.assertEqual(Supplier.objects.count(), sup_count)
        self.assertEqual(Customer.objects.count(), cust_count)
        self.assertEqual(MotorcycleVariant.objects.count(), var_count)
        self.assertEqual(SparePart.objects.count(), part_count)
        self.assertTrue(run_reconciliation().all_ok)

        # Verify custom PostgreSQL triggers remain enabled ('O')
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute("SELECT tgname, tgenabled FROM pg_trigger WHERE tgname LIKE 'trg_%' AND NOT tgisinternal;")
                rows = cur.fetchall()
            self.assertGreater(len(rows), 0)
            for tgname, tgenabled in rows:
                self.assertEqual(tgenabled, "O", f"Trigger {tgname} is not enabled!")

        # Software still works cleanly: new PO starts fresh at sequence 1
        self.client.post(
            reverse("web:po_create"),
            {
                "supplier_id": atlas.id,
                "order_date": "2026-12-28",
                "order_type": "MOTORCYCLE_VARIANT",
                "line_variant_id": [str(self.variant.id)],
                "line_qty": ["1"],
                "line_unit_price": ["200000.00"],
                "payment_mode": "CREDIT",
            },
        )
        new_po = PurchaseOrder.objects.get()
        self.assertTrue(new_po.po_number.endswith("-000001"))
