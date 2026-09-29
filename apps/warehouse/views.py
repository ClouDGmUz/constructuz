"""Warehouse and stock endpoints.

Nested under a team — ``/teams/<team_pk>/warehouses/`` — so the scoping in
:class:`~apps.teams.viewsets.TeamScopedViewSet` applies unchanged: a team the
caller is not on is a 404, and the capability table decides the rest. Reading
warehouses and their counts is ``stock.view``, which a member has; anything
that moves goods or changes the list is ``stock.manage``, which only a leader
has.

``DELETE`` archives rather than destroys, and only an empty warehouse — see
:mod:`apps.warehouse.services`.

The stock book, like the other three, offers no PUT, PATCH or DELETE on a
movement: a correction is ``POST .../movements/<id>/reverse/``. Goods bought
from a supplier arrive through the supplier's entries endpoint, not here, so
the debt and the goods cannot be recorded one without the other.
"""

from __future__ import annotations

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.estate.models import Building
from apps.products.models import Product
from apps.teams.roles import PAYABLE_VIEW, STOCK_MANAGE, STOCK_VIEW
from apps.teams.viewsets import TeamScopedViewSet

from . import services as warehouse_service
from . import stock
from .filters import StockMovementFilter, WarehouseFilter
from .models import StockMovement, Warehouse
from .serializers import (
    AdjustSerializer,
    ReverseMovementSerializer,
    StockMovementSerializer,
    TeamStockRowSerializer,
    TransferResultSerializer,
    TransferSerializer,
    WarehousePatchSerializer,
    WarehouseSerializer,
    WarehouseStockRowSerializer,
    WarehouseWriteSerializer,
    WriteOffSerializer,
)
from .services import StockError

STOCK_CAPABILITIES = {
    "GET": STOCK_VIEW,
    "POST": STOCK_MANAGE,
    "PUT": STOCK_MANAGE,
    "PATCH": STOCK_MANAGE,
    "DELETE": STOCK_MANAGE,
}

# Reads stay outside the wall, as everywhere: a lapsed team can still see what
# is in its yard. Archiving is left outside too — tidying up is not a lever.
STOCK_PAYWALL = frozenset({"POST", "PUT", "PATCH"})

#: Refusals about state rather than about input.
CONFLICTS = frozenset(
    {
        "already_archived",
        "already_reversal",
        "already_reversed",
        "duplicate_name",
        "insufficient_stock",
        "not_archived",
        "nothing_to_adjust",
        "reverse_at_source",
        "warehouse_archived",
        "warehouse_not_empty",
    }
)

#: What every movement row reads besides itself, in the one query.
MOVEMENT_RELATED = (
    "warehouse",
    "product",
    "created_by",
    "reversal",
    "supplier_entry__supplier",
    "transfer_from__warehouse",
    "transfer_to__warehouse",
    "building",
)


def _error(exc: StockError) -> Response:
    http_status = status.HTTP_409_CONFLICT if exc.code in CONFLICTS else status.HTTP_400_BAD_REQUEST
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


class _StockViewSet(TeamScopedViewSet):
    capability_map = STOCK_CAPABILITIES
    paywall_methods = STOCK_PAYWALL

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "swagger_fake_view", False):
            return context
        membership = self.get_team().membership_for(self.request.user)
        context["with_costs"] = membership is not None and membership.can(PAYABLE_VIEW)
        return context

    def _product(self, product_id) -> Product:
        return get_object_or_404(Product.objects.for_team(self.get_team()), pk=product_id)

    def _warehouse(self, warehouse_id) -> Warehouse:
        return get_object_or_404(Warehouse.objects.for_team(self.get_team()), pk=warehouse_id)

    def _movement(self, movement: StockMovement) -> dict:
        fresh = StockMovement.objects.select_related(*MOVEMENT_RELATED).get(pk=movement.pk)
        return StockMovementSerializer(fresh, context=self.get_serializer_context()).data


