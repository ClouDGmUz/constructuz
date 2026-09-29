"""Report routes, mounted under ``/api/v1/teams/<team_pk>/reports/``."""

from django.urls import path

from .views import (
    CollectionsView,
    PayablesReportView,
    ProcurementView,
    ReceivablesView,
    SalesReportView,
)

app_name = "reports"

urlpatterns = [
    path("receivables/", ReceivablesView.as_view(), name="receivables"),
    path("collections/", CollectionsView.as_view(), name="collections"),
    path("sales/", SalesReportView.as_view(), name="sales"),
    path("payables/", PayablesReportView.as_view(), name="payables"),
    path("procurement/", ProcurementView.as_view(), name="procurement"),
]
