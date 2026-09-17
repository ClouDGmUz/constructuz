"""Versioned API routes (mounted at /api/v1/)."""

from django.urls import include, path

from apps.teams.views import MyMembershipsView

urlpatterns = [
    path("", include("apps.core.urls")),
    path("auth/", include("apps.users.urls")),
    path("telegram/", include("apps.telegram.urls")),
    path("teams/", include("apps.teams.urls")),
    path("billing/", include("apps.billing.urls")),
    path("ops/", include("apps.ops.urls")),
    path("me/teams/", MyMembershipsView.as_view(), name="my-teams"),
]
