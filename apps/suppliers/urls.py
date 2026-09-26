"""Supplier routes, mounted under ``/api/v1/teams/<team_pk>/suppliers/``.

Written out rather than using a nested router, matching the other apps.
"""

from django.urls import path

from .views import SupplierViewSet

app_name = "suppliers"

supplier_list = SupplierViewSet.as_view({"get": "list", "post": "create"})
supplier_detail = SupplierViewSet.as_view(
    {"get": "retrieve", "patch": "partial_update", "delete": "destroy"}
)
supplier_restore = SupplierViewSet.as_view({"post": "restore"})

urlpatterns = [
    path("", supplier_list, name="supplier-list"),
    path("<uuid:pk>/", supplier_detail, name="supplier-detail"),
    path("<uuid:pk>/restore/", supplier_restore, name="supplier-restore"),
]
