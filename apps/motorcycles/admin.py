from django.contrib import admin

from .models import (
    Motorcycle,
    MotorcycleBrand,
    MotorcycleEvent,
    MotorcycleModel,
    MotorcycleReservation,
    MotorcycleVariant,
)


@admin.register(MotorcycleBrand)
class MotorcycleBrandAdmin(admin.ModelAdmin):
    list_display = ("name", "manufacturer", "is_active")


@admin.register(MotorcycleModel)
class MotorcycleModelAdmin(admin.ModelAdmin):
    list_display = ("name", "brand", "engine_cc", "is_active")
    list_filter = ("brand", "is_active")


@admin.register(MotorcycleVariant)
class MotorcycleVariantAdmin(admin.ModelAdmin):
    list_display = ("model", "name", "model_year", "default_selling_price", "is_active")
    list_filter = ("model__brand", "model_year", "is_active")


@admin.register(Motorcycle)
class MotorcycleAdmin(admin.ModelAdmin):
    list_display = ("internal_id", "variant", "color", "chassis_number", "engine_number", "status", "acquisition_cost")
    list_filter = ("status", "variant__model__brand")
    search_fields = ("internal_id", "chassis_number", "engine_number", "registration_number")


@admin.register(MotorcycleEvent)
class MotorcycleEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "motorcycle", "event_type", "from_status", "to_status", "actor")
    list_filter = ("event_type",)


@admin.register(MotorcycleReservation)
class MotorcycleReservationAdmin(admin.ModelAdmin):
    list_display = ("reservation_number", "motorcycle", "customer", "deposit_amount", "deposit_remaining", "status")
    list_filter = ("status",)
