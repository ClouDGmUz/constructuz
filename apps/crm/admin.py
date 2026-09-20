from django.contrib import admin

from .models import (
    Client,
    ClientContact,
    ClientNote,
    LedgerEntry,
    PaymentReminder,
    PaymentSchedule,
    ReminderSettings,
    ScheduledPayment,
)


class ClientContactInline(admin.TabularInline):
    model = ClientContact
    extra = 0
    fields = ["name", "position", "phone", "email", "is_primary"]


class ClientNoteInline(admin.TabularInline):
    model = ClientNote
    extra = 0
    fields = ["kind", "body", "author", "occurred_at"]
    readonly_fields = ["author"]
    ordering = ["-occurred_at"]


@admin.register(Client)
class ClientAdmin(admin.ModelAdmin):
    list_display = ["name", "team", "status", "phone", "city", "owner", "archived_at"]
    list_filter = ["status", "kind", "source", "team"]
    search_fields = ["name", "phone", "email", "external_ref", "tax_id", "team__name"]
    autocomplete_fields = ["team", "owner"]
    readonly_fields = ["created_by", "archived_by", "created_at", "updated_at"]
    inlines = [ClientContactInline, ClientNoteInline]
    list_select_related = ["team", "owner"]


@admin.register(ClientContact)
class ClientContactAdmin(admin.ModelAdmin):
    list_display = ["name", "client", "position", "phone", "is_primary"]
    list_filter = ["is_primary"]
    search_fields = ["name", "phone", "email", "client__name"]
    list_select_related = ["client"]


@admin.register(ClientNote)
class ClientNoteAdmin(admin.ModelAdmin):
    list_display = ["client", "kind", "author", "occurred_at"]
    list_filter = ["kind"]
    search_fields = ["body", "client__name"]
    list_select_related = ["client", "author"]


class ScheduledPaymentInline(admin.TabularInline):
    model = ScheduledPayment
    extra = 0
    fields = ["due_on", "amount", "note", "posted_entry", "cancelled_at"]
    readonly_fields = ["posted_entry"]


@admin.register(PaymentSchedule)
class PaymentScheduleAdmin(admin.ModelAdmin):
    list_display = ["client", "title", "currency", "starts_on", "ends_on", "cancelled_at"]
    list_filter = ["currency"]
    search_fields = ["title", "client__name"]
    autocomplete_fields = ["client"]
    inlines = [ScheduledPaymentInline]
    list_select_related = ["client"]


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    """Read-only on purpose.

    The ledger is append-only, and the model refuses a second write anyway.
    Offering an edit form here would be a button that always errors, and a
    delete button would be worse: it would work.
    """

    list_display = ["occurred_on", "client", "kind", "display_amount", "reference", "created_by"]
    list_filter = ["kind", "currency", "method"]
    search_fields = ["client__name", "reference", "description"]
    list_select_related = ["client", "created_by"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ReminderSettings)
class ReminderSettingsAdmin(admin.ModelAdmin):
    list_display = ["team", "is_enabled", "on_due", "updated_at"]
    search_fields = ["team__name"]
    autocomplete_fields = ["team"]


@admin.register(PaymentReminder)
class PaymentReminderAdmin(admin.ModelAdmin):
    """The reminder log. Read-only — this is evidence, not configuration."""

    list_display = ["created_at", "installment", "offset_days", "status", "template_code", "reason"]
    list_filter = ["status", "template_code", "offset_days"]
    search_fields = ["installment__schedule__client__name", "reason"]
    list_select_related = ["installment", "installment__schedule__client"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
