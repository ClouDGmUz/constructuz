from django.contrib import admin

from .models import StockMovement, Warehouse


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    """One team's warehouses.

    Deactivate rather than delete, and only an empty one: archiving is how the
    product removes a warehouse, and it refuses one still holding goods.
    """

    list_display = ["name", "address", "team", "is_active"]
    list_filter = ["is_active"]
    list_select_related = ["team"]
    search_fields = ["name", "address", "team__name"]
    autocomplete_fields = ["team"]
    ordering = ["team__name", "name"]
    readonly_fields = ["created_by", "created_at", "updated_at"]


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    """The stock book, read-only: a row is corrected by a reversal, never here."""

    list_display = ["occurred_on", "warehouse", "product", "kind", "quantity"]
    list_filter = ["kind"]
    list_select_related = ["warehouse", "product"]
    search_fields = ["product__name", "warehouse__name", "note"]
    ordering = ["-occurred_on", "-created_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
