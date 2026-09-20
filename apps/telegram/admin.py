"""Back office for the per-team bots and their outbox.

The token is set through the API, not here, so it is read-only in the admin and
never shown in full. The message log is evidence, not configuration.
"""

from django.contrib import admin

from .models import TelegramBotConfig, TelegramMessage


@admin.register(TelegramBotConfig)
class TelegramBotConfigAdmin(admin.ModelAdmin):
    list_display = ["team", "bot_username", "is_enabled", "status", "last_checked_at"]
    list_filter = ["is_enabled", "status"]
    search_fields = ["team__name", "bot_username"]
    readonly_fields = [
        "credentials",
        "bot_username",
        "status",
        "last_checked_at",
        "last_error",
        "created_at",
        "updated_at",
    ]


@admin.register(TelegramMessage)
class TelegramMessageAdmin(admin.ModelAdmin):
    list_display = [
        "created_at",
        "team",
        "recipient_label",
        "status",
        "attempts",
        "provider_message_id",
    ]
    list_filter = ["status", "team"]
    search_fields = ["recipient_label", "body", "error"]
    readonly_fields = [field.name for field in TelegramMessage._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
