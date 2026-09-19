"""CRM routes, mounted under ``/api/v1/teams/<team_pk>/clients/``.

Written out rather than using a nested router, matching apps/teams/urls.py: one
fewer dependency, and the shape of the tree is readable in one screen.
"""

from django.urls import path

from .ledger_views import (
    ClientBalanceView,
    ClientStatementView,
    LedgerViewSet,
    PaymentScheduleViewSet,
    ScheduledPaymentViewSet,
)
from .views import ClientContactViewSet, ClientNoteViewSet, ClientViewSet

app_name = "crm"

client_list = ClientViewSet.as_view({"get": "list", "post": "create"})
client_detail = ClientViewSet.as_view(
    {"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}
)
client_restore = ClientViewSet.as_view({"post": "restore"})
client_assign = ClientViewSet.as_view({"post": "assign"})
client_export = ClientViewSet.as_view({"get": "export"})
client_template = ClientViewSet.as_view({"get": "template"})
client_import = ClientViewSet.as_view({"post": "import_from_workbook"})

contact_list = ClientContactViewSet.as_view({"get": "list", "post": "create"})
contact_detail = ClientContactViewSet.as_view(
    {"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}
)
contact_primary = ClientContactViewSet.as_view({"post": "primary"})

note_list = ClientNoteViewSet.as_view({"get": "list", "post": "create"})
note_detail = ClientNoteViewSet.as_view({"get": "retrieve", "delete": "destroy"})

schedule_list = PaymentScheduleViewSet.as_view({"get": "list", "post": "create"})
schedule_detail = PaymentScheduleViewSet.as_view(
    {"get": "retrieve", "put": "update", "patch": "update", "delete": "destroy"}
)
schedule_generate = PaymentScheduleViewSet.as_view({"post": "generate"})
schedule_progress = PaymentScheduleViewSet.as_view({"get": "progress"})

installment_list = ScheduledPaymentViewSet.as_view({"get": "list", "post": "create"})
installment_detail = ScheduledPaymentViewSet.as_view(
    {"get": "retrieve", "put": "update", "patch": "update", "delete": "destroy"}
)
installment_post = ScheduledPaymentViewSet.as_view({"post": "post_to_ledger"})

ledger_list = LedgerViewSet.as_view({"get": "list", "post": "create"})
ledger_detail = LedgerViewSet.as_view({"get": "retrieve"})
ledger_reverse = LedgerViewSet.as_view({"post": "reverse"})

urlpatterns = [
    path("", client_list, name="client-list"),
    path("export/", client_export, name="client-export"),
    path("template/", client_template, name="client-template"),
    path("import/", client_import, name="client-import"),
    path("<uuid:pk>/", client_detail, name="client-detail"),
    path("<uuid:pk>/restore/", client_restore, name="client-restore"),
    path("<uuid:pk>/assign/", client_assign, name="client-assign"),
    path("<uuid:client_pk>/contacts/", contact_list, name="contact-list"),
    path("<uuid:client_pk>/contacts/<uuid:pk>/", contact_detail, name="contact-detail"),
    path(
        "<uuid:client_pk>/contacts/<uuid:pk>/primary/",
        contact_primary,
        name="contact-primary",
    ),
    path("<uuid:client_pk>/notes/", note_list, name="note-list"),
    path("<uuid:client_pk>/notes/<uuid:pk>/", note_detail, name="note-detail"),
    # --- money ------------------------------------------------------------
    path("<uuid:client_pk>/schedules/", schedule_list, name="schedule-list"),
    path("<uuid:client_pk>/schedules/<uuid:pk>/", schedule_detail, name="schedule-detail"),
    path(
        "<uuid:client_pk>/schedules/<uuid:pk>/generate/",
        schedule_generate,
        name="schedule-generate",
    ),
    path(
        "<uuid:client_pk>/schedules/<uuid:pk>/progress/",
        schedule_progress,
        name="schedule-progress",
    ),
    path(
        "<uuid:client_pk>/schedules/<uuid:schedule_pk>/installments/",
        installment_list,
        name="installment-list",
    ),
    path(
        "<uuid:client_pk>/schedules/<uuid:schedule_pk>/installments/<uuid:pk>/",
        installment_detail,
        name="installment-detail",
    ),
    path(
        "<uuid:client_pk>/schedules/<uuid:schedule_pk>/installments/<uuid:pk>/post/",
        installment_post,
        name="installment-post",
    ),
    path("<uuid:client_pk>/ledger/", ledger_list, name="ledger-list"),
    path("<uuid:client_pk>/ledger/<uuid:pk>/", ledger_detail, name="ledger-detail"),
    path("<uuid:client_pk>/ledger/<uuid:pk>/reverse/", ledger_reverse, name="ledger-reverse"),
    path("<uuid:client_pk>/balance/", ClientBalanceView.as_view(), name="client-balance"),
    path("<uuid:client_pk>/statement/", ClientStatementView.as_view(), name="client-statement"),
]
