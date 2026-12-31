from django.contrib import admin

from .models import SalesInvoice, SalesInvoiceLine, SalesReturn, SalesReturnLine


class SalesInvoiceLineInline(admin.TabularInline):
    model = SalesInvoiceLine
    extra = 1


@admin.register(SalesInvoice)
class SalesInvoiceAdmin(admin.ModelAdmin):
    list_display = ("invoice_number", "customer", "invoice_date", "sale_type", "status", "payment_status", "grand_total", "discount_approved_by")
    list_filter = ("sale_type", "status", "payment_status")
    search_fields = ("invoice_number", "customer__name")
    inlines = [SalesInvoiceLineInline]


class SalesReturnLineInline(admin.TabularInline):
    model = SalesReturnLine
    extra = 1


@admin.register(SalesReturn)
class SalesReturnAdmin(admin.ModelAdmin):
    list_display = ("credit_note_number", "invoice", "customer", "return_date", "status", "total_amount")
    list_filter = ("status",)
    inlines = [SalesReturnLineInline]
