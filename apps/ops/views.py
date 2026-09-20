"""The operator console's API.

Staff only, every endpoint, through ``IsAdminUser``. Nothing here is
tenant-scoped: that is the whole point of it, and also why the permission is
declared on a base class rather than per view — a new endpoint added to this
module is staff-only by default, and forgetting to say so cannot quietly expose
every customer's billing.

This sits *alongside* the Django admin rather than replacing it. Daily work
lives here: see who owes money, confirm a payment, change a price, find out why
a callback did not land. Rare and destructive things — deleting rows, fixing
data by hand, granting permissions — stay in the admin, which does not depend
on this code being right.

Reads are deliberately generous and writes are deliberately few. The only
mutations are the three an operator actually performs: settle an invoice, void
one, and edit a price.
"""

from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.db.models import Count, Prefetch, Q
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import Invoice, Payment, Plan, Subscription, WebhookEvent
from apps.billing.services import BillingError, mark_invoice_paid, void_invoice
from apps.onboarding.models import AccessRequest
from apps.teams.models import Membership, Team

from . import metrics, services
from .serializers import (
    ApproveAccessRequestSerializer,
    ChangePlanSerializer,
    ExtendPeriodSerializer,
    MoneyBucketSerializer,
    OpsAccessRequestSerializer,
    OpsInvoiceSerializer,
    OpsMembershipSerializer,
    OpsPlanSerializer,
    OpsSubscriptionSerializer,
    OpsTeamSerializer,
    OpsUserCreateSerializer,
    OpsUserSerializer,
    OpsUserTeamSerializer,
    OpsUserUpdateSerializer,
    OpsWebhookEventSerializer,
    OverviewSerializer,
    ProvisionAccountSerializer,
    ProvisionedAccountSerializer,
    SetSeatsSerializer,
    SettleInvoiceSerializer,
)

logger = logging.getLogger(__name__)

User = get_user_model()


class StaffOnly:
    """Mixin, so staff-only is the default rather than something to remember."""

    permission_classes = [IsAdminUser]


def _error(exc: BillingError) -> Response:
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=getattr(exc, "http_status", status.HTTP_400_BAD_REQUEST),
    )


def _already_reviewed(application: AccessRequest) -> dict:
    return {
        "error": {
            "code": "already_reviewed",
            "message": f"This request is already {application.status}.",
            "details": {},
        }
    }


@extend_schema(tags=["ops"])
class OverviewView(StaffOnly, APIView):
    """Recurring revenue, what is owed, and what needs looking at."""

    @extend_schema(
        responses={200: OverviewSerializer},
        description=(
            "Every money figure is a list with one entry per currency. There is "
            "no exchange rate in this system, so totals are never combined."
        ),
    )
    def get(self, request):
        return Response(OverviewSerializer(metrics.overview()).data)


@extend_schema(tags=["ops"])
class RevenueView(StaffOnly, APIView):
    """Collected revenue by month, oldest first."""

    @extend_schema(
        parameters=[OpenApiParameter("months", int, description="How far back. Default 12.")],
        responses={200: MoneyBucketSerializer(many=True)},
    )
    def get(self, request):
        try:
            months = max(1, min(36, int(request.query_params.get("months", 12))))
        except (TypeError, ValueError):
            months = 12
        return Response(MoneyBucketSerializer(metrics.revenue_by_month(months), many=True).data)


