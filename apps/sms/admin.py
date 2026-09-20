"""Back office.

Templates are editable here — that is where "set up a text later" happens. The
message log is evidence rather than configuration, so it is read-only apart from
two actions that go through the service layer: requeue, and send one now.
"""

from django.contrib import admin, messages
from django.utils import timezone
from django.utils.translation import ngettext

from .models import SmsEvent, SmsMessage, SmsTemplate
from .services import deliver_message


@admin.register(SmsTemplate)
class SmsTemplateAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "is_active", "provider_template_id", "updated_at"]
    list_filter = ["is_active"]
    search_fields = ["code", "name", "body"]
    readonly_fields = ["created_at", "updated_at"]


@admin.register(SmsMessage)
class SmsMessageAdmin(admin.ModelAdmin):
    """The outbox and its history. Fields are read-only; actions are not."""

    list_display = [
        "created_at",
        "to_phone",
        "status",
        "provider",
        "provider_status",
        "attempts",
        "template",
    ]
    list_filter = ["status", "provider", "template"]
    search_fields = ["to_phone", "body", "provider_message_id", "idempotency_key"]
    date_hierarchy = "created_at"
    actions = ["action_requeue", "action_send_now"]
    readonly_fields = [field.name for field in SmsMessage._meta.fields]

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    @admin.action(description="Requeue selected (clear their attempt count)")
    def action_requeue(self, request, queryset):
        requeued = queryset.filter(
            status__in=[SmsMessage.Status.FAILED, SmsMessage.Status.CANCELLED]
        ).update(
            status=SmsMessage.Status.QUEUED,
            attempts=0,
            next_attempt_at=timezone.now(),
            failed_at=None,
            error="",
        )
        self.message_user(
            request,
            ngettext("%d message requeued.", "%d messages requeued.", requeued) % requeued,
            messages.SUCCESS,
        )

    @admin.action(description="Send now")
    def action_send_now(self, request, queryset):
        sent = 0
        for message in queryset.exclude(status=SmsMessage.Status.SENT):
            deliver_message(message)
            if message.status == SmsMessage.Status.SENT:
                sent += 1
        self.message_user(
            request,
            ngettext("%d message sent.", "%d messages sent.", sent) % sent,
            messages.SUCCESS,
        )


@admin.register(SmsEvent)
class SmsEventAdmin(admin.ModelAdmin):
    """The delivery-report log. Read-only — this is evidence, not setup."""

    list_display = ["created_at", "provider", "event_id", "status", "message"]
    list_filter = ["provider", "status"]
    search_fields = ["event_id", "message__to_phone"]
    readonly_fields = [field.name for field in SmsEvent._meta.fields]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False
