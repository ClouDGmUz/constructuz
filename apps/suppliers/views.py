"""Supplier endpoints.

Nested under a team — ``/teams/<team_pk>/suppliers/`` — so the scoping in
:class:`~apps.teams.viewsets.TeamScopedViewSet` applies unchanged: a team the
caller is not on is a 404, and the capability table decides the rest. Reading
the list is ``supplier.view``, which a member has; changing it is
``supplier.manage``, which only a leader has.

``DELETE`` archives rather than destroys, and ``POST .../restore/`` brings a
supplier back — see the module docstring in :mod:`apps.suppliers.models`.

The payables book hangs off each supplier (``.../suppliers/<id>/entries/``) and,
like the other two books, offers no PUT, PATCH or DELETE: a correction is
``POST .../entries/<id>/reverse/``. What the team owes is ``payable.view`` and
``payable.manage``, leader only — a member reading the directory gets the list
without the figures.
"""

from __future__ import annotations

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response

from apps.cashbox.models import Cashbox
from apps.crm.models import Currency
from apps.products.models import Product
from apps.teams.roles import (
    CASHBOX_MANAGE,
    PAYABLE_MANAGE,
    PAYABLE_VIEW,
    STOCK_MANAGE,
    SUPPLIER_MANAGE,
    SUPPLIER_VIEW,
)
from apps.teams.viewsets import TeamScopedViewSet
from apps.warehouse.models import Warehouse

from . import ledger as payables
from . import services as supplier_service
from .filters import SupplierFilter
from .models import Supplier, SupplierEntry
from .serializers import (
    BALANCE_ANNOTATION,
    ReverseSupplierEntrySerializer,
    SupplierBalanceSerializer,
    SupplierEntrySerializer,
    SupplierEntryWriteSerializer,
    SupplierPatchSerializer,
    SupplierSerializer,
    SupplierStatementRowSerializer,
    SupplierWriteSerializer,
)
from .services import SupplierError

SUPPLIER_CAPABILITIES = {
    "GET": SUPPLIER_VIEW,
    "POST": SUPPLIER_MANAGE,
    "PUT": SUPPLIER_MANAGE,
    "PATCH": SUPPLIER_MANAGE,
    "DELETE": SUPPLIER_MANAGE,
}

# Reads stay outside the wall, as everywhere: a lapsed team can still find the
# number of the merchant it buys from. Archiving is left outside too — tidying
# up is not a payment lever.
SUPPLIER_PAYWALL = frozenset({"POST", "PUT", "PATCH"})

#: Refusals about state rather than about input.
CONFLICTS = frozenset(
    {
        "already_archived",
        "already_reversal",
        "already_reversed",
        "cashbox_closed",
        "duplicate_phone",
        # Returning goods, or reversing a purchase, that the yard no longer holds.
        "insufficient_stock",
        "not_archived",
        "warehouse_archived",
    }
)


def _error(exc: SupplierError) -> Response:
    http_status = status.HTTP_409_CONFLICT if exc.code in CONFLICTS else status.HTTP_400_BAD_REQUEST
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


