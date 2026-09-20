"""Team-scoped Telegram routes, mounted at ``/api/v1/teams/<team_pk>/telegram/``.

The sign-in webhook stays where it is (``apps.telegram.urls``); these are the
signed-in leader's routes for the team's own bot.
"""

from django.urls import path

from .team_views import (
    TelegramConfigDeleteView,
    TelegramInstallView,
    TelegramMessageExportView,
    TelegramMessageListView,
    TelegramSendView,
    TelegramSettingsView,
    TelegramSummaryView,
    TelegramTestView,
)

app_name = "telegram-team"

urlpatterns = [
    path("", TelegramConfigDeleteView.as_view(), name="disconnect"),
    path("settings/", TelegramSettingsView.as_view(), name="settings"),
    path("install/", TelegramInstallView.as_view(), name="install"),
    path("test/", TelegramTestView.as_view(), name="test"),
    path("send/", TelegramSendView.as_view(), name="send"),
    path("summary/", TelegramSummaryView.as_view(), name="summary"),
    path("messages/", TelegramMessageListView.as_view(), name="message-list"),
    path("messages/export/", TelegramMessageExportView.as_view(), name="message-export"),
]
