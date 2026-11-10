"""Estate endpoints: sites, buildings, layouts, homes, reservations and sales.

Nested under a team — ``/teams/<team_pk>/estate/`` — so the scoping in
:class:`~apps.teams.viewsets.TeamScopedViewSet` applies unchanged: a team the
caller is not on is a 404, and the capability table decides the rest.

Reading what is being built is ``estate.view``, which a member has; changing
it is ``estate.manage``. Holding and selling a home, and seeing who bought
one, is ``sale.view`` / ``sale.manage``, which only a leader has — a
member's chessboard shows which flats are sold, never to whom.

``DELETE`` archives rather than destroys, everywhere here, and is refused
while it would hide something still live.
"""

from __future__ import annotations

from django.db.models import Count, Prefetch, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.crm.models import Client
from apps.products.models import Product
from apps.teams.roles import ESTATE_MANAGE, ESTATE_VIEW, SALE_MANAGE, SALE_VIEW
from apps.teams.viewsets import TeamScopedViewSet
from apps.warehouse.models import Warehouse

from . import reports, services
from .filters import (
    BuildingFilter,
    LayoutFilter,
    ReservationFilter,
    SaleFilter,
    SiteFilter,
    UnitFilter,
)
from .models import Building, FloorRate, Layout, MaterialNorm, Reservation, Sale, Site, Unit
from .serializers import (
    BuildingPatchSerializer,
    BuildingSerializer,
    BuildingSummarySerializer,
    BuildingWriteSerializer,
    CancelSaleSerializer,
    ChessboardSerializer,
    FloorRateSerializer,
    FloorRateWriteSerializer,
    GenerateUnitsResultSerializer,
    GenerateUnitsSerializer,
    LayoutPatchSerializer,
    LayoutSerializer,
    LayoutWriteSerializer,
    MaterialPlanSerializer,
    NormSerializer,
    NormWriteSerializer,
    ReservationSerializer,
    ReserveSerializer,
    SaleSerializer,
    SellSerializer,
    SitePatchSerializer,
    SiteSerializer,
    SiteWriteSerializer,
    UnitPatchSerializer,
    UnitSerializer,
    UnitWriteSerializer,
)
from .services import EstateError

ESTATE_CAPABILITIES = {
    "GET": ESTATE_VIEW,
    "POST": ESTATE_MANAGE,
    "PUT": ESTATE_MANAGE,
    "PATCH": ESTATE_MANAGE,
    "DELETE": ESTATE_MANAGE,
}
SALE_CAPABILITIES = {"GET": SALE_VIEW, "POST": SALE_MANAGE}

# Reads stay outside the wall, as everywhere: a lapsed team still sees its
# buildings and who bought what. Archiving is left outside too.
PAYWALL = frozenset({"POST", "PUT", "PATCH"})

#: Refusals about state rather than about input.
CONFLICTS = frozenset(
    {
        "already_archived",
        "already_cancelled",
        "already_sold",
        "building_archived",
        "building_has_sales",
        "client_archived",
        "currency_locked",
        "duplicate_name",
        "duplicate_number",
        "floors_below_units",
        "layout_archived",
        "not_archived",
        "site_archived",
        "site_not_empty",
        "unit_archived",
        "unit_not_open",
        "unit_unavailable",
    }
)


def _error(exc: EstateError) -> Response:
    http_status = status.HTTP_409_CONFLICT if exc.code in CONFLICTS else status.HTTP_400_BAD_REQUEST
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


class _EstateViewSet(TeamScopedViewSet):
    capability_map = ESTATE_CAPABILITIES
    paywall_methods = PAYWALL
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def _can(self, capability: str) -> bool:
        membership = self.get_team().membership_for(self.request.user)
        return membership is not None and membership.can(capability)

    def _get(self, model, pk):
        """A row of this team by id, or 404 — ids arrive from the client."""
        return get_object_or_404(model.objects.filter(team=self.get_team()), pk=pk)


# --- sites ------------------------------------------------------------------