@extend_schema(tags=["suppliers"])
class SupplierViewSet(TeamScopedViewSet):
    """One team's suppliers."""

    serializer_class = SupplierSerializer
    filterset_class = SupplierFilter
    search_fields = ["name", "contact_name", "phone", "address"]
    ordering_fields = ["name", "created_at", "updated_at"]
    ordering = ["name"]

    capability_map = SUPPLIER_CAPABILITIES
    paywall_methods = SUPPLIER_PAYWALL

    # No PUT: every field but the name is optional, so a whole-row replace
    # would differ from a patch only by clearing what it left out.
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Supplier.objects.none()
        return (
            Supplier.objects.for_team(self.get_team()).select_related("created_by").order_by("name")
        )

    def get_serializer_class(self):
        if self.action in {"create", "partial_update"}:
            return SupplierWriteSerializer
        return SupplierSerializer

    def _read(self, supplier: Supplier) -> dict:
        return SupplierSerializer(supplier, context=self.get_serializer_context()).data

    def _sees_payables(self) -> bool:
        membership = self.get_team().membership_for(self.request.user)
        return membership is not None and membership.can(PAYABLE_VIEW)

    def paginate_queryset(self, queryset):
        """Add what the team owes each supplier on the page, for those who may see it.

        One conditional sum per currency in the list's own query, rather than a
        query per supplier. A member's list never computes the figures at all.
        """
        if self.action == "list" and self._sees_payables():
            queryset = queryset.annotate(
                **{
                    BALANCE_ANNOTATION.format(currency=currency): Sum(
                        "entries__amount", filter=Q(entries__currency=currency)
                    )
                    for currency in Currency.values
                }
            )
        return super().paginate_queryset(queryset)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "swagger_fake_view", False):
            return context
        context["with_balances"] = self.action == "list" and self._sees_payables()
        return context

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "search", str, description="Free text over name, contact, phone and address."
            ),
        ],
        responses={200: SupplierSerializer(many=True)},
        description=(
            "This team's suppliers. Archived ones are left out unless "
            "`archived=true` asks for them."
        ),
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        request=SupplierWriteSerializer,
        responses={201: SupplierSerializer},
        description="Add a supplier. A phone this team already uses is a 409.",
    )
    def create(self, request, *args, **kwargs):
        serializer = SupplierWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            supplier = supplier_service.create_supplier(
                team=self.get_team(), actor=request.user, **serializer.validated_data
            )
        except SupplierError as exc:
            return _error(exc)
        return Response(self._read(supplier), status=status.HTTP_201_CREATED)

    @extend_schema(request=SupplierPatchSerializer, responses={200: SupplierSerializer})
    def partial_update(self, request, *args, **kwargs):
        supplier = self.get_object()
        serializer = SupplierPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            supplier = supplier_service.update_supplier(
                supplier=supplier, **serializer.validated_data
            )
        except SupplierError as exc:
            return _error(exc)
        return Response(self._read(supplier))

    @extend_schema(
        request=None,
        responses={204: None},
        description="Archive a supplier. It leaves the list; POST .../restore/ brings it back.",
    )
    def destroy(self, request, *args, **kwargs):
        supplier = self.get_object()
        try:
            supplier_service.archive_supplier(supplier=supplier)
        except SupplierError as exc:
            return _error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: SupplierSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = SUPPLIER_MANAGE
        supplier = self.get_object()
        try:
            supplier_service.restore_supplier(supplier=supplier)
        except SupplierError as exc:
            return _error(exc)
        return Response(self._read(supplier))

    # --- what the team owes -------------------------------------------------

    @extend_schema(
        responses={200: SupplierBalanceSerializer(many=True)},
        description=(
            "What the team owes all its suppliers together, one row per currency, "
            "never added across currencies."
        ),
    )
    @action(detail=False, methods=["get"])
    def payables(self, request, team_pk=None):
        self.required_capability = PAYABLE_VIEW
        return Response(_balance_rows(payables.team_payables(self.get_team())))

    @extend_schema(
        responses={200: SupplierBalanceSerializer(many=True)},
        description="What the team owes this supplier, one row per currency, zero included.",
    )
    @action(detail=True, methods=["get"])
    def balance(self, request, pk=None, team_pk=None):
        self.required_capability = PAYABLE_VIEW
        return Response(_balance_rows(payables.balances(self.get_object())))

    @extend_schema(
        parameters=[OpenApiParameter("currency", str, description="UZS or USD. Defaults to UZS.")],
        responses={200: SupplierStatementRowSerializer(many=True)},
        description="Every movement in one currency, oldest first, with a running balance.",
    )
    @action(detail=True, methods=["get"])
    def statement(self, request, pk=None, team_pk=None):
        self.required_capability = PAYABLE_VIEW
        supplier = self.get_object()
        try:
            rows = payables.statement(supplier, request.query_params.get("currency", "UZS"))
        except SupplierError as exc:
            return _error(exc)
        return Response(
            SupplierStatementRowSerializer(
                [
                    {
                        "entry": row["entry"],
                        "balance": row["balance"].amount,
                        "balance_display": str(row["balance"]),
                    }
                    for row in rows
                ],
                many=True,
            ).data
        )


def _balance_rows(totals) -> list[dict]:
    return SupplierBalanceSerializer(
        [
            {"currency": currency, "balance": money.amount, "balance_display": str(money)}
            for currency, money in totals.items()
        ],
        many=True,
    ).data


