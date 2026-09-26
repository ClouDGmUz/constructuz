"""Supplier endpoints.

Nested under a team — ``/teams/<team_pk>/suppliers/`` — so the scoping in
:class:`~apps.teams.viewsets.TeamScopedViewSet` applies unchanged: a team the
caller is not on is a 404, and the capability table decides the rest. Reading
the list is ``supplier.view``, which a member has; changing it is
``supplier.manage``, which only a leader has.

``DELETE`` archives rather than destroys, and ``POST .../restore/`` brings a
supplier back — see the module docstring in :mod:`apps.suppliers.models`.
"""

from __future__ import annotations

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.teams.roles import SUPPLIER_MANAGE, SUPPLIER_VIEW
from apps.teams.viewsets import TeamScopedViewSet

from . import services as supplier_service
from .filters import SupplierFilter
from .models import Supplier
from .serializers import SupplierPatchSerializer, SupplierSerializer, SupplierWriteSerializer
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
CONFLICTS = frozenset({"already_archived", "duplicate_phone", "not_archived"})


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
