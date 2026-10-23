"""Versioned API routes (mounted at /api/v1/)."""

from django.urls import include, path

from apps.crm.me_views import MyCalendarView, MyClientsView
from apps.teams.views import MyMembershipsView

urlpatterns = [
    path("", include("apps.core.urls")),
    path("auth/", include("apps.users.urls")),
    path("onboarding/", include("apps.onboarding.urls")),
    path("telegram/", include("apps.telegram.urls")),
    path("sms/", include("apps.sms.urls")),
    path("teams/", include("apps.teams.urls")),
    # A team's own SMS connections. Sits with the other team-scoped trees.
    path("teams/<uuid:team_pk>/sms/", include("apps.sms.team_urls")),
    # A team's own Telegram bot: connect it, send through it, read the log.
    path("teams/<uuid:team_pk>/telegram/", include("apps.telegram.team_urls")),
    # Nested under a team on purpose: a client has no meaning outside the team
    # that owns it, and the team id in the path is what every query scopes to.
    path("teams/<uuid:team_pk>/clients/", include("apps.crm.urls")),
    # A team's reminder policy and log. Not client-scoped: settings are per team,
    # and the log and manual send address a client or an instalment inside it.
    path("teams/<uuid:team_pk>/reminders/", include("apps.crm.reminder_urls")),
    # The team's own money: what is in the drawer, the bank and the card. Not
    # client-scoped — a box holds cash from every client and pays out to none.
    path("teams/<uuid:team_pk>/cashboxes/", include("apps.cashbox.urls")),
    # The team's price list: what it sells and for how much. Not client-scoped
    # — one catalogue is quoted to every client.
    path("teams/<uuid:team_pk>/products/", include("apps.products.urls")),
    # Who the team buys from. A directory, not a book: no amounts live here.
    path("teams/<uuid:team_pk>/suppliers/", include("apps.suppliers.urls")),
    # Where the team keeps what it bought, and how much is there.
    path("teams/<uuid:team_pk>/warehouses/", include("apps.warehouse.urls")),
    # What the team builds and sells: sites, buildings, homes, and contracts.
    path("teams/<uuid:team_pk>/estate/", include("apps.estate.urls")),
    # Team-wide reports across the books: receivables, collections, sales,
    # payables and procurement.
    path("teams/<uuid:team_pk>/reports/", include("apps.reports.urls")),
    path("billing/", include("apps.billing.urls")),
    path("ops/", include("apps.ops.urls")),
    # The vendor hub's signed calls (status, licence delivery). Not for clients.
    path("vendor/", include("apps.vendor.urls")),
    path("me/teams/", MyMembershipsView.as_view(), name="my-teams"),
    # The dashboard's two reads. Cross-team on purpose: see apps/crm/me_views.py.
    path("me/clients/", MyClientsView.as_view(), name="my-clients"),
    path("me/calendar/", MyCalendarView.as_view(), name="my-calendar"),
]
