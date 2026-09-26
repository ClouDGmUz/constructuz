"""Warehouse routes, mounted under ``/api/v1/teams/<team_pk>/warehouses/``.

Written out rather than using a nested router, matching the other apps. The
team-wide paths (``stock/``, ``transfer/``, ``movements/``) come before
``<uuid:pk>/`` so none of them is ever read as an id.
"""

from django.urls import path

from .views import StockMovementViewSet, WarehouseViewSet

app_name = "warehouse"

warehouse_list = WarehouseViewSet.as_view({"get": "list", "post": "create"})
warehouse_detail = WarehouseViewSet.as_view(
    {"get": "retrieve", "patch": "partial_update", "delete": "destroy"}
)
warehouse_restore = WarehouseViewSet.as_view({"post": "restore"})
warehouse_stock = WarehouseViewSet.as_view({"get": "warehouse_stock"})
warehouse_write_off = WarehouseViewSet.as_view({"post": "write_off"})
warehouse_adjust = WarehouseViewSet.as_view({"post": "adjust"})
team_stock = WarehouseViewSet.as_view({"get": "team_stock"})
transfer = WarehouseViewSet.as_view({"post": "transfer"})

movement_list = StockMovementViewSet.as_view({"get": "list"})
movement_detail = StockMovementViewSet.as_view({"get": "retrieve"})
movement_reverse = StockMovementViewSet.as_view({"post": "reverse"})

urlpatterns = [
    path("", warehouse_list, name="warehouse-list"),
    path("stock/", team_stock, name="team-stock"),
    path("transfer/", transfer, name="transfer"),
    path("movements/", movement_list, name="movement-list"),
    path("movements/<uuid:pk>/", movement_detail, name="movement-detail"),
    path("movements/<uuid:pk>/reverse/", movement_reverse, name="movement-reverse"),
    path("<uuid:pk>/", warehouse_detail, name="warehouse-detail"),
    path("<uuid:pk>/restore/", warehouse_restore, name="warehouse-restore"),
    path("<uuid:pk>/stock/", warehouse_stock, name="warehouse-stock"),
    path("<uuid:pk>/write-off/", warehouse_write_off, name="warehouse-write-off"),
    path("<uuid:pk>/adjust/", warehouse_adjust, name="warehouse-adjust"),
]
