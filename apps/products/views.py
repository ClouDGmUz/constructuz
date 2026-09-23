"""Price list endpoints.

Nested under a team — ``/teams/<team_pk>/products/`` — so the scoping in
:class:`~apps.teams.viewsets.TeamScopedViewSet` applies unchanged: a team the
caller is not on is a 404, and the capability table decides the rest. Reading
the list is ``product.view``, which a member has; changing it is
``product.manage``, which only a leader has.

``DELETE`` archives rather than destroys, and ``POST .../restore/`` brings a
line back. There is no hard delete, because a quote that quoted a product has
to stay readable — see the module docstring in :mod:`apps.products.models`.
"""

from __future__ import annotations

from django.db.models import Count
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.teams.roles import PRODUCT_MANAGE, PRODUCT_VIEW
from apps.teams.viewsets import TeamScopedViewSet

from . import services as product_service
from .filters import ProductFilter
from .models import Product, ProductCategory
from .serializers import (
    ProductCategoryPatchSerializer,
    ProductCategorySerializer,
    ProductCategoryWriteSerializer,
    ProductPatchSerializer,
    ProductSerializer,
    ProductWriteSerializer,
)
from .services import ProductError

PRODUCT_CAPABILITIES = {
    "GET": PRODUCT_VIEW,
    "POST": PRODUCT_MANAGE,
    "PUT": PRODUCT_MANAGE,
    "PATCH": PRODUCT_MANAGE,
    "DELETE": PRODUCT_MANAGE,
}

# Reads stay outside the wall, as the cashbox's and the ledger's do: a team
# whose licence lapsed must still be able to see the price list it built.
# Archiving is left outside too — tidying up is not a payment lever.
PRODUCT_PAYWALL = frozenset({"POST", "PUT", "PATCH"})

#: Refusals about state rather than about input. A duplicate is a conflict with
#: a row that already exists; a bad price is simply a bad price.
CONFLICTS = frozenset(
    {
        "already_archived",
        "duplicate_category",
        "duplicate_product",
        "not_archived",
    }
)


def _error(exc: ProductError, http_status: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


def _status_for(exc: ProductError) -> int:
    return status.HTTP_409_CONFLICT if exc.code in CONFLICTS else status.HTTP_400_BAD_REQUEST


def _truthy(value) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


@extend_schema(tags=["products"])
class ProductCategoryViewSet(TeamScopedViewSet):
    """A team's own groupings of its price list.

    **There is no delete.** ``PROTECT`` on the product's side refuses to remove
    a category any line sits in, so a delete endpoint would work on a category
    nobody used and fail on every one that mattered. Retiring one —
    ``is_active: false`` — takes it out of the pickers and leaves the products
    in it exactly where they were.
    """

    serializer_class = ProductCategorySerializer
    capability_map = PRODUCT_CAPABILITIES
    paywall_methods = PRODUCT_PAYWALL
    http_method_names = ["get", "post", "patch", "head", "options"]

    # A bare list, not a page. A team's groupings are a dozen or so rows and the
    # first caller is a picker on a product form: a form that had to fetch page
    # two to offer "Roofing" would be a worse form for no gain.
    pagination_class = None

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ProductCategory.objects.none()

        catalogue = ProductCategory.objects.for_team(self.get_team()).annotate(
            product_count=Count("products", distinct=True)
        )

        # A detail lookup finds a retired row: the endpoint that brings one back
        # has to be able to reach it.
        if self.action != "list":
            return catalogue

        if not _truthy(self.request.query_params.get("include_retired")):
            catalogue = catalogue.active()
        return catalogue.order_by("sort_order", "name")

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="include_retired",
                description="Include categories taken out of use. Off by default.",
                required=False,
                type=bool,
            ),
        ],
        responses={200: ProductCategorySerializer(many=True)},
        description="This team's product categories, with how many lines sit in each.",
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(
        request=ProductCategoryWriteSerializer,
        responses={201: ProductCategorySerializer},
        description=(
            "Add a category. The code is derived from the name unless one is "
            "given, and a name this team already uses is a 409."
        ),
    )
    def create(self, request, *args, **kwargs):
        team = self.get_team()
        serializer = ProductCategoryWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            category = product_service.create_category(team=team, **serializer.validated_data)
        except ProductError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(category), status=status.HTTP_201_CREATED)

    @extend_schema(
        request=ProductCategoryPatchSerializer,
        responses={200: ProductCategorySerializer},
        description=(
            "Rename, reorder or retire one category. The code cannot be "
            "changed: products quote it and a report groups by it."
        ),
    )
    def partial_update(self, request, *args, **kwargs):
        category = self.get_object()
        serializer = ProductCategoryPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        try:
            category = product_service.update_category(
                category=category, **serializer.validated_data
            )
        except ProductError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(category))

    def _read(self, category: ProductCategory) -> dict:
        """Serialize one category the way the list does.

        ``product_count`` is an annotation the list adds, so a row that never
        went through that queryset — the create response — has to answer the
        question honestly rather than leave the field missing.
        """
        if not hasattr(category, "product_count"):
            category.product_count = category.products.count()
        return ProductCategorySerializer(category, context=self.get_serializer_context()).data


