from django.contrib import admin

from .models import Supplier


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    """One team's suppliers.

    Deactivate rather than delete: archiving is how the product removes one, and
    a row deleted here is a row nothing can later point back at.
    """

    list_display = ["name", "contact_name", "phone", "team", "is_active"]
    list_filter = ["is_active"]
    list_select_related = ["team"]
    search_fields = ["name", "contact_name", "phone", "team__name"]
    autocomplete_fields = ["team"]
    ordering = ["team__name", "name"]
    readonly_fields = ["created_by", "created_at", "updated_at"]
