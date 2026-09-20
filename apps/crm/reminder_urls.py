"""Team-scoped reminder routes, mounted at ``/api/v1/teams/<team_pk>/reminders/``."""

from django.urls import path

from .reminder_views import (
    ClientReminderListView,
    ManualReminderView,
    ReminderSettingsView,
)

app_name = "crm-reminders"

urlpatterns = [
    path("settings/", ReminderSettingsView.as_view(), name="settings"),
    path("clients/<uuid:client_pk>/", ClientReminderListView.as_view(), name="client-log"),
    path(
        "installments/<uuid:installment_pk>/send/",
        ManualReminderView.as_view(),
        name="manual-send",
    ),
]
