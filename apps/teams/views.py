"""Team endpoints.

Every list is scoped to the caller's own memberships, so a team the caller does
not belong to is a 404 rather than a 403 — its existence is not disclosed.
Capability checks then decide what they may do inside it.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Count, Prefetch
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.permissions import HasActiveSubscription
from apps.billing.services import BillingError

from .models import Invite, Membership, Team
from .permissions import HasTeamCapability, IsTeamMember
from .roles import (
    INVITE_REVOKE,
    INVITE_VIEW,
    MEMBER_ADD,
    MEMBER_REMOVE,
    MEMBER_SET_ROLE,
    MEMBER_VIEW,
    TEAM_DELETE,
    TEAM_EDIT,
    TEAM_TRANSFER,
    TEAM_VIEW,
)
from .serializers import (
    AddMemberResultSerializer,
    AddMemberSerializer,
    InviteSerializer,
    MembershipSerializer,
    SetRoleSerializer,
    TeamSerializer,
    TeamWriteSerializer,
    TransferLeadershipSerializer,
)
from .services import (
    TeamError,
    add_member_by_phone,
    create_team,
    remove_member,
    revoke_invite,
    set_member_role,
    transfer_leadership,
)

User = get_user_model()


def _error(exc: TeamError, http_status: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


def _billing_error(exc: BillingError) -> Response:
    """Answer a billing refusal with the status it asks for — usually 402.

    402 rather than 403 on purpose: 403 tells a client that the person is wrong
    for the job, which paying will never fix, while 402 names a problem the
    team leader can actually go and solve.
    """
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=exc.http_status,
    )


@extend_schema(tags=["teams"])
class TeamViewSet(viewsets.ModelViewSet):
    """Teams the caller belongs to."""

    permission_classes = [
        IsAuthenticated,
        IsTeamMember,
        HasTeamCapability,
        HasActiveSubscription,
    ]
    serializer_class = TeamSerializer

    # DELETE is left outside the wall on purpose. Walling the exit is how a
    # lapsed customer ends up unable to wind their own team down, which is a
    # worse outcome than letting them go. POST is the transfer action.
    paywall_methods = frozenset({"POST", "PUT", "PATCH"})

    capability_map = {
        "GET": TEAM_VIEW,
        "PUT": TEAM_EDIT,
        "PATCH": TEAM_EDIT,
        "DELETE": TEAM_DELETE,
    }

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Team.objects.none()
        return (
            Team.objects.filter(memberships__user=self.request.user)
            .annotate(member_count=Count("memberships", distinct=True))
            .prefetch_related(
                Prefetch(
                    "memberships",
                    queryset=Membership.objects.select_related("user"),
                )
            )
            .distinct()
            # Django drops Meta.ordering on aggregate queries, which leaves the
            # paginator free to return rows in a different order per page.
            .order_by("name")
        )

    def get_serializer_class(self):
        if self.action in {"create", "update", "partial_update"}:
            return TeamWriteSerializer
        return TeamSerializer

    def create(self, request, *args, **kwargs):
        serializer = TeamWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        team = create_team(created_by=request.user, **serializer.validated_data)
        return Response(
            TeamSerializer(team, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )

    def update(self, request, *args, **kwargs):
        team = self.get_object()
        serializer = TeamWriteSerializer(team, data=request.data, partial=kwargs.get("partial", False))
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(TeamSerializer(team, context=self.get_serializer_context()).data)

    @extend_schema(
        request=TransferLeadershipSerializer,
        responses={200: MembershipSerializer},
        description="Hand leadership to another member. The outgoing leader becomes a member.",
    )
    @action(detail=True, methods=["post"], url_path="transfer")
    def transfer(self, request, pk=None):
        self.required_capability = TEAM_TRANSFER
        team = self.get_object()

        serializer = TransferLeadershipSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        target = User.objects.filter(pk=serializer.validated_data["user_id"]).first()
        if target is None:
            return Response(
                {"error": {"code": "not_found", "message": "No such user.", "details": {}}},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            membership = transfer_leadership(team=team, to_user=target, actor=request.user)
        except TeamError as exc:
            return _error(exc)
        return Response(MembershipSerializer(membership).data)


@extend_schema(tags=["teams"])
class TeamMemberViewSet(viewsets.ViewSet):
    """Membership of one team."""

    permission_classes = [
        IsAuthenticated,
        IsTeamMember,
        HasTeamCapability,
        HasActiveSubscription,
    ]

    # Only adding is walled. Removing someone or changing their role costs the
    # customer nothing and reduces what they are using, so a lapsed team is
    # still allowed to do both.
    paywall_methods = frozenset({"POST"})

    def _team(self, team_pk) -> Team:
        return get_object_or_404(
            Team.objects.filter(memberships__user=self.request.user).distinct(), pk=team_pk
        )

    def _authorised_team(self, team_pk, capability) -> Team:
        self.required_capability = capability
        team = self._team(team_pk)
        self.check_object_permissions(self.request, team)
        return team

    @extend_schema(responses={200: MembershipSerializer(many=True)})
    def list(self, request, team_pk=None):
        team = self._authorised_team(team_pk, MEMBER_VIEW)
        memberships = team.memberships.select_related("user").all()
        return Response(MembershipSerializer(memberships, many=True).data)

    @extend_schema(
        request=AddMemberSerializer,
        responses={
            201: AddMemberResultSerializer,
            202: OpenApiResponse(
                response=AddMemberResultSerializer,
                description="No account yet; a pending invite was stored.",
            ),
            402: OpenApiResponse(
                description="The team has no seat free, or its licence has lapsed.",
            ),
        },
        description=(
            "Add someone by phone number. A number that already has an account "
            "joins immediately; anything else becomes a pending invite that is "
            "accepted automatically on that person's first Telegram sign-in."
        ),
    )
    def create(self, request, team_pk=None):
        team = self._authorised_team(team_pk, MEMBER_ADD)

        serializer = AddMemberSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            outcome = add_member_by_phone(
                team=team,
                phone=serializer.validated_data["phone"],
                role=serializer.validated_data["role"],
                actor=request.user,
            )
        except BillingError as exc:
            # No seat left, or the licence has lapsed. 402, with the reason.
            return _billing_error(exc)
        except TeamError as exc:
            return _error(exc, status.HTTP_409_CONFLICT)

        if "membership" in outcome:
            return Response(
                {
                    "result": "added",
                    "membership": MembershipSerializer(outcome["membership"]).data,
                },
                status=status.HTTP_201_CREATED,
            )
        return Response(
            {"result": "invited", "invite": InviteSerializer(outcome["invite"]).data},
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(request=SetRoleSerializer, responses={200: MembershipSerializer})
    def partial_update(self, request, pk=None, team_pk=None):
        team = self._authorised_team(team_pk, MEMBER_SET_ROLE)

        serializer = SetRoleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        target = get_object_or_404(User, pk=pk)
        try:
            membership = set_member_role(
                team=team, user=target, role=serializer.validated_data["role"], actor=request.user
            )
        except TeamError as exc:
            return _error(exc, status.HTTP_409_CONFLICT)
        return Response(MembershipSerializer(membership).data)

    @extend_schema(responses={204: OpenApiResponse(description="Removed.")})
    def destroy(self, request, pk=None, team_pk=None):
        team = self._authorised_team(team_pk, MEMBER_REMOVE)
        target = get_object_or_404(User, pk=pk)
        try:
            remove_member(team=team, user=target, actor=request.user)
        except TeamError as exc:
            return _error(exc, status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["teams"])
class TeamInviteViewSet(viewsets.ViewSet):
    """Invites waiting on a phone number that has not signed in yet.

    Not behind the paywall: the only write here is revoking, which frees a
    reserved seat. Blocking it would mean a team that ran out of seats could
    not clear the invites holding them.
    """

    permission_classes = [IsAuthenticated, IsTeamMember, HasTeamCapability]

    def _authorised_team(self, team_pk, capability) -> Team:
        self.required_capability = capability
        team = get_object_or_404(
            Team.objects.filter(memberships__user=self.request.user).distinct(), pk=team_pk
        )
        self.check_object_permissions(self.request, team)
        return team

    @extend_schema(responses={200: InviteSerializer(many=True)})
    def list(self, request, team_pk=None):
        team = self._authorised_team(team_pk, INVITE_VIEW)
        invites = team.invites.filter(status=Invite.Status.PENDING)
        return Response(InviteSerializer(invites, many=True).data)

    @extend_schema(responses={204: OpenApiResponse(description="Invite revoked.")})
    def destroy(self, request, pk=None, team_pk=None):
        team = self._authorised_team(team_pk, INVITE_REVOKE)
        invite = get_object_or_404(Invite, pk=pk, team=team)
        try:
            revoke_invite(invite=invite)
        except TeamError as exc:
            return _error(exc, status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["teams"], responses={200: MembershipSerializer(many=True)})
class MyMembershipsView(APIView):
    """Every team the caller is on, with their role in each."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        memberships = (
            Membership.objects.filter(user=request.user)
            .select_related("team", "user")
            .order_by("team__name")
        )
        data = [
            {
                **MembershipSerializer(m).data,
                "team": {"id": str(m.team.id), "name": m.team.name},
            }
            for m in memberships
        ]
        return Response(data)
