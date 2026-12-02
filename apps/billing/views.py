"""Billing endpoints.

Two audiences, with opposite security models:

The **team endpoints** are ordinary authenticated API. They are scoped to teams
the caller belongs to — a team they do not belong to is a 404, never a 403 —
and guarded by the same capability table the rest of the product uses, so only
a leader sees prices, invoices or payment state.

The **webhook** is the opposite: unauthenticated as far as DRF is concerned,
because the caller is a payment provider with no account here. The gateway
authenticates it instead, by signature, and a request that fails that check
never reaches the domain.

Nothing behind the wall is itself walled. A team whose licence lapsed must
still be able to read its subscription and pay, or the paywall would be a trap
rather than a gate.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.teams.models import Team
from apps.teams.permissions import HasTeamCapability, IsTeamMember
from apps.teams.roles import BILLING_MANAGE, BILLING_VIEW, TEAM_VIEW

from .gateways import GatewayError, UnknownGateway, WebhookAuthError, get_gateway
from .models import Invoice, Plan
from .money import Money
from .serializers import (
    CancelSerializer,
    CheckoutRequestSerializer,
    CheckoutSerializer,
    EntitlementSerializer,
    HubAccountSerializer,
    HubPayLinkQuerySerializer,
    HubPayUrlSerializer,
    InvoiceSerializer,
    InvoiceWithCheckoutSerializer,
    PlanSerializer,
    PurchaseSeatsSerializer,
    RenewSerializer,
    SubscribeSerializer,
    SubscriptionSerializer,
)
from .services import (
    BillingError,
    cancel,
    checkout_for,
    entitlement,
    handle_event,
    purchase_seats,
    renew,
    resume,
    subscribe,
    subscription_for,
)

logger = logging.getLogger(__name__)


def _error(exc: BillingError, http_status: int | None = None) -> Response:
    """The project's error envelope, with the status the refusal implies."""
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status or exc.http_status,
    )


def _checkout_payload(invoice: Invoice, *, gateway: str, return_url: str) -> dict:
    subscription = invoice.subscription
    body = {
        "invoice": InvoiceSerializer(invoice).data,
        "subscription": SubscriptionSerializer(subscription).data,
        "checkout": None,
    }
    if invoice.is_open:
        checkout = checkout_for(invoice=invoice, gateway=gateway, return_url=return_url)
        body["checkout"] = CheckoutSerializer(checkout).data
    return body


@extend_schema(tags=["billing"])
class PlanViewSet(viewsets.ReadOnlyModelViewSet):
    """The price list. Visible to any signed-in user, so a leader can compare
    plans before their team has a subscription to look at."""

    permission_classes = [IsAuthenticated]
    serializer_class = PlanSerializer
    pagination_class = None
    lookup_field = "code"

    def get_queryset(self):
        return Plan.objects.filter(is_active=True)


class _TeamScoped(APIView):
    """Shared team lookup and capability check.

    Resolving through the caller's memberships means a team they are not on is
    a 404 — the existence of another company's team is not disclosed by this
    endpoint any more than by the team endpoints.
    """

    permission_classes = [IsAuthenticated, IsTeamMember, HasTeamCapability]
    #: Billing is never behind its own paywall.
    paywall_methods: frozenset[str] = frozenset()

    def team_for(self, team_pk, capability: str) -> Team:
        self.required_capability = capability
        team = get_object_or_404(
            Team.objects.filter(memberships__user=self.request.user).distinct(), pk=team_pk
        )
        self.check_object_permissions(self.request, team)
        return team


