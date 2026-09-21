from django.contrib import admin

from .models import Cashbox, CashboxEntry, CashboxReason


class CashboxEntryInline(admin.TabularInline):
    """Read-only: the rows are append-only, and this is a window onto them."""

    model = CashboxEntry
    extra = 0
    fields = ["occurred_on", "kind", "reason", "display_amount", "counterparty", "reference"]
    readonly_fields = fields
    ordering = ["-occurred_on"]
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(CashboxReason)
class CashboxReasonAdmin(admin.ModelAdmin):
    """The catalogue a team's movements pick their reason from.

    One per team, seeded when the team is created. Edit a name freely — a
    report groups by the stable ``code``. A reason that history already uses
    cannot be deleted (the entry's ``PROTECT`` refuses it); deactivate it
    instead, which takes it out of the pickers and leaves the rows that quote
    it intact.

    ``direction`` is what keeps a salary off the money-in form. Widening one to
    ``both`` is always safe; narrowing it does not touch the rows already
    posted, which is the point of checking it when a movement is written rather
    than when it is read.
    """

    list_display = ["code", "name", "team", "direction", "is_active", "is_system", "sort_order"]
    list_filter = ["direction", "is_active", "is_system"]
    list_select_related = ["team"]
    search_fields = ["code", "name", "team__name"]
    ordering = ["team__name", "sort_order", "name"]
    readonly_fields = ["created_at", "updated_at"]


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
        "reason",
        "display_amount",
        "counterparty",
        "created_by",
    ]
    list_filter = ["kind", "reason", "cashbox__currency"]
    search_fields = ["cashbox__name", "counterparty", "reference", "description"]
    list_select_related = ["cashbox", "reason", "created_by"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