@extend_schema(tags=["warehouse"])
class WarehouseViewSet(_StockViewSet):
    """One team's warehouses, and what each one holds."""

    serializer_class = WarehouseSerializer
    filterset_class = WarehouseFilter
    search_fields = ["name", "address"]
    ordering_fields = ["name", "created_at"]
    ordering = ["name"]

    # No PUT, for the supplier list's reason: everything but the name is optional.
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Warehouse.objects.none()
        return Warehouse.objects.for_team(self.get_team()).select_related("created_by")

    def _read(self, warehouse: Warehouse) -> dict:
        return WarehouseSerializer(warehouse, context=self.get_serializer_context()).data

    @extend_schema(request=WarehouseWriteSerializer, responses={201: WarehouseSerializer})
    def create(self, request, *args, **kwargs):
        serializer = WarehouseWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            warehouse = warehouse_service.create_warehouse(
                team=self.get_team(), actor=request.user, **serializer.validated_data
            )
        except StockError as exc:
            return _error(exc)
        return Response(self._read(warehouse), status=status.HTTP_201_CREATED)

    @extend_schema(request=WarehousePatchSerializer, responses={200: WarehouseSerializer})
    def partial_update(self, request, *args, **kwargs):
        warehouse = self.get_object()
        serializer = WarehousePatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            warehouse = warehouse_service.update_warehouse(
                warehouse=warehouse, **serializer.validated_data
            )
        except StockError as exc:
            return _error(exc)
        return Response(self._read(warehouse))

    @extend_schema(
        request=None,
        responses={204: None},
        description="Archive an empty warehouse. One still holding goods is a 409.",
    )
    def destroy(self, request, *args, **kwargs):
        try:
            warehouse_service.archive_warehouse(warehouse=self.get_object())
        except StockError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: WarehouseSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = STOCK_MANAGE
        warehouse = self.get_object()
        try:
            warehouse_service.restore_warehouse(warehouse=warehouse)
        except StockError as exc:
            return _error(exc)
        return Response(self._read(warehouse))

    # --- counts -------------------------------------------------------------

    @extend_schema(
        responses={200: WarehouseStockRowSerializer(many=True)},
        description="Every product this warehouse holds, with how much. Empty shelves left out.",
    )
    @action(detail=True, methods=["get"], url_path="stock")
    def warehouse_stock(self, request, pk=None, team_pk=None):
        self.required_capability = STOCK_VIEW
        return Response(
            WarehouseStockRowSerializer(stock.warehouse_stock(self.get_object()), many=True).data
        )

    @extend_schema(
        operation_id="teams_warehouses_team_stock",
        responses={200: TeamStockRowSerializer(many=True)},
        description=(
            "Every product the team holds in any warehouse: the total, and how "
            "much sits in each place."
        ),
    )
    @action(detail=False, methods=["get"], url_path="stock")
    def team_stock(self, request, team_pk=None):
        self.required_capability = STOCK_VIEW
        return Response(TeamStockRowSerializer(stock.team_stock(self.get_team()), many=True).data)

    # --- moving goods -------------------------------------------------------

    @extend_schema(
        request=WriteOffSerializer,
        responses={201: StockMovementSerializer},
        description="Goods used on a job, broken or lost. More than the warehouse holds is a 409.",
    )
    @action(detail=True, methods=["post"], url_path="write-off")
    def write_off(self, request, pk=None, team_pk=None):
        self.required_capability = STOCK_MANAGE
        warehouse = self.get_object()
        serializer = WriteOffSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        product = self._product(data.pop("product_id"))
        building_id = data.pop("building_id", None)
        if building_id is not None:
            data["building"] = get_object_or_404(
                Building.objects.for_team(self.get_team()), pk=building_id
            )
        try:
            movement = stock.write_off(
                warehouse=warehouse, product=product, actor=request.user, **data
            )
        except StockError as exc:
            return _error(exc)
        return Response(self._movement(movement), status=status.HTTP_201_CREATED)

    @extend_schema(
        request=AdjustSerializer,
        responses={201: StockMovementSerializer},
        description=(
            "A stocktake: say what is on the shelf, and the book posts the "
            "difference. A count that already matches is a 409."
        ),
    )
    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None, team_pk=None):
        self.required_capability = STOCK_MANAGE
        warehouse = self.get_object()
        serializer = AdjustSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        product = self._product(data.pop("product_id"))
        try:
            movement = stock.adjust(
                warehouse=warehouse, product=product, actor=request.user, **data
            )
        except StockError as exc:
            return _error(exc)
        return Response(self._movement(movement), status=status.HTTP_201_CREATED)

    @extend_schema(
        request=TransferSerializer,
        responses={201: TransferResultSerializer},
        description="Move goods between two of the team's warehouses: two rows, one event.",
    )
    @action(detail=False, methods=["post"])
    def transfer(self, request, team_pk=None):
        self.required_capability = STOCK_MANAGE
        serializer = TransferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        source = self._warehouse(data.pop("source_id"))
        destination = self._warehouse(data.pop("destination_id"))
        product = self._product(data.pop("product_id"))
        try:
            departure, arrival = stock.transfer(
                source=source,
                destination=destination,
                product=product,
                actor=request.user,
                **data,
            )
        except StockError as exc:
            return _error(exc)
        return Response(
            {"departure": self._movement(departure), "arrival": self._movement(arrival)},
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["warehouse"])
class StockMovementViewSet(_StockViewSet):
    """The stock book across every warehouse of the team, newest first.

    Append-only. There is no edit and no delete, by design — ``reverse``
    corrects a row by posting its opposite, so the history keeps both.
    """

    serializer_class = StockMovementSerializer
    filterset_class = StockMovementFilter
    search_fields = ["note", "product__name"]
    ordering_fields = ["occurred_on", "created_at"]
    ordering = ["-occurred_on", "-created_at"]
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return StockMovement.objects.none()
        return StockMovement.objects.for_team(self.get_team()).select_related(*MOVEMENT_RELATED)

    @extend_schema(
        request=ReverseMovementSerializer,
        responses={201: StockMovementSerializer},
        description=(
            "Undo a movement by posting its opposite. Both stay visible. Reversing "
            "either half of a transfer reverses both. A supplier's goods are "
            "reversed from the supplier's entry instead (409 `reverse_at_source`)."
        ),
    )
    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None, team_pk=None):
        self.required_capability = STOCK_MANAGE
        movement = self.get_object()
        serializer = ReverseMovementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            reversal = stock.reverse_movement(
                movement=movement, actor=request.user, **serializer.validated_data
            )
        except StockError as exc:
            return _error(exc)
        return Response(self._movement(reversal), status=status.HTTP_201_CREATED)
