from django.contrib import admin

from .models import OpeningAccountLine, OpeningBalanceBatch


class OpeningAccountLineInline(admin.TabularInline):
    model = OpeningAccountLine
    extra = 2


@admin.register(OpeningBalanceBatch)
class OpeningBalanceBatchAdmin(admin.ModelAdmin):
    list_display = ("as_of_date", "status", "voucher", "posted_by", "posted_at")
    inlines = [OpeningAccountLineInline]
