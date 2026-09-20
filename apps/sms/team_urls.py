"""Team-scoped SMS routes, mounted at ``/api/v1/teams/<team_pk>/sms/``.

Kept apart from the top-level callback routes in ``urls.py`` because the caller
and the tenancy are different: this is a signed-in team leader, that is an
anonymous gateway.
"""

from django.urls import path

from .team_views import (
    SmsProviderDetailView,
    SmsProviderInstallView,
    SmsProviderListView,
    SmsProviderTestView,
)

app_name = "sms-team"

urlpatterns = [
    path("providers/", SmsProviderListView.as_view(), name="provider-list"),
    path("providers/<slug:code>/", SmsProviderDetailView.as_view(), name="provider-detail"),
    path(
        "providers/<slug:code>/install/",
        SmsProviderInstallView.as_view(),
        name="provider-install",
    ),
    path("providers/<slug:code>/test/", SmsProviderTestView.as_view(), name="provider-test"),
]