@extend_schema(tags=["suppliers"])
class SupplierEntryViewSet(TeamScopedViewSet):
    """One supplier's payables book: every movement, and the only source of a balance.

    Append-only. There is no edit and no delete, by design — ``reverse``
    corrects a row by posting its opposite, so the history keeps both.
    """

    serializer_class = SupplierEntrySerializer
    filterset_fields = ["currency", "kind"]
    search_fields = ["description", "reference"]
    ordering_fields = ["occurred_on", "created_at", "amount"]
    ordering = ["-occurred_on", "-created_at"]
    http_method_names = ["get", "post", "head", "options"]

    capability_map = {"GET": PAYABLE_VIEW, "POST": PAYABLE_MANAGE}
    # Reads stay outside the wall: a lapsed team must still see what it owes.
    paywall_methods = frozenset({"POST"})

    def get_supplier(self) -> Supplier:
        return get_object_or_404(
            Supplier.objects.for_team(self.get_team()), pk=self.kwargs["supplier_pk"]
        )

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return SupplierEntry.objects.none()
        return (
            SupplierEntry.objects.for_supplier(self.get_supplier())
            # Reverse OneToOnes and the box's name, read on every row.
            .select_related("created_by", "reversal", "cashbox_entry__cashbox")
            .prefetch_related("stock_movements__product", "stock_movements__warehouse")
            .order_by("-occurred_on", "-created_at")
        )

    @extend_schema(
        request=SupplierEntryWriteSerializer,
        responses={201: SupplierEntrySerializer},
        description=(
            "Record a purchase, payment or return. `amount` is always positive; "
            "`kind` decides which way the debt goes. A payment naming "
            "`cashbox_id` also takes the money out of that box, under "
            "`cashbox_reason`, in the same transaction. A purchase or a return "
            "may list its goods in `lines` with a `warehouse_id`: the amount is "
            "then their total, and the stock moves in the same transaction."
        ),
    )
    def create(self, request, *args, **kwargs):
        supplier = self.get_supplier()
        serializer = SupplierEntryWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        cashbox = self._cashbox(supplier.team, data.pop("cashbox_id", None))
        warehouse = self._warehouse(supplier.team, data.pop("warehouse_id", None))
        lines = self._lines(supplier.team, data.pop("lines", None))

        try:
            entry = payables.record_entry(
                supplier=supplier,
                actor=request.user,
                cashbox=cashbox,
                warehouse=warehouse,
                lines=lines,
                **data,
            )
        except SupplierError as exc:
            return _error(exc)
        return Response(self._read(entry), status=status.HTTP_201_CREATED)

    @extend_schema(
        request=ReverseSupplierEntrySerializer,
        responses={201: SupplierEntrySerializer},
        description=(
            "Undo an entry by posting its opposite. Both stay visible. A payment "
            "that left a cashbox is put back into it too."
        ),
    )
    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None, supplier_pk=None, team_pk=None):
        self.required_capability = PAYABLE_MANAGE
        entry = self.get_object()
        serializer = ReverseSupplierEntrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            reversal = payables.reverse_entry(
                entry=entry, actor=request.user, **serializer.validated_data
            )
        except SupplierError as exc:
            return _error(exc)
        return Response(self._read(reversal), status=status.HTTP_201_CREATED)

    def _cashbox(self, team, cashbox_id):
        """A box of this team, which the caller may take money out of, or none.

        Moving cash is its own capability. Every role that holds one holds the
        other today, but the check is what keeps that true when a bookkeeper
        role arrives that records debts without touching the drawer.
        """
        if cashbox_id is None:
            return None
        cashbox = get_object_or_404(Cashbox.objects.filter(team=team), pk=cashbox_id)
        membership = team.membership_for(self.request.user)
        if membership is None or not membership.can(CASHBOX_MANAGE):
            raise PermissionDenied("Your role on this team does not allow moving cash.")
        return cashbox

    def _warehouse(self, team, warehouse_id):
        """A warehouse of this team, which the caller may move goods through, or none.

        Stock is its own capability for the same reason cash is: today every
        role that records a debt may also move goods, and the check is what
        keeps a future bookkeeper role from filling a yard on paper.
        """
        if warehouse_id is None:
            return None
        warehouse = get_object_or_404(Warehouse.objects.for_team(team), pk=warehouse_id)
        membership = team.membership_for(self.request.user)
        if membership is None or not membership.can(STOCK_MANAGE):
            raise PermissionDenied("Your role on this team does not allow moving stock.")
        return warehouse

    def _lines(self, team, lines):
        """The invoice's lines with their products looked up in one query.

        A product id from another team is a 404 like any other foreign id.
        """
        if not lines:
            return None
        products = Product.objects.for_team(team).in_bulk({line["product_id"] for line in lines})
        missing = {line["product_id"] for line in lines} - set(products)
        if missing:
            raise NotFound("No such product on this team.")
        return [
            {
                "product": products[line["product_id"]],
                "quantity": line["quantity"],
                "unit_price": line["unit_price"],
            }
            for line in lines
        ]

    def _read(self, entry: SupplierEntry) -> dict:
        fresh = (
            SupplierEntry.objects.select_related("created_by", "cashbox_entry__cashbox")
            .prefetch_related("stock_movements__product", "stock_movements__warehouse")
            .get(pk=entry.pk)
        )
        return SupplierEntrySerializer(fresh, context=self.get_serializer_context()).data
