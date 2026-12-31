from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

app_name = "web"

urlpatterns = [
    path("login/", auth_views.LoginView.as_view(template_name="registration/login.html"), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),

    # Dashboard
    path("", views.dashboard, name="dashboard"),
    path("dashboard/erase-all-data/", views.erase_all_data, name="erase_all_data"),

    # Financial Reports
    path("reports/trial-balance/", views.trial_balance, name="trial_balance"),
    path("reports/profit-loss/", views.profit_loss, name="profit_loss"),
    path("reports/balance-sheet/", views.balance_sheet, name="balance_sheet"),
    path("reports/ledger/", views.ledger, name="ledger"),
    path("reports/custom-ledger/<int:account_id>/", views.custom_ledger, name="custom_ledger"),
    path(
        "reports/custom-ledger/<int:account_id>/toggle-sidebar/",
        views.custom_ledger_toggle_sidebar,
        name="custom_ledger_toggle_sidebar",
    ),
    path("ledgers/new/", views.ledger_create, name="ledger_create"),
    path("reports/cash-ledger/", views.cash_ledger, name="cash_ledger"),
    path("reports/party-ledger/", views.party_ledger, name="party_ledger"),
    path("reports/bank-ledger/", views.bank_ledger, name="bank_ledger"),
    path("reports/bank-ledger/add-bank/", views.bank_account_create, name="bank_account_create"),
    path("reports/bank-ledger/<int:pk>/edit/", views.bank_account_edit, name="bank_account_edit"),
    path("reports/purchased-accounts/", views.purchased_accounts_ledger, name="purchased_accounts"),
    path("reports/stock-reports/", views.stock_reports, name="stock_reports"),

    # Operations
    path("motorcycles/", views.motorcycles, name="motorcycles"),
    path("api/motorcycles/by-chassis/", views.motorcycle_lookup_by_chassis, name="motorcycle_lookup_by_chassis"),
    path("api/motorcycles/variant-price/", views.variant_price_lookup, name="variant_price_lookup"),
    path("api/spare-parts/lookup/", views.spare_part_lookup, name="spare_part_lookup"),
    path("reservations/", views.reservations, name="reservations"),
    path("reservations/<int:pk>/edit/", views.reservation_edit, name="reservation_edit"),
    path("reservations/<int:pk>/delete/", views.reservation_delete, name="reservation_delete"),
    path("reservations/<int:pk>/complete/", views.reservation_complete, name="reservation_complete"),
    path("reservations/<int:pk>/cancel/", views.reservation_cancel, name="reservation_cancel"),
    path("spare-parts/", views.spare_parts, name="spare_parts"),
    path("orders/", views.po_list, name="po_list"),
    path("orders/new/", views.po_create, name="po_create"),
    path("orders/receive/", views.po_receive, name="po_receive"),
    path("orders/<int:pk>/", views.po_detail, name="po_detail"),
    path("api/orders/preview-allocation/", views.po_allocation_preview, name="po_allocation_preview"),
    path("grns/", views.grn_list, name="grn_list"),
    path("grns/new/", views.grn_create, name="grn_create"),
    path("bills/", views.bill_list, name="bill_list"),
    path("sales/new/", views.invoice_create, name="new_sale"),
    path("invoices/", views.invoice_list, name="invoice_list"),
    path("invoices/new/", views.invoice_create, name="invoice_create"),
    path("invoices/<int:pk>/", views.invoice_detail, name="invoice_detail"),
    path("vouchers/", views.voucher_list, name="voucher_list"),
    path("vouchers/<int:pk>/", views.voucher_detail, name="voucher_detail"),
    path("general-book/", views.general_book, name="general_book"),
    path("general-book/<int:pk>/transfer/", views.general_book_transfer, name="general_book_transfer"),
    path("general-book/<int:pk>/edit/", views.general_book_edit, name="general_book_edit"),
    path("general-book/<int:pk>/delete/", views.general_book_delete, name="general_book_delete"),
    path("parties/", views.parties, name="parties"),
    path("models/", views.motorcycle_models, name="motorcycle_models"),
    path("models/<int:pk>/edit/", views.motorcycle_model_edit, name="motorcycle_model_edit"),
    path("models/<int:pk>/delete/", views.motorcycle_model_delete, name="motorcycle_model_delete"),
]
