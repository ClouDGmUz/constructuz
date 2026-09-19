"""Operator console routes, mounted at /api/v1/ops/.

Every view here is staff-only through `StaffOnly`, so there is no per-route
permission to forget. Written out rather than routed, to match the rest of the
project.
"""

from django.urls import path

from .views import (
    OpsAccessRequestViewSet,
    OpsInvoiceViewSet,
    OpsPlanViewSet,
    OpsSubscriptionViewSet,
    OpsTeamViewSet,
    OpsUserViewSet,
    OpsWebhookEventViewSet,
    OverviewView,
    ProvisionAccountView,
    RevenueView,
)

app_name = "ops"

subscription_list = OpsSubscriptionViewSet.as_view({"get": "list"})
subscription_detail = OpsSubscriptionViewSet.as_view({"get": "retrieve"})
subscription_change_plan = OpsSubscriptionViewSet.as_view({"post": "plan"})
subscription_set_seats = OpsSubscriptionViewSet.as_view({"post": "seats"})
subscription_extend = OpsSubscriptionViewSet.as_view({"post": "extend"})
subscription_cancel = OpsSubscriptionViewSet.as_view({"post": "cancel"})
subscription_resume = OpsSubscriptionViewSet.as_view({"post": "resume"})

invoice_list = OpsInvoiceViewSet.as_view({"get": "list"})
invoice_detail = OpsInvoiceViewSet.as_view({"get": "retrieve"})
invoice_settle = OpsInvoiceViewSet.as_view({"post": "settle"})
invoice_void = OpsInvoiceViewSet.as_view({"post": "void"})

plan_list = OpsPlanViewSet.as_view({"get": "list"})
plan_detail = OpsPlanViewSet.as_view({"get": "retrieve", "patch": "partial_update"})

webhook_list = OpsWebhookEventViewSet.as_view({"get": "list"})

team_list = OpsTeamViewSet.as_view({"get": "list"})
team_detail = OpsTeamViewSet.as_view({"get": "retrieve"})

user_list = OpsUserViewSet.as_view({"get": "list", "post": "create"})
user_detail = OpsUserViewSet.as_view({"get": "retrieve", "patch": "partial_update"})
user_link_team = OpsUserViewSet.as_view({"post": "link_team"})
user_unlink_team = OpsUserViewSet.as_view({"delete": "unlink_team"})

access_request_list = OpsAccessRequestViewSet.as_view({"get": "list"})
access_request_detail = OpsAccessRequestViewSet.as_view({"get": "retrieve"})
access_request_approve = OpsAccessRequestViewSet.as_view({"post": "approve"})
access_request_reject = OpsAccessRequestViewSet.as_view({"post": "reject"})

urlpatterns = [
    path("overview/", OverviewView.as_view(), name="overview"),
    # The only way onto the product: see ProvisionAccountView.
    path("accounts/", ProvisionAccountView.as_view(), name="provision-account"),
    path("revenue/", RevenueView.as_view(), name="revenue"),
    path("subscriptions/", subscription_list, name="subscription-list"),
    path("subscriptions/<uuid:pk>/", subscription_detail, name="subscription-detail"),
    path(
        "subscriptions/<uuid:pk>/plan/",
        subscription_change_plan,
        name="subscription-change-plan",
    ),
    path(
        "subscriptions/<uuid:pk>/seats/",
        subscription_set_seats,
        name="subscription-set-seats",
    ),
    path("subscriptions/<uuid:pk>/extend/", subscription_extend, name="subscription-extend"),
    path("subscriptions/<uuid:pk>/cancel/", subscription_cancel, name="subscription-cancel"),
    path("subscriptions/<uuid:pk>/resume/", subscription_resume, name="subscription-resume"),
    path("invoices/", invoice_list, name="invoice-list"),
    path("invoices/<uuid:pk>/", invoice_detail, name="invoice-detail"),
    path("invoices/<uuid:pk>/settle/", invoice_settle, name="invoice-settle"),
    path("invoices/<uuid:pk>/void/", invoice_void, name="invoice-void"),
    path("plans/", plan_list, name="plan-list"),
    path("plans/<slug:code>/", plan_detail, name="plan-detail"),
    path("webhooks/", webhook_list, name="webhook-list"),
    path("teams/", team_list, name="team-list"),
    path("teams/<uuid:pk>/", team_detail, name="team-detail"),
    path("users/", user_list, name="user-list"),
    path("users/<uuid:pk>/", user_detail, name="user-detail"),
    path("users/<uuid:pk>/teams/", user_link_team, name="user-link-team"),
    path(
        "users/<uuid:pk>/teams/<uuid:team_id>/",
        user_unlink_team,
        name="user-unlink-team",
    ),
    path("requests/", access_request_list, name="access-request-list"),
    path("requests/<uuid:pk>/", access_request_detail, name="access-request-detail"),
    path(
        "requests/<uuid:pk>/approve/",
        access_request_approve,
        name="access-request-approve",
    ),
    path(
        "requests/<uuid:pk>/reject/",
        access_request_reject,
        name="access-request-reject",
    ),
]
