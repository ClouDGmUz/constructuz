"""Price list routes, mounted under ``/api/v1/teams/<team_pk>/products/``.

Written out rather than using a nested router, matching apps/crm/urls.py and
apps/cashbox/urls.py: one fewer dependency, and the shape of the tree is
readable in one screen.

``categories/`` comes before ``<uuid:pk>/`` so it is never read as a product id.
"""

from django.urls import path

from .views import ProductCategoryViewSet, ProductViewSet

app_name = "products"

category_list = ProductCategoryViewSet.as_view({"get": "list", "post": "create"})
category_detail = ProductCategoryViewSet.as_view({"patch": "partial_update"})

product_list = ProductViewSet.as_view({"get": "list", "post": "create"})
product_detail = ProductViewSet.as_view(
    {"get": "retrieve", "patch": "partial_update", "delete": "destroy"}
)
product_restore = ProductViewSet.as_view({"post": "restore"})

urlpatterns = [
    path("categories/", category_list, name="category-list"),
    path("categories/<uuid:pk>/", category_detail, name="category-detail"),
    path("", product_list, name="product-list"),
    path("<uuid:pk>/", product_detail, name="product-detail"),
    path("<uuid:pk>/restore/", product_restore, name="product-restore"),
]
