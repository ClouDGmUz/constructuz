"""Cashbox routes, mounted under ``/api/v1/teams/<team_pk>/cashboxes/``.

Written out rather than using a nested router, matching apps/crm/urls.py: one
fewer dependency, and the shape of the tree is readable in one screen.

The team-wide names come first and the box id last, so ``summary/`` and
``reasons/`` are never read as the id of a box.
"""

from django.urls import path

from .views import (
    CashboxEntryViewSet,
    CashboxReasonViewSet,
    CashboxViewSet,
    CashReasonReportView,
    CashSeriesView,
    CashSummaryView,
)

app_name = "cashbox"

cashbox_list = CashboxViewSet.as_view({"get": "list", "post": "create"})
cashbox_detail = CashboxViewSet.as_view(
    {"get": "retrieve", "put": "update", "patch": "update", "delete": "destroy"}
)
cashbox_reopen = CashboxViewSet.as_view({"post": "reopen"})
cashbox_statement = CashboxViewSet.as_view({"get": "statement"})

reason_list = CashboxReasonViewSet.as_view({"get": "list", "post": "create"})
reason_detail = CashboxReasonViewSet.as_view({"patch": "partial_update"})

entry_list = CashboxEntryViewSet.as_view({"get": "list", "post": "create"})
entry_detail = CashboxEntryViewSet.as_view({"get": "retrieve"})
entry_reverse = CashboxEntryViewSet.as_view({"post": "reverse"})
entry_bank_payment = CashboxEntryViewSet.as_view({"post": "bank_payment"})

urlpatterns = [
    # The team-wide reads come first, so `summary/` is never read as a box id.
    path("summary/", CashSummaryView.as_view(), name="summary"),
    path("reasons/", reason_list, name="reasons"),
    path("reasons/<uuid:pk>/", reason_detail, name="reason-detail"),
    path("report/series/", CashSeriesView.as_view(), name="report-series"),
    path("report/", CashReasonReportView.as_view(), name="report"),
    path("", cashbox_list, name="cashbox-list"),
    path("<uuid:pk>/", cashbox_detail, name="cashbox-detail"),
    path("<uuid:pk>/reopen/", cashbox_reopen, name="cashbox-reopen"),
    path("<uuid:pk>/statement/", cashbox_statement, name="cashbox-statement"),
    path("<uuid:cashbox_pk>/entries/", entry_list, name="entry-list"),
    path(
        "<uuid:cashbox_pk>/entries/bank-payment/",
        entry_bank_payment,
        name="entry-bank-payment",
    ),
    path("<uuid:cashbox_pk>/entries/<uuid:pk>/", entry_detail, name="entry-detail"),
    path(
        "<uuid:cashbox_pk>/entries/<uuid:pk>/reverse/",
        entry_reverse,
        name="entry-reverse",
    ),
]
