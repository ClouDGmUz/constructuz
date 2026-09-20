from django.contrib import admin

from .models import Cashbox, CashboxEntry


class CashboxEntryInline(admin.TabularInline):
    """Read-only: the rows are append-only, and this is a window onto them."""

    model = CashboxEntry
    extra = 0
    fields = ["occurred_on", "kind", "category", "display_amount", "counterparty", "reference"]
    readonly_fields = fields
    ordering = ["-occurred_on"]
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Cashbox)
class CashboxAdmin(admin.ModelAdmin):
    list_display = ["name", "team", "kind", "currency", "closed_at"]
    list_filter = ["kind", "currency"]
    search_fields = ["name", "team__name"]
    autocomplete_fields = ["team"]
    readonly_fields = ["created_by", "closed_by", "created_at", "updated_at"]
    inlines = [CashboxEntryInline]
    list_select_related = ["team"]


@admin.register(CashboxEntry)
class CashboxEntryAdmin(admin.ModelAdmin):
    """Read-only on purpose.

    The book is append-only, and the model refuses a second write anyway.
    Offering an edit form here would be a button that always errors, and a
    delete button would be worse: it would work.
    """

    list_display = [
        "occurred_on",
        "cashbox",
        "kind",
        "category",
        "display_amount",
        "counterparty",
        "created_by",
    ]
    list_filter = ["kind", "category", "cashbox__currency"]
    search_fields = ["cashbox__name", "counterparty", "reference", "description"]
    list_select_related = ["cashbox", "created_by"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