@extend_schema(tags=["estate"])
class SiteViewSet(_EstateViewSet):
    """A team's sites: the sectors and complexes its buildings stand on."""

    serializer_class = SiteSerializer
    filterset_class = SiteFilter
    search_fields = ["name", "address", "district"]
    ordering_fields = ["name", "created_at"]
    ordering = ["name"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Site.objects.none()
        return (
            Site.objects.for_team(self.get_team())
            .select_related("created_by")
            .annotate(
                buildings_count=Count("buildings", filter=Q(buildings__archived_at__isnull=True))
            )
        )

    def _read(self, site: Site) -> dict:
        return SiteSerializer(self.get_queryset().get(pk=site.pk)).data

    @extend_schema(request=SiteWriteSerializer, responses={201: SiteSerializer})
    def create(self, request, *args, **kwargs):
        serializer = SiteWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            site = services.create_site(
                team=self.get_team(), actor=request.user, **serializer.validated_data
            )
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(site), status=status.HTTP_201_CREATED)

    @extend_schema(request=SitePatchSerializer, responses={200: SiteSerializer})
    def partial_update(self, request, *args, **kwargs):
        site = self.get_object()
        serializer = SitePatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            services.update_site(site=site, **serializer.validated_data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(site))

    @extend_schema(request=None, responses={204: None})
    def destroy(self, request, *args, **kwargs):
        try:
            services.archive_site(site=self.get_object())
        except EstateError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: SiteSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE
        site = self.get_object()
        try:
            services.restore_site(site=site)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(site))


# --- buildings --------------------------------------------------------------


