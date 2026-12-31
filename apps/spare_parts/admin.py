from django.contrib import admin

from .models import (
    FIFOConsumption,
    FIFOLayer,
    PartCategory,
    PhysicalStockCount,
    PhysicalStockCountLine,
    SparePart,
    SparePartCompatibility,
    SparePartSupplier,
    StockAdjustment,
    StockAdjustmentLine,
    StockMovement,
    UnitOfMeasure,
)


@admin.register(PartCategory)
class PartCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "parent", "is_active")


@admin.register(UnitOfMeasure)
class UnitOfMeasureAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "allow_decimal")


class SparePartSupplierInline(admin.TabularInline):
    model = SparePartSupplier
    extra = 0


class SparePartCompatibilityInline(admin.TabularInline):
    model = SparePartCompatibility
    extra = 0


@admin.register(SparePart)
class SparePartAdmin(admin.ModelAdmin):
    list_display = ("item_code", "name", "category", "uom", "quantity_on_hand", "reorder_level", "is_active")
    list_filter = ("category", "is_active")
    search_fields = ("item_code", "name")
    inlines = [SparePartSupplierInline, SparePartCompatibilityInline]


@admin.register(FIFOLayer)
class FIFOLayerAdmin(admin.ModelAdmin):
    list_display = ("spare_part", "source_type", "received_at", "unit_cost", "original_qty", "remaining_qty")
    list_filter = ("source_type",)


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("created_at", "spare_part", "movement_type", "qty_change", "unit_cost", "total_cost", "balance_after_qty")
    list_filter = ("movement_type",)


@admin.register(FIFOConsumption)
class FIFOConsumptionAdmin(admin.ModelAdmin):
    list_display = ("stock_movement", "fifo_layer", "qty_consumed", "unit_cost", "cost_consumed")


class PhysicalStockCountLineInline(admin.TabularInline):
    model = PhysicalStockCountLine
    extra = 0


@admin.register(PhysicalStockCount)
class PhysicalStockCountAdmin(admin.ModelAdmin):
    list_display = ("count_number", "count_date", "status", "created_by")
    inlines = [PhysicalStockCountLineInline]


class StockAdjustmentLineInline(admin.TabularInline):
    model = StockAdjustmentLine
    extra = 0


@admin.register(StockAdjustment)
class StockAdjustmentAdmin(admin.ModelAdmin):
    list_display = ("adjustment_number", "adjustment_date", "reason_type", "status", "created_by", "approved_by")
    inlines = [StockAdjustmentLineInline]