@extend_schema(tags=["ops"])
class OpsSubscriptionViewSet(StaffOnly, viewsets.ReadOnlyModelViewSet):
    """Every customer's licence."""

    serializer_class = OpsSubscriptionSerializer
    filterset_fields = ["status", "plan__code", "cancel_at_period_end"]
    search_fields = ["team__name", "plan__code"]
    ordering_fields = ["created_at", "current_period_end", "seats", "status"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Subscription.objects.none()
        return (
            Subscription.objects.select_related("plan", "team")
            # The leader's phone is the operator's way of contacting a customer,
            # and `Team.leader` is a query per row without this.
            .prefetch_related(
                Prefetch(
                    "team__memberships",
                    queryset=Membership.objects.filter(role="leader").select_related("user"),
                    to_attr="_leader_rows",
                )
            ).annotate(
                # Counted the same way the paywall counts it: members plus the
                # invites still holding a seat.
                seats_used_count=Count("team__memberships", distinct=True)
                + Count(
                    "team__invites",
                    filter=Q(team__invites__status="pending"),
                    distinct=True,
                ),
                open_invoice_count=Count(
                    "invoices", filter=Q(invoices__status=Invoice.Status.OPEN), distinct=True
                ),
            )
        )

    @extend_schema(
        request=ChangePlanSerializer,
        responses={200: OpsSubscriptionSerializer},
        description="Move a team onto another plan. The paid-up period is untouched.",
    )
    @action(detail=True, methods=["post"])
    def plan(self, request, pk=None):
        subscription = self.get_object()
        serializer = ChangePlanSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)

        plan = Plan.objects.filter(code=serializer.validated_data["plan"]).first()
        if plan is None:
            return Response(
                {
                    "error": {
                        "code": "plan_not_found",
                        "message": "No such plan.",
                        "details": {},
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            services.change_plan(subscription=subscription, plan=plan, actor=request.user)
        except BillingError as exc:
            return _error(exc)
        return Response(OpsSubscriptionSerializer(self._reread(subscription)).data)

    @extend_schema(
        request=SetSeatsSerializer,
        responses={200: OpsSubscriptionSerializer},
        description=(
            "Set the seat quota directly, without an invoice. Refused below the "
            "seats already in use."
        ),
    )
    @action(detail=True, methods=["post"])
    def seats(self, request, pk=None):
        subscription = self.get_object()
        serializer = SetSeatsSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)

        try:
            services.set_seats(
                subscription=subscription,
                seats=serializer.validated_data["seats"],
                actor=request.user,
            )
        except BillingError as exc:
            return _error(exc)
        return Response(OpsSubscriptionSerializer(self._reread(subscription)).data)

    @extend_schema(
        request=ExtendPeriodSerializer,
        responses={200: OpsSubscriptionSerializer},
        description=(
            "Grant access by pushing the paid-up date out, without payment. A "
            "lapsed or unpaid licence becomes active."
        ),
    )
    @action(detail=True, methods=["post"])
    def extend(self, request, pk=None):
        subscription = self.get_object()
        serializer = ExtendPeriodSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)

        try:
            services.extend_period(
                subscription=subscription,
                months=serializer.validated_data["months"],
                actor=request.user,
            )
        except BillingError as exc:
            return _error(exc)
        return Response(OpsSubscriptionSerializer(self._reread(subscription)).data)

    @extend_schema(
        request=None,
        responses={200: OpsSubscriptionSerializer},
        description="Stop the licence renewing. The team keeps the time it has paid for.",
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        subscription = self.get_object()
        try:
            services.cancel_at_period_end(subscription=subscription, actor=request.user)
        except BillingError as exc:
            return _error(exc)
        return Response(OpsSubscriptionSerializer(self._reread(subscription)).data)

    @extend_schema(
        request=None,
        responses={200: OpsSubscriptionSerializer},
        description="Undo a scheduled cancellation that has not taken effect yet.",
    )
    @action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        subscription = self.get_object()
        try:
            services.resume(subscription=subscription, actor=request.user)
        except BillingError as exc:
            return _error(exc)
        return Response(OpsSubscriptionSerializer(self._reread(subscription)).data)

    def _reread(self, subscription: Subscription) -> Subscription:
        """Fetch the row again so the annotations are current after a write."""
        return self.get_queryset().get(pk=subscription.pk)


@extend_schema(tags=["ops"])
class OpsInvoiceViewSet(
    StaffOnly, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """Every invoice, and the two things an operator does to one."""

    serializer_class = OpsInvoiceSerializer
    filterset_fields = ["status", "kind", "currency"]
    search_fields = ["number", "subscription__team__name"]
    ordering_fields = ["created_at", "due_at", "paid_at", "total"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Invoice.objects.none()
        queryset = Invoice.objects.select_related(
            "plan", "subscription", "subscription__team"
        ).prefetch_related(
            Prefetch(
                "payments",
                queryset=Payment.objects.filter(status=Payment.Status.PAID),
                to_attr="_paid_rows",
            )
        )
        if self.request.query_params.get("overdue") in {"1", "true", "True"}:
            from django.utils import timezone

            queryset = queryset.filter(status=Invoice.Status.OPEN, due_at__lt=timezone.now())
        return queryset

    @extend_schema(
        request=SettleInvoiceSerializer,
        responses={
            200: OpsInvoiceSerializer,
            400: OpenApiResponse(description="Not an open invoice."),
        },
        description=(
            "Confirm money that arrived somewhere this API cannot see — a bank "
            "transfer, a cash office. Goes through the same function a gateway "
            "callback does, so it gets the same grant, the same locking and the "
            "same idempotency; settling twice grants once."
        ),
    )
    @action(detail=True, methods=["post"])
    def settle(self, request, pk=None):
        invoice = self.get_object()
        serializer = SettleInvoiceSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)

        if not invoice.is_open:
            return Response(
                {
                    "error": {
                        "code": "invoice_not_open",
                        "message": f"Invoice {invoice.number} is already {invoice.status}.",
                        "details": {},
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            mark_invoice_paid(
                invoice=invoice,
                gateway="manual",
                # Keyed on the invoice, so settling the same one twice updates
                # one payment row rather than adding a second.
                external_id=f"ops:{invoice.number}",
                payload={
                    "source": "ops_console",
                    "by": str(request.user.pk),
                    "by_phone": request.user.phone,
                    "reference": serializer.validated_data.get("reference", ""),
                    "note": serializer.validated_data.get("note", ""),
                },
            )
        except BillingError as exc:
            return _error(exc)

        logger.info("Invoice %s settled by hand by %s", invoice.number, request.user.pk)
        return Response(OpsInvoiceSerializer(self._reread(invoice)).data)

    @extend_schema(
        request=None,
        responses={200: OpsInvoiceSerializer},
        description="Write off an invoice that will never be paid. A paid one cannot be voided.",
    )
    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        invoice = self.get_object()
        try:
            void_invoice(invoice=invoice)
        except BillingError as exc:
            return _error(exc)
        return Response(OpsInvoiceSerializer(self._reread(invoice)).data)

    def _reread(self, invoice: Invoice) -> Invoice:
        """Fetch the row again after a write, prefetches and all.

        `refresh_from_db` is not enough: `Prefetch(to_attr=...)` stores its
        result as a plain attribute, which refreshing does not clear, so a
        payment made during the request would be serialized from the empty list
        that was prefetched before it existed.
        """
        return self.get_queryset().get(pk=invoice.pk)


@extend_schema(tags=["ops"])
class OpsPlanViewSet(
    StaffOnly,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """The price list.

    Editable, but only the parts that are safe to change. `code`, `currency`
    and `period` are what existing invoices were priced against — changing one
    would silently reinterpret history, so a new plan is the way to change them.

    Changing a price never touches an existing subscription: an invoice records
    what was bought, and the new price applies from the next renewal.
    """

    serializer_class = OpsPlanSerializer
    lookup_field = "code"
    pagination_class = None
    ordering = ["sort_order", "price"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Plan.objects.none()
        return Plan.objects.annotate(
            subscriber_count=Count(
                "subscriptions",
                filter=Q(subscriptions__status=Subscription.Status.ACTIVE),
                distinct=True,
            )
        ).order_by("sort_order", "price")


@extend_schema(tags=["ops"])
class OpsWebhookEventViewSet(StaffOnly, viewsets.ReadOnlyModelViewSet):
    """The callback log — where you look when a customer says they paid.

    Read-only here as it is in the admin. This is evidence.
    """

    serializer_class = OpsWebhookEventSerializer
    filterset_fields = ["gateway", "status", "event_type"]
    search_fields = ["event_id", "error"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return WebhookEvent.objects.none()
        return WebhookEvent.objects.select_related("payment", "payment__invoice")


@extend_schema(tags=["ops"])
class OpsAccessRequestViewSet(StaffOnly, viewsets.ReadOnlyModelViewSet):
    """Applications from numbers the bot refused because they are not on the product.

    The queue an operator works to decide who to provision next. Read-only here:
    approving one means creating an account and a team, which is
    :class:`ProvisionAccountView`, and doing it by pressing a button on a list
    row would hide the company name the operator has to type anyway.
    """

    serializer_class = OpsAccessRequestSerializer
    filterset_fields = ["status"]
    search_fields = ["phone", "company_name", "first_name", "last_name", "email"]
    ordering_fields = ["created_at", "reviewed_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return AccessRequest.objects.none()
        return AccessRequest.objects.all()

    @extend_schema(
        request=ApproveAccessRequestSerializer,
        responses={200: OpsAccessRequestSerializer},
        description=(
            "Put the applicant on the product: create their account and team, then "
            "mark the request approved. The company and name may be corrected first; "
            "the phone is the one Telegram proved."
        ),
    )
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        application = self.get_object()
        if application.status != AccessRequest.Status.PENDING:
            return Response(_already_reviewed(application), status=status.HTTP_400_BAD_REQUEST)

        serializer = ApproveAccessRequestSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            user, team, created = services.provision_account(
                phone=application.phone,
                company_name=data.get("company_name") or application.company_name,
                first_name=data.get("first_name") or application.first_name,
                last_name=data.get("last_name") or application.last_name,
                description=data.get("description", ""),
                actor=request.user,
            )
        except services.ProvisionError as exc:
            return _error(exc)

        application.approve()
        return Response(
            {
                **OpsAccessRequestSerializer(application).data,
                "provisioned": ProvisionedAccountSerializer(
                    {
                        "user": user,
                        "team": {"id": team.id, "name": team.name},
                        "user_created": created,
                    }
                ).data,
            }
        )

    @extend_schema(
        request=None,
        responses={200: OpsAccessRequestSerializer},
        description="Mark an application rejected. It leaves the pending queue.",
    )
    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        application = self.get_object()
        if application.status != AccessRequest.Status.PENDING:
            return Response(_already_reviewed(application), status=status.HTTP_400_BAD_REQUEST)

        application.reject()
        return Response(OpsAccessRequestSerializer(application).data)


@extend_schema(tags=["ops"])
class OpsTeamViewSet(StaffOnly, viewsets.ReadOnlyModelViewSet):
    """Every team on the deployment.

    Read-only, and mostly here so the console can name one: putting an account
    on a crew from the user screen needs a list to pick from, and a team with
    no licence yet never appears on the subscriptions screen.
    """

    serializer_class = OpsTeamSerializer
    filterset_fields = ["is_active"]
    search_fields = ["name", "memberships__user__phone"]
    ordering_fields = ["created_at", "name"]
    ordering = ["name"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Team.objects.none()
        return (
            Team.objects.annotate(member_count=Count("memberships", distinct=True))
            # The leader's phone is a query per row without this.
            .prefetch_related(
                Prefetch(
                    "memberships",
                    queryset=Membership.objects.filter(role="leader").select_related("user"),
                    to_attr="_leader_rows",
                )
            )
            # A search across memberships joins rows; without this one team
            # comes back once per matching member.
            .distinct()
        )


@extend_schema(tags=["ops"])
class OpsUserViewSet(
    StaffOnly,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Every account on the deployment, customer and staff alike.

    An operator may correct a name or email, switch an account off when a
    customer leaves, add one by hand, and move it between teams — join an
    existing crew, start one the account leads, or come off one. They may not
    change a phone — it is the account's identity — nor grant staff: handing
    out the console stays in the Django admin, where it is recorded, rather
    than becoming a button here.
    """

    serializer_class = OpsUserSerializer
    filterset_fields = ["is_staff", "is_active"]
    search_fields = ["phone", "first_name", "last_name", "telegram_username", "email"]
    ordering_fields = ["date_joined", "phone"]
    ordering = ["-date_joined"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return User.objects.none()
        # The teams column is a query per row without this.
        return User.objects.prefetch_related("memberships__team")

    def get_serializer_class(self):
        if self.request.method == "PATCH":
            return OpsUserUpdateSerializer
        return OpsUserSerializer

    @extend_schema(
        request=OpsUserCreateSerializer,
        responses={201: OpsUserSerializer},
        description=(
            "Add an account by hand. It arrives with no team and no password: "
            "the team a person works for is decided elsewhere, and the login is "
            "Telegram, which the account can use as soon as its owner confirms "
            "the number."
        ),
    )
    def create(self, request, *args, **kwargs):
        serializer = OpsUserCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            user = services.create_user_account(actor=request.user, **serializer.validated_data)
        except services.ProvisionError as exc:
            return _error(exc)

        logger.info("Account %s created by hand by %s", user.pk, request.user.pk)
        return Response(OpsUserSerializer(user).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        user = self.get_object()
        # An operator switching themselves off would lock the door behind them,
        # and on a one-operator deployment there is nobody left to undo it.
        if user == request.user and request.data.get("is_active") in (
            False,
            "false",
            "False",
            0,
            "0",
        ):
            return Response(
                {
                    "error": {
                        "code": "cannot_deactivate_self",
                        "message": "You cannot deactivate your own account.",
                        "details": {},
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        super().update(request, *args, **kwargs)
        # Answer with the read serializer, teams and all, so a caller that
        # wanted the whole record gets it rather than the four fields it sent.
        return Response(OpsUserSerializer(user).data)

    @extend_schema(
        request=OpsUserTeamSerializer,
        responses={201: OpsMembershipSerializer},
        description=(
            "Put this account on a team. Send `team_id` to join a team that "
            "already exists, as a member, or `team_name` to create a new team "
            "the account leads. The paywall does not apply — an operator may "
            "correct a lapsed customer's crew — but a paid seat quota does."
        ),
    )
    def link_team(self, request, pk=None):
        user = self.get_object()

        serializer = OpsUserTeamSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            if data.get("team_name"):
                team = services.create_team_for_user(
                    user=user,
                    name=data["team_name"],
                    description=data.get("description", ""),
                    actor=request.user,
                )
                membership = team.memberships.get(user=user)
            else:
                team = Team.objects.filter(pk=data["team_id"]).first()
                if team is None:
                    return Response(
                        {"error": {"code": "not_found", "message": "No such team.", "details": {}}},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                membership = services.attach_to_team(
                    user=user, team=team, role=data["role"], actor=request.user
                )
        except services.ProvisionError as exc:
            return _error(exc)

        return Response(OpsMembershipSerializer(membership).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        responses={204: OpenApiResponse(description="Removed from the team.")},
        description=(
            "Take this account off a team. The team's leader cannot be removed: "
            "transfer leadership first, or the team is left with nobody able to "
            "administer it."
        ),
    )
    def unlink_team(self, request, pk=None, team_id=None):
        user = self.get_object()

        team = Team.objects.filter(pk=team_id).first()
        if team is None:
            return Response(
                {"error": {"code": "not_found", "message": "No such team.", "details": {}}},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            services.detach_from_team(user=user, team=team, actor=request.user)
        except services.ProvisionError as exc:
            return _error(exc)

        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["ops"])
class ProvisionAccountView(StaffOnly, APIView):
    """Put a customer on the product: an account, a team, and a leader.

    This is the only way in. Confirming a phone number in Telegram does not
    create an account — the bot refuses a number nobody has provisioned — so
    the product cannot be signed up for, only sold. That is the whole reason
    this endpoint exists rather than a public registration form.

    Two cases are both ordinary and both handled here:

    - a number with no account at all: the account and the team are created
      together, and the person is that team's leader
    - a number that already has an account because somebody's leader invited
      them onto a crew, and who is now being set up with a company of their
      own: the existing account keeps its history and gains a second team

    A number that already leads a team is refused. Two companies behind one
    login is a support call nobody wants, and the operator almost certainly
    meant a different number.
    """

    @extend_schema(
        request=ProvisionAccountSerializer,
        responses={201: ProvisionedAccountSerializer},
        description="Create a customer's account and their team, with them as its leader.",
    )
    def post(self, request):
        serializer = ProvisionAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            user, team, created = services.provision_account(
                phone=data["phone"],
                company_name=data["company_name"],
                first_name=data.get("first_name", ""),
                last_name=data.get("last_name", ""),
                description=data.get("description", ""),
                actor=request.user,
            )
        except services.ProvisionError as exc:
            return _error(exc)

        return Response(
            ProvisionedAccountSerializer(
                {"user": user, "team": {"id": team.id, "name": team.name}, "user_created": created}
            ).data,
            status=status.HTTP_201_CREATED,
        )
