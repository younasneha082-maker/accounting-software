from django.contrib import admin

from .models import Customer, Supplier


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "phone", "cnic", "credit_limit", "credit_limit_mode", "is_active")
    list_filter = ("is_active", "credit_limit_mode")
    search_fields = ("code", "name", "phone", "cnic")


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "contact_person", "phone", "ntn", "is_active")
    list_filter = ("is_active",)
    search_fields = ("code", "name", "phone", "ntn")
