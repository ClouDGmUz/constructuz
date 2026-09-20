"""Team-scoped SMS routes, mounted at ``/api/v1/teams/<team_pk>/sms/``.

Kept apart from the top-level callback routes in ``urls.py`` because the caller
and the tenancy are different: this is a signed-in team leader, that is an
anonymous gateway.
"""

from django.urls import path

from .team_views import (
    SmsMessageExportView,
    SmsMessageListView,
    SmsProviderDetailView,
    SmsProviderInstallView,
    SmsProviderListView,
    SmsProviderTestView,
    SmsSummaryView,
)

app_name = "sms-team"

urlpatterns = [
    # The log, before the provider routes so `export/` is not read as a slug.
    path("summary/", SmsSummaryView.as_view(), name="summary"),
    path("messages/", SmsMessageListView.as_view(), name="message-list"),
    path("messages/export/", SmsMessageExportView.as_view(), name="message-export"),
    path("providers/", SmsProviderListView.as_view(), name="provider-list"),
    path("providers/<slug:code>/", SmsProviderDetailView.as_view(), name="provider-detail"),
    path(
        "providers/<slug:code>/install/",
        SmsProviderInstallView.as_view(),
        name="provider-install",
    ),
    path("providers/<slug:code>/test/", SmsProviderTestView.as_view(), name="provider-test"),
]
