"""Back office.

Deliberately read-mostly. Money state is changed through the service layer —
the "mark as paid" action below calls exactly the function the webhook calls —
so an invoice settled by hand goes through the same grant, the same locking and
the same idempotency as one settled by a gateway. Editing ``status`` by hand
would skip all three, so the fields that carry entitlement are read-only here.
"""

from django.contrib import admin, messages
from django.utils.translation import ngettext

from .models import Invoice, InvoiceLine, Payment, Plan, Subscription, WebhookEvent
from .money import format_minor
from .services import BillingError, mark_invoice_paid


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "code",
        "price_display",
        "seat_price_display",
        "included_seats",
        "period",
        "trial_days",
        "is_active",
        "is_default",
    ]
    list_filter = ["is_active", "is_default", "period", "currency"]
    search_fields = ["code", "name"]
    prepopulated_fields = {"code": ["name"]}

    @admin.display(description="licence")
    def price_display(self, obj: Plan) -> str:
        return format_minor(obj.price, obj.currency)

    @admin.display(description="per seat")
    def seat_price_display(self, obj: Plan) -> str:
        return format_minor(obj.seat_price, obj.currency)


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = [
        "team",
        "plan",
        "status",
        "seats",
        "seats_used",
        "current_period_end",
        "cancel_at_period_end",
    ]
    list_filter = ["status", "plan", "cancel_at_period_end"]
    search_fields = ["team__name"]
    autocomplete_fields = ["team", "plan"]
    readonly_fields = ["created_at", "updated_at", "seats_used", "seats_available", "is_usable"]

    @admin.display(description="in use")
    def seats_used(self, obj: Subscription) -> int:
        return obj.seats_used

    @admin.display(description="free")
    def seats_available(self, obj: Subscription) -> int:
        return obj.seats_available

    @admin.display(boolean=True, description="usable")
    def is_usable(self, obj: Subscription) -> bool:
        return obj.is_usable


class InvoiceLineInline(admin.TabularInline):
    model = InvoiceLine
    extra = 0
    can_delete = False
    readonly_fields = ["kind", "description", "quantity", "unit_amount", "amount"]


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    can_delete = False
    readonly_fields = [
        "gateway",
        "external_id",
        "amount",
        "currency",
        "status",
        "paid_at",
        "failure_reason",
    ]


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ["number", "team_name", "kind", "status", "total_display", "due_at", "paid_at"]
    list_filter = ["status", "kind", "currency"]
    search_fields = ["number", "subscription__team__name"]
    inlines = [InvoiceLineInline, PaymentInline]
    actions = ["action_mark_paid"]
    # Everything that decides an entitlement. Changed through the service layer
    # or not at all.
    readonly_fields = [
        "number",
        "subscription",
        "plan",
        "kind",
        "status",
        "currency",
        "total",
        "seats_delta",
        "period_months",
        "grants_lifetime",
        "paid_at",
        "voided_at",
        "applied_at",
        "created_at",
        "updated_at",
    ]

    @admin.display(description="team", ordering="subscription__team__name")
    def team_name(self, obj: Invoice) -> str:
        return obj.subscription.team.name

    @admin.display(description="total", ordering="total")
    def total_display(self, obj: Invoice) -> str:
        return format_minor(obj.total, obj.currency)

    @admin.action(description="Mark as paid (settled outside the gateway)")
    def action_mark_paid(self, request, queryset):
        """Settle by hand, through the same path a gateway callback takes.

        The external id records who did it, so a hand-settled invoice is never
        mistaken later for one a provider confirmed.
        """
        settled = 0
        for invoice in queryset:
            if not invoice.is_open:
                continue
            try:
                mark_invoice_paid(
                    invoice=invoice,
                    gateway="manual",
                    external_id=f"admin:{invoice.number}",
                    payload={"by": str(request.user.pk), "source": "admin"},
                )
            except BillingError as exc:
                self.message_user(request, f"{invoice.number}: {exc}", messages.ERROR)
                continue
            settled += 1

        if settled:
            self.message_user(
                request,
                ngettext("%d invoice settled.", "%d invoices settled.", settled) % settled,
                messages.SUCCESS,
            )


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ["gateway", "external_id", "invoice", "amount", "currency", "status", "paid_at"]
    list_filter = ["gateway", "status", "currency"]
    search_fields = ["external_id", "invoice__number"]
    readonly_fields = [f.name for f in Payment._meta.fields]


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    """The callback log. Read-only — this is evidence, not configuration."""

    list_display = ["created_at", "gateway", "event_type", "event_id", "status"]
    list_filter = ["gateway", "status", "event_type"]
    search_fields = ["event_id", "error"]
    readonly_fields = [f.name for f in WebhookEvent._meta.fields]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False
