from django.contrib import admin

from .models import DocumentAllocation, PartyPayment


@admin.register(PartyPayment)
class PartyPaymentAdmin(admin.ModelAdmin):
    list_display = ("payment_number", "direction", "party_type", "party_id", "payment_date", "amount", "status")
    list_filter = ("direction", "party_type", "payment_method", "status")


@admin.register(DocumentAllocation)
class DocumentAllocationAdmin(admin.ModelAdmin):
    list_display = ("allocated_date", "source_type", "source_id", "target_type", "target_id", "allocated_amount")
    list_filter = ("source_type", "target_type")
