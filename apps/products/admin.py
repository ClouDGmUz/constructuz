from django.contrib import admin

from apps.billing.money import format_minor

from .models import Product, ProductCategory


@admin.register(ProductCategory)
class ProductCategoryAdmin(admin.ModelAdmin):
    """The groupings a team's price list is organised by.

    Edit a name freely — a report groups by the stable ``code``. A category any
    product sits in cannot be deleted (the product's ``PROTECT`` refuses it);
    deactivate it instead, which takes it out of the pickers and leaves the
    lines in it intact.
    """

    list_display = ["name", "code", "team", "is_active", "sort_order"]
    list_filter = ["is_active"]
    list_select_related = ["team"]
    search_fields = ["code", "name", "team__name"]
    ordering = ["team__name", "sort_order", "name"]
    readonly_fields = ["created_at", "updated_at"]


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    """One team's priced lines.

    ``price`` is shown formatted and stored in minor units; the column beside
    it is the raw integer, because that is what an invoice built from this row
    will actually carry.
    """

    list_display = ["name", "code", "team", "category", "unit", "price_display", "is_active"]
    list_filter = ["is_active", "unit", "currency"]
    list_select_related = ["team", "category"]
    search_fields = ["code", "name", "description", "team__name"]
    autocomplete_fields = ["team", "category"]
    ordering = ["team__name", "sort_order", "name"]
    readonly_fields = ["created_by", "created_at", "updated_at"]

    @admin.display(description="price", ordering="price")
    def price_display(self, obj) -> str:
        return format_minor(obj.price, obj.currency)