@extend_schema(tags=["estate"])
class BuildingViewSet(_EstateViewSet):
    """Buildings, their floor prices, their homes' grid, and their material plan."""

    serializer_class = BuildingSerializer
    filterset_class = BuildingFilter
    search_fields = ["name", "site__name"]
    ordering_fields = ["name", "created_at", "starts_on"]
    ordering = ["site__name", "name"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Building.objects.none()
        return (
            Building.objects.for_team(self.get_team())
            .select_related("site", "warehouse", "created_by")
            .prefetch_related(Prefetch("floor_rates", FloorRate.objects.order_by("floor")))
            .annotate(units_count=Count("units", filter=Q(units__archived_at__isnull=True)))
        )

    def _read(self, building: Building) -> dict:
        return BuildingSerializer(self.get_queryset().get(pk=building.pk)).data

    def _references(self, data: dict) -> dict:
        if "site_id" in data:
            data["site"] = self._get(Site, data.pop("site_id"))
        if "warehouse_id" in data:
            warehouse_id = data.pop("warehouse_id")
            data["warehouse"] = (
                None
                if warehouse_id is None
                else get_object_or_404(Warehouse.objects.for_team(self.get_team()), pk=warehouse_id)
            )
        return data

    @extend_schema(request=BuildingWriteSerializer, responses={201: BuildingSerializer})
    def create(self, request, *args, **kwargs):
        serializer = BuildingWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = self._references(dict(serializer.validated_data))
        try:
            building = services.create_building(team=self.get_team(), actor=request.user, **data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(building), status=status.HTTP_201_CREATED)

    @extend_schema(request=BuildingPatchSerializer, responses={200: BuildingSerializer})
    def partial_update(self, request, *args, **kwargs):
        building = self.get_object()
        serializer = BuildingPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = self._references(dict(serializer.validated_data))
        try:
            services.update_building(building=building, **data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(building))

    @extend_schema(
        request=None,
        responses={204: None},
        description="Archive a building. One with homes sold or held is a 409.",
    )
    def destroy(self, request, *args, **kwargs):
        try:
            services.archive_building(building=self.get_object())
        except EstateError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: BuildingSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE
        building = self.get_object()
        try:
            services.restore_building(building=building)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(building))

    @extend_schema(
        request=FloorRateWriteSerializer,
        responses={200: FloorRateSerializer(many=True)},
        description=(
            "Price one floor apart from the building. A null price returns the "
            "floor to the building's rate. Answers every floor rate the building has."
        ),
    )
    @action(detail=True, methods=["post"], url_path="floor-rates")
    def floor_rates(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE
        building = self.get_object()
        serializer = FloorRateWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            services.set_floor_rate(building=building, **serializer.validated_data)
        except EstateError as exc:
            return _error(exc)
        rates = building.floor_rates.order_by("floor")
        return Response(FloorRateSerializer(rates, many=True).data)

    @extend_schema(
        request=GenerateUnitsSerializer,
        responses={201: GenerateUnitsResultSerializer},
        description=(
            "Lay out a block in one call: every floor from `floor_from` to "
            "`floor_to` gets one home per entry in `layout_ids`. Numbers the "
            "building already has are skipped."
        ),
    )
    @action(detail=True, methods=["post"], url_path="generate-units")
    def generate_units(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE
        building = self.get_object()
        serializer = GenerateUnitsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        wanted = data.pop("layout_ids")
        found = {
            layout.pk: layout
            for layout in Layout.objects.for_team(self.get_team()).filter(pk__in=wanted)
        }
        if len(found) != len(set(wanted)):
            return _error(EstateError("A layout was not found.", code="foreign_layout"))
        try:
            created = services.generate_units(
                building=building, layouts=[found[pk] for pk in wanted], **data
            )
        except EstateError as exc:
            return _error(exc)
        units = (
            Unit.objects.filter(pk__in=[unit.pk for unit in created])
            .with_status()
            .select_related("building", "layout")
        )
        return Response(
            {"created": len(created), "units": UnitSerializer(units, many=True).data},
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={200: ChessboardSerializer},
        description=(
            "The sales grid: floors top to bottom, homes left to right, with "
            "status and price. `buyer` is filled only for a caller who may see sales."
        ),
    )
    @action(detail=True, methods=["get"])
    def chessboard(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_VIEW
        board = reports.chessboard(self.get_object(), with_buyers=self._can(SALE_VIEW))
        return Response(ChessboardSerializer(board).data)

    @extend_schema(
        responses={200: BuildingSummarySerializer},
        description="Homes by status, and — for a caller who may see sales — what they are worth.",
    )
    @action(detail=True, methods=["get"])
    def summary(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_VIEW
        summary = reports.building_summary(self.get_object())
        if not self._can(SALE_VIEW):
            summary["money"] = []
        return Response(BuildingSummarySerializer(summary).data)

    @extend_schema(
        methods=["GET"],
        responses={200: NormSerializer(many=True)},
        description="What the building needs once, whatever is inside it.",
    )
    @extend_schema(
        methods=["POST"],
        request=NormWriteSerializer,
        responses={200: NormSerializer(many=True)},
        description="Set one product's quantity; 0 removes the line. Answers the whole list.",
    )
    @action(detail=True, methods=["get", "post"])
    def norms(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE if request.method == "POST" else ESTATE_VIEW
        building = self.get_object()
        if request.method == "POST":
            response = _set_norm(self, request, building=building)
            if response is not None:
                return response
        norms = MaterialNorm.objects.filter(building=building).select_related("product")
        return Response(NormSerializer(norms, many=True).data)

    @extend_schema(
        responses={200: MaterialPlanSerializer},
        description=(
            "Per product: planned (building norms plus layout norms times homes), "
            "used (write-offs tagged with this building), in stock, and still to buy."
        ),
    )
    @action(detail=True, methods=["get"])
    def materials(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_VIEW
        return Response(MaterialPlanSerializer(reports.material_plan(self.get_object())).data)


def _set_norm(view: _EstateViewSet, request, **target) -> Response | None:
    serializer = NormWriteSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)
    product = get_object_or_404(
        Product.objects.for_team(view.get_team()), pk=data.pop("product_id")
    )
    try:
        services.set_norm(product=product, **target, **data)
    except EstateError as exc:
        return _error(exc)
    return None


# --- layouts ----------------------------------------------------------------


@extend_schema(tags=["estate"])
class LayoutViewSet(_EstateViewSet):
    """Floor-plan types, their rooms, and what one home built to them uses."""

    serializer_class = LayoutSerializer
    filterset_class = LayoutFilter
    search_fields = ["name"]
    ordering_fields = ["name", "area", "rooms_count", "created_at"]
    ordering = ["rooms_count", "area", "name"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Layout.objects.none()
        return (
            Layout.objects.for_team(self.get_team())
            .prefetch_related("rooms")
            .annotate(units_count=Count("units", filter=Q(units__archived_at__isnull=True)))
        )

    def _read(self, layout: Layout) -> dict:
        return LayoutSerializer(self.get_queryset().get(pk=layout.pk)).data

    @extend_schema(request=LayoutWriteSerializer, responses={201: LayoutSerializer})
    def create(self, request, *args, **kwargs):
        serializer = LayoutWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            layout = services.create_layout(team=self.get_team(), **serializer.validated_data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(layout), status=status.HTTP_201_CREATED)

    @extend_schema(request=LayoutPatchSerializer, responses={200: LayoutSerializer})
    def partial_update(self, request, *args, **kwargs):
        layout = self.get_object()
        serializer = LayoutPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            services.update_layout(layout=layout, **serializer.validated_data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(layout))

    @extend_schema(request=None, responses={204: None})
    def destroy(self, request, *args, **kwargs):
        try:
            services.archive_layout(layout=self.get_object())
        except EstateError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: LayoutSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE
        layout = self.get_object()
        try:
            services.restore_layout(layout=layout)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(layout))

    @extend_schema(
        methods=["GET"],
        responses={200: NormSerializer(many=True)},
        description="What one home built to this layout uses.",
    )
    @extend_schema(
        methods=["POST"],
        request=NormWriteSerializer,
        responses={200: NormSerializer(many=True)},
        description="Set one product's quantity per home; 0 removes the line.",
    )
    @action(detail=True, methods=["get", "post"])
    def norms(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE if request.method == "POST" else ESTATE_VIEW
        layout = self.get_object()
        if request.method == "POST":
            response = _set_norm(self, request, layout=layout)
            if response is not None:
                return response
        norms = MaterialNorm.objects.filter(layout=layout).select_related("product")
        return Response(NormSerializer(norms, many=True).data)


# --- homes ------------------------------------------------------------------


@extend_schema(tags=["estate"])
class UnitViewSet(_EstateViewSet):
    """Homes, with their derived status and price, and the doors to hold and sell one."""

    serializer_class = UnitSerializer
    filterset_class = UnitFilter
    search_fields = ["number", "note"]
    ordering_fields = ["floor", "number", "area", "created_at"]
    ordering = ["building__name", "floor", "position", "number"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Unit.objects.none()
        return (
            Unit.objects.for_team(self.get_team())
            .with_status()
            .select_related("building", "layout")
        )

    def _read(self, unit: Unit) -> dict:
        return UnitSerializer(self.get_queryset().get(pk=unit.pk)).data

    def _references(self, data: dict) -> dict:
        if "building_id" in data:
            data["building"] = self._get(Building, data.pop("building_id"))
        if "layout_id" in data:
            layout_id = data.pop("layout_id")
            data["layout"] = None if layout_id is None else self._get(Layout, layout_id)
        return data

    @extend_schema(request=UnitWriteSerializer, responses={201: UnitSerializer})
    def create(self, request, *args, **kwargs):
        serializer = UnitWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = self._references(dict(serializer.validated_data))
        try:
            unit = services.create_unit(**data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(unit), status=status.HTTP_201_CREATED)

    @extend_schema(request=UnitPatchSerializer, responses={200: UnitSerializer})
    def partial_update(self, request, *args, **kwargs):
        unit = self.get_object()
        serializer = UnitPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = self._references(dict(serializer.validated_data))
        try:
            services.update_unit(unit=unit, **data)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(unit))

    @extend_schema(
        request=None,
        responses={204: None},
        description="Archive a home. One sold or held is a 409.",
    )
    def destroy(self, request, *args, **kwargs):
        try:
            services.archive_unit(unit=self.get_object())
        except EstateError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: UnitSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = ESTATE_MANAGE
        unit = self.get_object()
        try:
            services.restore_unit(unit=unit)
        except EstateError as exc:
            return _error(exc)
        return Response(self._read(unit))

    @extend_schema(
        request=ReserveSerializer,
        responses={201: ReservationSerializer},
        description=(
            "Hold a home for a client through a date. Holding it again for the "
            "same client moves the date; for anyone else it is a 409."
        ),
    )
    @action(detail=True, methods=["post"])
    def reserve(self, request, pk=None, team_pk=None):
        self.required_capability = SALE_MANAGE
        unit = self.get_object()
        serializer = ReserveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        client = self._get(Client, data.pop("client_id"))
        try:
            reservation = services.reserve_unit(
                unit=unit, client=client, actor=request.user, **data
            )
        except EstateError as exc:
            return _error(exc)
        fresh = Reservation.objects.select_related("unit__building", "client", "created_by").get(
            pk=reservation.pk
        )
        return Response(ReservationSerializer(fresh).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=SellSerializer,
        responses={201: SaleSerializer},
        description=(
            "Sign a contract at the home's price today, less `discount`, and write "
            "its payment plan — down payment on signing, then `months` monthly "
            "instalments — into the client's ledger as a payment schedule."
        ),
    )
    @action(detail=True, methods=["post"])
    def sell(self, request, pk=None, team_pk=None):
        self.required_capability = SALE_MANAGE
        unit = self.get_object()
        serializer = SellSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        client = self._get(Client, data.pop("client_id"))
        try:
            sale = services.sell_unit(unit=unit, client=client, actor=request.user, **data)
        except EstateError as exc:
            return _error(exc)
        return Response(_sale(sale), status=status.HTTP_201_CREATED)


# --- reservations and sales -------------------------------------------------


def _sale(sale: Sale) -> dict:
    fresh = Sale.objects.select_related(*SALE_RELATED).get(pk=sale.pk)
    return SaleSerializer(fresh).data


SALE_RELATED = ("unit__building", "client", "created_by")


@extend_schema(tags=["estate"])
class ReservationViewSet(_EstateViewSet):
    """Every hold the team has placed, newest first. Leader only."""

    capability_map = SALE_CAPABILITIES
    serializer_class = ReservationSerializer
    filterset_class = ReservationFilter
    ordering_fields = ["created_at", "reserved_until"]
    ordering = ["-created_at"]
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Reservation.objects.none()
        return Reservation.objects.for_team(self.get_team()).select_related(
            "unit__building", "client", "created_by"
        )

    @extend_schema(request=None, responses={200: ReservationSerializer})
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None, team_pk=None):
        self.required_capability = SALE_MANAGE
        reservation = self.get_object()
        try:
            services.cancel_reservation(reservation=reservation)
        except EstateError as exc:
            return _error(exc)
        return Response(ReservationSerializer(self.get_queryset().get(pk=reservation.pk)).data)


@extend_schema(tags=["estate"])
class SaleViewSet(_EstateViewSet):
    """Every contract the team has signed, newest first. Leader only.

    A contract is not edited: a wrong one is cancelled and signed again, and
    the ledger keeps the history of both.
    """

    capability_map = SALE_CAPABILITIES
    serializer_class = SaleSerializer
    filterset_class = SaleFilter
    search_fields = ["number", "client__name", "unit__number"]
    ordering_fields = ["signed_on", "created_at", "price"]
    ordering = ["-signed_on", "-created_at"]
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Sale.objects.none()
        return Sale.objects.for_team(self.get_team()).select_related(*SALE_RELATED)

    def list(self, request, *args, **kwargs):
        # What each contract has collected is read for the whole page at once
        # and handed to the serializer, rather than asked row by row.
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else list(queryset)
        context = {**self.get_serializer_context(), "collected": reports.collected_by_sale(rows)}
        serializer = self.get_serializer(rows, many=True, context=context)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        request=CancelSaleSerializer,
        responses={200: SaleSerializer},
        description=(
            "Call the contract off and put the home back on the market. What is "
            "still planned is cancelled; charges already posted and payments "
            "taken stay on the client's ledger, to be refunded there."
        ),
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None, team_pk=None):
        self.required_capability = SALE_MANAGE
        sale = self.get_object()
        serializer = CancelSaleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            services.cancel_sale(sale=sale, actor=request.user, **serializer.validated_data)
        except EstateError as exc:
            return _error(exc)
        return Response(_sale(sale))
