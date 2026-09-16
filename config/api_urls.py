"""Versioned API routes (mounted at /api/v1/)."""

from django.urls import include, path

urlpatterns = [
    path("", include("apps.core.urls")),
    path("auth/", include("apps.users.urls")),
    path("telegram/", include("apps.telegram.urls")),
]
