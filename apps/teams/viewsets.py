"""The base every team-scoped viewset is built on.

Lives here rather than in the app that first needed it, because the rule it
encodes belongs to teams: a row is reachable only through a team the caller is
on, the team comes from the URL, and the capability table decides the rest.
The CRM was the first caller; the cashbox is the second, and the third should
not have to copy thirty lines to get the same guarantees.
"""

from __future__ import annotations

from django.shortcuts import get_object_or_404
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated

from apps.billing.permissions import HasActiveSubscription

from .models import Team
from .permissions import HasTeamCapability, IsTeamMember


class TeamScopedViewSet(viewsets.ModelViewSet):
    """A viewset whose every row belongs to one team the caller is on.

    The team is resolved from the URL against the caller's memberships and then
    put through the same object permissions as any other object, which is what
    makes the capability check and the paywall apply to list and create — the
    two actions DRF has no object for.

    A team the caller does not belong to is a 404 rather than a 403: its
    existence is not disclosed.
    """

    permission_classes = [
        IsAuthenticated,
        IsTeamMember,
        HasTeamCapability,
        HasActiveSubscription,
    ]

    #: Capability each verb needs. Custom actions set ``required_capability``.
    capability_map: dict[str, str] = {}

    def get_team(self) -> Team:
        team = getattr(self, "_team", None)
        if team is None:
            team = get_object_or_404(
                Team.objects.filter(memberships__user=self.request.user).distinct(),
                pk=self.kwargs["team_pk"],
            )
            self._team = team

        if not getattr(self, "required_capability", None):
            self.required_capability = self.capability_map.get(self.request.method)
        self.check_object_permissions(self.request, team)
        return team

    #: Actions whose queryset the filter backends narrow.
    filter_actions = frozenset({"list"})

    def filter_queryset(self, queryset):
        """Apply the filter backends to listings only.

        DRF runs ``filter_queryset`` inside ``get_object`` as well, which would
        mean the list's own defaults decide what a detail URL can find — an
        archived row would 404 on the endpoint that exists to bring it back.
        Filters shape a list; they have no business narrowing a lookup by id.
        An action that exports a list opts back in through ``filter_actions``.
        """
        if self.action not in self.filter_actions:
            return queryset
        return super().filter_queryset(queryset)
