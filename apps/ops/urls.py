"""Operator console routes, mounted at /api/v1/ops/.

Every view here is staff-only through `StaffOnly`, so there is no per-route
permission to forget. Written out rather than routed, to match the rest of the
project.
"""

from django.urls import path

from .views import (
    OpsInvoiceViewSet,
    OpsPlanViewSet,
    OpsSubscriptionViewSet,
    OpsUserViewSet,
    OpsWebhookEventViewSet,
    OverviewView,
    ProvisionAccountView,
    RevenueView,
)

app_name = "ops"

subscription_list = OpsSubscriptionViewSet.as_view({"get": "list"})
subscription_detail = OpsSubscriptionViewSet.as_view({"get": "retrieve"})

invoice_list = OpsInvoiceViewSet.as_view({"get": "list"})
invoice_detail = OpsInvoiceViewSet.as_view({"get": "retrieve"})
invoice_settle = OpsInvoiceViewSet.as_view({"post": "settle"})
invoice_void = OpsInvoiceViewSet.as_view({"post": "void"})

plan_list = OpsPlanViewSet.as_view({"get": "list"})
plan_detail = OpsPlanViewSet.as_view({"get": "retrieve", "patch": "partial_update"})

webhook_list = OpsWebhookEventViewSet.as_view({"get": "list"})

user_list = OpsUserViewSet.as_view({"get": "list"})
user_detail = OpsUserViewSet.as_view({"get": "retrieve", "patch": "partial_update"})

urlpatterns = [
    path("overview/", OverviewView.as_view(), name="overview"),
    # The only way onto the product: see ProvisionAccountView.
    path("accounts/", ProvisionAccountView.as_view(), name="provision-account"),
    path("revenue/", RevenueView.as_view(), name="revenue"),
    path("subscriptions/", subscription_list, name="subscription-list"),
    path("subscriptions/<uuid:pk>/", subscription_detail, name="subscription-detail"),
    path("invoices/", invoice_list, name="invoice-list"),
    path("invoices/<uuid:pk>/", invoice_detail, name="invoice-detail"),
    path("invoices/<uuid:pk>/settle/", invoice_settle, name="invoice-settle"),
    path("invoices/<uuid:pk>/void/", invoice_void, name="invoice-void"),
    path("plans/", plan_list, name="plan-list"),
    path("plans/<slug:code>/", plan_detail, name="plan-detail"),
    path("webhooks/", webhook_list, name="webhook-list"),
    path("users/", user_list, name="user-list"),
    path("users/<uuid:pk>/", user_detail, name="user-detail"),
]
