from django.contrib import admin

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


class PurchaseOrderLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    extra = 1


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ("po_number", "supplier", "order_date", "status", "total_amount")
    list_filter = ("status",)
    inlines = [PurchaseOrderLineInline]


class GRNLineInline(admin.TabularInline):
    model = GRNLine
    extra = 1


@admin.register(GoodsReceivedNote)
class GoodsReceivedNoteAdmin(admin.ModelAdmin):
    list_display = ("grn_number", "supplier", "po", "receipt_date", "status")
    list_filter = ("status",)
    inlines = [GRNLineInline]


class SupplierBillLineInline(admin.TabularInline):
    model = SupplierBillLine
    extra = 1


@admin.register(SupplierBill)
class SupplierBillAdmin(admin.ModelAdmin):
    list_display = ("bill_number", "supplier", "supplier_invoice_no", "bill_date", "due_date", "status", "payment_status", "grand_total")
    list_filter = ("status", "payment_status")
    search_fields = ("bill_number", "supplier_invoice_no")
    inlines = [SupplierBillLineInline]


class PurchaseReturnLineInline(admin.TabularInline):
    model = PurchaseReturnLine
    extra = 1


@admin.register(PurchaseReturn)
class PurchaseReturnAdmin(admin.ModelAdmin):
    list_display = ("debit_note_number", "supplier", "return_date", "status", "total_amount")
    list_filter = ("status",)
    inlines = [PurchaseReturnLineInline]
