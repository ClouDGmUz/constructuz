"""Estate routes, mounted under ``/api/v1/teams/<team_pk>/estate/``.

Written out rather than using a nested router, matching the other apps.
"""

from django.urls import path

from .views import (
    BuildingViewSet,
    LayoutViewSet,
    ReservationViewSet,
    SaleViewSet,
    SiteViewSet,
    UnitViewSet,
)

app_name = "estate"

LIST = {"get": "list", "post": "create"}
DETAIL = {"get": "retrieve", "patch": "partial_update", "delete": "destroy"}
RESTORE = {"post": "restore"}

urlpatterns = [
    path("sites/", SiteViewSet.as_view(LIST), name="site-list"),
    path("sites/<uuid:pk>/", SiteViewSet.as_view(DETAIL), name="site-detail"),
    path("sites/<uuid:pk>/restore/", SiteViewSet.as_view(RESTORE), name="site-restore"),
    path("buildings/", BuildingViewSet.as_view(LIST), name="building-list"),
    path("buildings/<uuid:pk>/", BuildingViewSet.as_view(DETAIL), name="building-detail"),
    path(
        "buildings/<uuid:pk>/restore/",
        BuildingViewSet.as_view(RESTORE),
        name="building-restore",
    ),
    path(
        "buildings/<uuid:pk>/floor-rates/",
        BuildingViewSet.as_view({"post": "floor_rates"}),
        name="building-floor-rates",
    ),
    path(
        "buildings/<uuid:pk>/generate-units/",
        BuildingViewSet.as_view({"post": "generate_units"}),
        name="building-generate-units",
    ),
    path(
        "buildings/<uuid:pk>/chessboard/",
        BuildingViewSet.as_view({"get": "chessboard"}),
        name="building-chessboard",
    ),
    path(
        "buildings/<uuid:pk>/summary/",
        BuildingViewSet.as_view({"get": "summary"}),
        name="building-summary",
    ),
    path(
        "buildings/<uuid:pk>/norms/",
        BuildingViewSet.as_view({"get": "norms", "post": "norms"}),
        name="building-norms",
    ),
    path(
        "buildings/<uuid:pk>/materials/",
        BuildingViewSet.as_view({"get": "materials"}),
        name="building-materials",
    ),
    path("layouts/", LayoutViewSet.as_view(LIST), name="layout-list"),
    path("layouts/<uuid:pk>/", LayoutViewSet.as_view(DETAIL), name="layout-detail"),
    path("layouts/<uuid:pk>/restore/", LayoutViewSet.as_view(RESTORE), name="layout-restore"),
    path(
        "layouts/<uuid:pk>/norms/",
        LayoutViewSet.as_view({"get": "norms", "post": "norms"}),
        name="layout-norms",
    ),
    path("units/", UnitViewSet.as_view(LIST), name="unit-list"),
    path("units/<uuid:pk>/", UnitViewSet.as_view(DETAIL), name="unit-detail"),
    path("units/<uuid:pk>/restore/", UnitViewSet.as_view(RESTORE), name="unit-restore"),
    path("units/<uuid:pk>/reserve/", UnitViewSet.as_view({"post": "reserve"}), name="unit-reserve"),
    path("units/<uuid:pk>/sell/", UnitViewSet.as_view({"post": "sell"}), name="unit-sell"),
    path("reservations/", ReservationViewSet.as_view({"get": "list"}), name="reservation-list"),
    path(
        "reservations/<uuid:pk>/",
        ReservationViewSet.as_view({"get": "retrieve"}),
        name="reservation-detail",
    ),
    path(
        "reservations/<uuid:pk>/cancel/",
        ReservationViewSet.as_view({"post": "cancel"}),
        name="reservation-cancel",
    ),
    path("sales/", SaleViewSet.as_view({"get": "list"}), name="sale-list"),
    path("sales/<uuid:pk>/", SaleViewSet.as_view({"get": "retrieve"}), name="sale-detail"),
    path("sales/<uuid:pk>/cancel/", SaleViewSet.as_view({"post": "cancel"}), name="sale-cancel"),
]
