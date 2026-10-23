"""The vendor hub's door into this deployment: ``/api/v1/vendor/...``.

Not a user-facing API. There is no session or JWT here: every request must
carry the hub's HMAC signature (:mod:`.signing`), checked before anything is
read. Excluded from the OpenAPI schema so the generated client never grows a
method nobody but the hub may call.
"""

from __future__ import annotations

import json

from django.conf import settings
from django.db.models import Count, Max, Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import Subscription
from apps.teams.models import Invite, Membership, Team
from apps.teams.roles import Role

from .models import TeamLicence
from .services import LicenceRejected, store_licence
from .signing import request_is_signed

PREFIX = "/api/v1/vendor"


class HubSignedView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes: list = []

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        path = request.path[request.path.find(PREFIX) + len(PREFIX) :].rstrip("/") or "/"
        if not request_is_signed(request.headers, request.method, path, request.body):
            self.permission_denied(request, message="Not signed by the vendor hub.")


@extend_schema(exclude=True)
class StatusView(HubSignedView):
    """Every team, for the hub to mirror and bill.

    ``local_subscription`` is the old in-product billing's view of the team. The
    hub reads it once to import existing customers; it is dropped from the
    payload once local billing is gone.
    """

    def get(self, request):
        leaders = dict(
            Membership.objects.filter(role=Role.LEADER).values_list("team_id", "user__phone")
        )
        subscriptions = {s.team_id: s for s in Subscription.objects.select_related("plan")}
        serials = dict(TeamLicence.objects.values_list("team_id", "serial"))
        teams = Team.objects.annotate(
            users=Count("memberships", distinct=True),
            pending=Count(
                "invites", filter=Q(invites__status=Invite.Status.PENDING), distinct=True
            ),
            last_activity_at=Max("memberships__joined_at"),
        ).order_by("created_at")

        tenants = []
        for team in teams:
            subscription = subscriptions.get(team.pk)
            tenants.append(
                {
                    "id": str(team.pk),
                    "name": team.name,
                    "created_at": team.created_at.isoformat(),
                    "users": team.users,
                    "pending_invites": team.pending,
                    "owner_phone": (leaders.get(team.pk) or "").lstrip("+"),
                    "last_activity_at": (
                        team.last_activity_at.isoformat() if team.last_activity_at else None
                    ),
                    "active": team.is_active,
                    "licence_serial": serials.get(team.pk),
                    "local_subscription": _local(subscription),
                }
            )
        return Response(
            {
                "product": "constructuz",
                "version": settings.APP_VERSION,
                "time": timezone.now().isoformat(),
                "billing_source": settings.BILLING_SOURCE,
                "tenants": tenants,
            }
        )


def _local(subscription):
    if subscription is None:
        return None
    return {
        "plan": subscription.plan.code,
        "status": subscription.status,
        "seats": subscription.seats,
        "paid_until": (
            subscription.effective_end.isoformat() if subscription.effective_end else None
        ),
    }


@extend_schema(exclude=True)
class LicenceView(HubSignedView):
    def put(self, request, team_pk):
        try:
            token = json.loads(request.body or b"{}").get("token")
        except ValueError:
            token = None
        if not isinstance(token, str):
            return Response({"error": "invalid_input"}, status=400)
        try:
            licence = store_licence(team_pk, token)
        except LicenceRejected as exc:
            return Response({"error": exc.code}, status=exc.status)
        return Response({"serial": licence.serial})
