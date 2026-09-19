"""Team routes.

Written out rather than using a nested router, to avoid a dependency for four
nested paths and to keep the capability each verb needs visible next to it.
"""

from django.urls import path

from .views import TeamInviteViewSet, TeamMemberViewSet, TeamViewSet

app_name = "teams"

# No POST: a team is not something a customer creates. One arrives with the
# account, from POST /ops/accounts/, and the person it arrives with leads it.
team_list = TeamViewSet.as_view({"get": "list"})
team_detail = TeamViewSet.as_view(
    {"get": "retrieve", "patch": "partial_update", "put": "update", "delete": "destroy"}
)
team_transfer = TeamViewSet.as_view({"post": "transfer"})

member_list = TeamMemberViewSet.as_view({"get": "list", "post": "create"})
member_detail = TeamMemberViewSet.as_view({"patch": "partial_update", "delete": "destroy"})

invite_list = TeamInviteViewSet.as_view({"get": "list"})
invite_detail = TeamInviteViewSet.as_view({"delete": "destroy"})

urlpatterns = [
    path("", team_list, name="team-list"),
    path("<uuid:pk>/", team_detail, name="team-detail"),
    path("<uuid:pk>/transfer/", team_transfer, name="team-transfer"),
    path("<uuid:team_pk>/members/", member_list, name="member-list"),
    path("<uuid:team_pk>/members/<uuid:pk>/", member_detail, name="member-detail"),
    path("<uuid:team_pk>/invites/", invite_list, name="invite-list"),
    path("<uuid:team_pk>/invites/<uuid:pk>/", invite_detail, name="invite-detail"),
]
