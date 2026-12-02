"""Billing routes.

Written out rather than routed, to match the teams app and to keep the
capability each verb needs readable next to it.

The webhook sits at the top level rather than under a team, because the caller
is a payment provider that knows about an invoice number and nothing about our
tenancy. Its gateway segment is the registry key from
``settings.BILLING_GATEWAYS``, so a new provider needs no route of its own.
"""

from django.urls import path

from .views import (
    PlanViewSet,
    TeamEntitlementView,
    TeamHubAccountView,
    TeamHubPayLinkView,
    TeamInvoiceViewSet,
    TeamRenewView,
    TeamResumeView,
    TeamSeatsView,
    TeamSubscriptionView,
    WebhookView,
)

app_name = "billing"

plan_list = PlanViewSet.as_view({"get": "list"})
plan_detail = PlanViewSet.as_view({"get": "retrieve"})

invoice_list = TeamInvoiceViewSet.as_view({"get": "list"})
invoice_detail = TeamInvoiceViewSet.as_view({"get": "retrieve"})
invoice_checkout = TeamInvoiceViewSet.as_view({"post": "checkout"})

urlpatterns = [
    path("plans/", plan_list, name="plan-list"),
    path("plans/<slug:code>/", plan_detail, name="plan-detail"),
    path("webhooks/<slug:gateway>/", WebhookView.as_view(), name="webhook"),
    path(
        "teams/<uuid:team_pk>/subscription/",
        TeamSubscriptionView.as_view(),
        name="subscription",
    ),
    path("teams/<uuid:team_pk>/subscription/seats/", TeamSeatsView.as_view(), name="seats"),
    path("teams/<uuid:team_pk>/subscription/renew/", TeamRenewView.as_view(), name="renew"),
    path("teams/<uuid:team_pk>/subscription/resume/", TeamResumeView.as_view(), name="resume"),
    path(
        "teams/<uuid:team_pk>/entitlement/",
        TeamEntitlementView.as_view(),
        name="entitlement",
    ),
    path("teams/<uuid:team_pk>/hub/", TeamHubAccountView.as_view(), name="hub-account"),
    path("teams/<uuid:team_pk>/hub/pay-link/", TeamHubPayLinkView.as_view(), name="hub-pay-link"),
    path("teams/<uuid:team_pk>/invoices/", invoice_list, name="invoice-list"),
    path("teams/<uuid:team_pk>/invoices/<uuid:pk>/", invoice_detail, name="invoice-detail"),
    path(
        "teams/<uuid:team_pk>/invoices/<uuid:pk>/checkout/",
        invoice_checkout,
        name="invoice-checkout",
    ),
]
