"""Supplier routes, mounted under ``/api/v1/teams/<team_pk>/suppliers/``.

Written out rather than using a nested router, matching the other apps.
``payables/`` comes before ``<uuid:pk>/`` so it is never read as an id.
"""

from django.urls import path

from .views import SupplierEntryViewSet, SupplierViewSet

app_name = "suppliers"

supplier_list = SupplierViewSet.as_view({"get": "list", "post": "create"})
supplier_detail = SupplierViewSet.as_view(
    {"get": "retrieve", "patch": "partial_update", "delete": "destroy"}
)
supplier_restore = SupplierViewSet.as_view({"post": "restore"})
supplier_payables = SupplierViewSet.as_view({"get": "payables"})
supplier_balance = SupplierViewSet.as_view({"get": "balance"})
supplier_statement = SupplierViewSet.as_view({"get": "statement"})

entry_list = SupplierEntryViewSet.as_view({"get": "list", "post": "create"})
entry_detail = SupplierEntryViewSet.as_view({"get": "retrieve"})
entry_reverse = SupplierEntryViewSet.as_view({"post": "reverse"})

urlpatterns = [
    path("", supplier_list, name="supplier-list"),
    path("payables/", supplier_payables, name="supplier-payables"),
    path("<uuid:pk>/", supplier_detail, name="supplier-detail"),
    path("<uuid:pk>/restore/", supplier_restore, name="supplier-restore"),
    path("<uuid:pk>/balance/", supplier_balance, name="supplier-balance"),
    path("<uuid:pk>/statement/", supplier_statement, name="supplier-statement"),
    path("<uuid:supplier_pk>/entries/", entry_list, name="entry-list"),
    path("<uuid:supplier_pk>/entries/<uuid:pk>/", entry_detail, name="entry-detail"),
    path("<uuid:supplier_pk>/entries/<uuid:pk>/reverse/", entry_reverse, name="entry-reverse"),
]