@extend_schema(tags=["billing"])
class TeamSubscriptionView(_TeamScoped):
    """The team's subscription: read it, buy one, or stop it."""

    @extend_schema(
        responses={
            200: SubscriptionSerializer,
            204: OpenApiResponse(description="This team has never subscribed."),
        },
        description="The team's current subscription, or 204 if it has none.",
    )
    def get(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_VIEW)
        subscription = subscription_for(team)
        if subscription is None:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(SubscriptionSerializer(subscription).data)

    @extend_schema(
        request=SubscribeSerializer,
        responses={201: InvoiceWithCheckoutSerializer},
        description=(
            "Buy a licence. Returns the invoice and how to pay it. Nothing is "
            "granted until that payment is confirmed by the gateway."
        ),
    )
    def post(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_MANAGE)

        serializer = SubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        plan = Plan.objects.filter(code=data["plan"], is_active=True).first()
        if plan is None:
            return Response(
                {
                    "error": {
                        "code": "plan_not_found",
                        "message": f"No plan named '{data['plan']}' is on sale.",
                        "details": {},
                    }
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            invoice = subscribe(team=team, plan=plan, seats=data.get("seats"), actor=request.user)
            body = _checkout_payload(
                invoice,
                gateway=data.get("gateway", ""),
                return_url=data.get("return_url", ""),
            )
        except BillingError as exc:
            return _error(exc)
        except UnknownGateway as exc:
            return Response(
                {"error": {"code": exc.code, "message": str(exc), "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(body, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=CancelSerializer,
        responses={200: SubscriptionSerializer},
        description="Stop billing. By default the team keeps its paid period.",
    )
    def delete(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_MANAGE)
        serializer = CancelSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        try:
            subscription = cancel(
                team=team, at_period_end=serializer.validated_data["at_period_end"]
            )
        except BillingError as exc:
            return _error(exc)
        return Response(SubscriptionSerializer(subscription).data)


@extend_schema(tags=["billing"])
class TeamSeatsView(_TeamScoped):
    """Seats are prepaid quota: buy them before the people arrive."""

    @extend_schema(
        request=PurchaseSeatsSerializer,
        responses={201: InvoiceWithCheckoutSerializer},
        description=(
            "Buy room for more members. The seats appear once the invoice is "
            "paid, not when this returns."
        ),
    )
    def post(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_MANAGE)
        serializer = PurchaseSeatsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            invoice = purchase_seats(team=team, additional=data["additional"], actor=request.user)
            body = _checkout_payload(
                invoice,
                gateway=data.get("gateway", ""),
                return_url=data.get("return_url", ""),
            )
        except BillingError as exc:
            return _error(exc)
        return Response(body, status=status.HTTP_201_CREATED)


@extend_schema(tags=["billing"])
class TeamRenewView(_TeamScoped):
    @extend_schema(
        request=RenewSerializer,
        responses={201: InvoiceWithCheckoutSerializer},
        description="Raise the invoice for the next period at the current seat count.",
    )
    def post(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_MANAGE)
        serializer = RenewSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            invoice = renew(team=team, actor=request.user)
            body = _checkout_payload(
                invoice,
                gateway=data.get("gateway", ""),
                return_url=data.get("return_url", ""),
            )
        except BillingError as exc:
            return _error(exc)
        return Response(body, status=status.HTTP_201_CREATED)


@extend_schema(tags=["billing"])
class TeamResumeView(_TeamScoped):
    @extend_schema(
        request=None,
        responses={200: SubscriptionSerializer},
        description="Undo a cancellation that has not taken effect yet.",
    )
    def post(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_MANAGE)
        try:
            subscription = resume(team=team)
        except BillingError as exc:
            return _error(exc)
        return Response(SubscriptionSerializer(subscription).data)


@extend_schema(tags=["billing"])
class TeamEntitlementView(_TeamScoped):
    """Cheap "can this team use the product" probe, for drawing a paywall.

    Any member may call it, not just the leader: a member blocked by an expired
    licence deserves to be told that is why, rather than getting an unexplained
    402 from every write.
    """

    @extend_schema(responses={200: EntitlementSerializer})
    def get(self, request, team_pk=None):
        team = self.team_for(team_pk, TEAM_VIEW)
        return Response(EntitlementSerializer(entitlement(team)).data)


_LANG = OpenApiParameter(
    "lang", str, required=False, description="Payme page language: uz, ru or en. Default uz."
)


def _hub_licence_missing() -> Response:
    return Response(
        {
            "error": {
                "code": "no_hub_account",
                "message": "This team has no vendor hub account yet.",
                "details": {},
            }
        },
        status=status.HTTP_404_NOT_FOUND,
    )


@extend_schema(tags=["billing"])
class TeamHubAccountView(_TeamScoped):
    """The team's account at the vendor hub: balance, top-ups, plans, history.

    Only under ``BILLING_SOURCE = "hub"``. While local billing decides, money
    paid into the hub would unlock nothing, so this answers 404 rather than
    offer a way to pay that does not count.
    """

    @extend_schema(parameters=[_LANG], responses={200: HubAccountSerializer})
    def get(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_VIEW)
        if settings.BILLING_SOURCE != "hub":
            return _hub_licence_missing()
        from apps.teams.models import Membership
        from apps.vendor.services import hub_account

        membership = Membership.objects.get(team=team, user=request.user)
        account = hub_account(
            team,
            can_switch=membership.can(BILLING_MANAGE),
            language=request.query_params.get("lang", "uz"),
        )
        if account is None:
            return _hub_licence_missing()
        return Response(HubAccountSerializer(account).data)


@extend_schema(tags=["billing"])
class TeamHubPayLinkView(_TeamScoped):
    """A top-up of any amount: the provider's page with payment ID and amount filled in."""

    @extend_schema(
        parameters=[HubPayLinkQuerySerializer, _LANG], responses={200: HubPayUrlSerializer}
    )
    def get(self, request, team_pk=None):
        team = self.team_for(team_pk, BILLING_VIEW)
        if settings.BILLING_SOURCE != "hub":
            return _hub_licence_missing()
        from apps.vendor.services import hub_pay_url, licence_payload

        query = HubPayLinkQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        payload = licence_payload(team)
        if payload is None:
            return _hub_licence_missing()
        tiyin = Money.from_major(query.validated_data["amount"], "UZS").amount
        url = hub_pay_url(
            payload,
            query.validated_data["method"],
            tiyin,
            language=request.query_params.get("lang", "uz"),
        )
        if url is None:
            raise serializers.ValidationError({"method": ["This payment method is not available."]})
        return Response({"url": url})


@extend_schema(tags=["billing"])
class TeamInvoiceViewSet(viewsets.ViewSet):
    """The team's invoices, newest first."""

    permission_classes = [IsAuthenticated, IsTeamMember, HasTeamCapability]
    paywall_methods: frozenset[str] = frozenset()

    def _team(self, team_pk, capability: str) -> Team:
        self.required_capability = capability
        team = get_object_or_404(
            Team.objects.filter(memberships__user=self.request.user).distinct(), pk=team_pk
        )
        self.check_object_permissions(self.request, team)
        return team

    def _invoice(self, team: Team, pk) -> Invoice:
        return get_object_or_404(
            Invoice.objects.filter(subscription__team=team).prefetch_related("lines", "payments"),
            pk=pk,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter("status", str, description="Filter by invoice status, e.g. `open`.")
        ],
        responses={200: InvoiceSerializer(many=True)},
    )
    def list(self, request, team_pk=None):
        team = self._team(team_pk, BILLING_VIEW)
        invoices = Invoice.objects.filter(subscription__team=team).prefetch_related(
            "lines", "payments"
        )
        wanted = request.query_params.get("status")
        if wanted:
            invoices = invoices.filter(status=wanted)
        return Response(InvoiceSerializer(invoices, many=True).data)

    @extend_schema(responses={200: InvoiceSerializer})
    def retrieve(self, request, pk=None, team_pk=None):
        team = self._team(team_pk, BILLING_VIEW)
        return Response(InvoiceSerializer(self._invoice(team, pk)).data)

    @extend_schema(
        request=CheckoutRequestSerializer,
        responses={200: CheckoutSerializer},
        description=(
            "Ask a gateway how to settle an open invoice. Safe to call again — "
            "it starts a fresh attempt rather than duplicating the charge."
        ),
    )
    @action(detail=True, methods=["post"])
    def checkout(self, request, pk=None, team_pk=None):
        team = self._team(team_pk, BILLING_MANAGE)
        invoice = self._invoice(team, pk)

        serializer = CheckoutRequestSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            checkout = checkout_for(
                invoice=invoice,
                gateway=data.get("gateway", ""),
                return_url=data.get("return_url", ""),
            )
        except (BillingError, GatewayError) as exc:
            code = getattr(exc, "code", "gateway_error")
            http_status = getattr(exc, "http_status", status.HTTP_400_BAD_REQUEST)
            return Response(
                {"error": {"code": code, "message": str(exc), "details": {}}},
                status=http_status,
            )
        return Response(CheckoutSerializer(checkout).data)


@extend_schema(
    tags=["billing"],
    request=None,
    responses={
        200: OpenApiResponse(description="Acknowledged, in the gateway's own format."),
        400: OpenApiResponse(description="Authenticated but not understood."),
        401: OpenApiResponse(description="Signature check failed."),
    },
    description=(
        "Payment gateway callback. The URL segment names the gateway, which "
        "authenticates the request itself — this endpoint has no session and "
        "no CSRF. Redelivery of an event already processed is answered from "
        "the stored event and changes nothing."
    ),
)
class WebhookView(APIView):
    """One endpoint, every gateway.

    The gateway does the authenticating, the parsing and the acknowledging;
    everything in between is provider-independent. That is what makes adding
    Payme or Stripe a new class in :mod:`apps.billing.gateways` and a line of
    settings, rather than a new endpoint with its own copy of this logic.
    """

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes: list = []

    def post(self, request, gateway: str):
        try:
            adapter = get_gateway(gateway)
        except UnknownGateway as exc:
            return Response(
                {"error": {"code": exc.code, "message": str(exc), "details": {}}},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            event = adapter.parse_event(request)
        except GatewayError as exc:
            if isinstance(exc, WebhookAuthError):
                # Logged without the body: an unauthenticated caller's payload
                # is untrusted input and does not belong in the log.
                logger.warning("Rejected %s webhook: %s", gateway, exc)
            http_status, body = adapter.error_response(exc)
            return Response(body, status=http_status)

        try:
            outcome = handle_event(gateway=gateway, event=event)
        except BillingError as exc:
            logger.warning("Could not process %s event %s: %s", gateway, event.event_id, exc)
            http_status, body = adapter.error_response(exc)
            return Response(body, status=http_status)

        http_status, body = adapter.ack(event, outcome)
        return Response(body, status=http_status)