@extend_schema(tags=["products"])
class ProductViewSet(TeamScopedViewSet):
    """One team's price list."""

    serializer_class = ProductSerializer
    filterset_class = ProductFilter
    search_fields = ["name", "code", "description"]
    ordering_fields = ["name", "price", "sort_order", "created_at", "updated_at"]
    ordering = ["sort_order", "name"]

    capability_map = PRODUCT_CAPABILITIES
    paywall_methods = PRODUCT_PAYWALL

    # No PUT. Every field a caller may set is optional on the way in, so a
    # whole-row replace would differ from a patch only by silently clearing the
    # fields it left out — which on a price list means a description nobody
    # meant to delete.
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Product.objects.none()
        return (
            Product.objects.for_team(self.get_team()).with_related().order_by("sort_order", "name")
        )

    def get_serializer_class(self):
        if self.action in {"create", "partial_update"}:
            return ProductWriteSerializer
        return ProductSerializer

    def _read(self, product: Product) -> dict:
        return ProductSerializer(product, context=self.get_serializer_context()).data

    def _category(self, team, category_id):
        """Resolve a ``category_id`` to a row of this team, or 404.

        Scoped to the team on the way in, so an id belonging to somebody else
        is a lookup that finds nothing rather than a permission argument.
        """
        if category_id is None:
            return None
        return get_object_or_404(ProductCategory.objects.for_team(team), pk=category_id)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "search", str, description="Free text over name, code and description."
            ),
        ],
        responses={200: ProductSerializer(many=True)},
        description=(
            "This team's price list. Archived lines are left out unless "
            "`archived=true` asks for them."
        ),
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(request=ProductWriteSerializer, responses={201: ProductSerializer})
    def create(self, request, *args, **kwargs):
        team = self.get_team()
        serializer = ProductWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        category = self._category(team, data.pop("category_id", None))

        try:
            product = product_service.create_product(
                team=team, actor=request.user, category=category, **data
            )
        except ProductError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(product), status=status.HTTP_201_CREATED)

    @extend_schema(request=ProductPatchSerializer, responses={200: ProductSerializer})
    def partial_update(self, request, *args, **kwargs):
        product = self.get_object()
        serializer = ProductPatchSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        if "category_id" in data:
            data["category"] = self._category(product.team, data.pop("category_id"))

        try:
            product = product_service.update_product(product=product, **data)
        except ProductError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(product))

    @extend_schema(
        request=None,
        responses={204: None},
        description=(
            "Archive a line. It leaves the list and the pickers; every quote "
            "that named it stays readable, and POST .../restore/ brings it back."
        ),
    )
    def destroy(self, request, *args, **kwargs):
        product = self.get_object()
        try:
            product_service.archive_product(product=product)
        except ProductError as exc:
            return _error(exc, _status_for(exc))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: ProductSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = PRODUCT_MANAGE
        product = self.get_object()
        try:
            product_service.restore_product(product=product)
        except ProductError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(product))
