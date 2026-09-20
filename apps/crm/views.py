"""Client endpoints.

Everything here is nested under one team — ``/teams/<team_pk>/clients/`` — and
every queryset starts from the caller's own memberships, so a team the caller
does not belong to is a 404 rather than a 403: its existence is not disclosed.
Capability checks then decide what they may do inside it.

Three viewsets, one scoping rule, held in :class:`TeamScopedViewSet`.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Count, Max, Prefetch
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.billing.permissions import HasActiveSubscription
from apps.teams.models import Team
from apps.teams.permissions import HasTeamCapability, IsTeamMember
from apps.teams.roles import (
    CLIENT_ARCHIVE,
    CLIENT_ASSIGN,
    CLIENT_CREATE,
    CLIENT_EDIT,
    CLIENT_VIEW,
)

from .excel import (
    XLSX_CONTENT_TYPE,
    SpreadsheetError,
    client_template,
    import_clients,
    iter_client_export,
)
from .filters import ClientFilter
from .models import Client, ClientContact, ClientNote
from .serializers import (
    AssignOwnerSerializer,
    ClientContactSerializer,
    ClientImportResultSerializer,
    ClientImportSerializer,
    ClientNoteSerializer,
    ClientNoteWriteSerializer,
    ClientSerializer,
    ClientWriteSerializer,
)
from .services import (
    CrmError,
    add_contact,
    add_note,
    archive_client,
    assign_owner,
    create_client,
    restore_client,
    set_primary_contact,
    update_client,
    update_contact,
)

User = get_user_model()

#: A spreadsheet of clients is small; anything this size is a mistake or a
#: denial-of-service attempt, and is refused before it is read into memory.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


def _error(exc: CrmError, http_status: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}},
        status=http_status,
    )


class TeamScopedViewSet(viewsets.ModelViewSet):
    """A viewset whose every row belongs to one team the caller is on.

    The team is resolved from the URL against the caller's memberships and then
    put through the same object permissions as any other object, which is what
    makes the capability check and the paywall apply to list and create — the
    two actions DRF has no object for.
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
        archived client would 404 on the endpoint that exists to bring it back.
        Filters shape a list; they have no business narrowing a lookup by id.
        An action that exports a list opts back in through ``filter_actions``.
        """
        if self.action not in self.filter_actions:
            return queryset
        return super().filter_queryset(queryset)


@extend_schema(tags=["crm"])
class ClientViewSet(TeamScopedViewSet):
    """Clients of one team."""

    serializer_class = ClientSerializer
    filterset_class = ClientFilter
    search_fields = ["name", "phone", "email", "address_line", "external_ref", "tax_id"]
    ordering_fields = ["name", "created_at", "updated_at", "status"]
    ordering = ["name"]

    capability_map = {
        "GET": CLIENT_VIEW,
        "POST": CLIENT_CREATE,
        "PUT": CLIENT_EDIT,
        "PATCH": CLIENT_EDIT,
        "DELETE": CLIENT_ARCHIVE,
    }

    #: ``export`` returns a list, so it is narrowed by the same filters the list
    #: is: downloading "the Yunusobod leads I can see" is the point of it.
    filter_actions = frozenset({"list", "export"})

    # DELETE archives rather than destroys, and is left outside the wall along
    # with the reads: a lapsed team can still tidy and still read the list it
    # paid to build. Walling data a customer already owns is how an export
    # becomes impossible at exactly the moment it is wanted.
    paywall_methods = frozenset({"POST", "PUT", "PATCH"})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Client.objects.none()
        team = self.get_team()
        return (
            Client.objects.for_team(team)
            .with_related()
            .annotate(
                contact_count=Count("contacts", distinct=True),
                note_count=Count("notes", distinct=True),
                last_note_at=Max("notes__occurred_at"),
            )
            .prefetch_related(
                # Only the primary contact is serialized in a list, so only the
                # primary is fetched: one extra query for the whole page rather
                # than one per row. ``contact_count`` above is annotated, not
                # counted from this prefetch, so narrowing it costs nothing.
                Prefetch(
                    "contacts",
                    queryset=ClientContact.objects.filter(is_primary=True),
                )
            )
            # Django drops Meta.ordering on aggregate queries, which would let
            # the paginator return rows in a different order per page.
            .order_by("name")
        )

    def get_serializer_class(self):
        if self.action in {"create", "update", "partial_update"}:
            return ClientWriteSerializer
        return ClientSerializer

    def _read(self, client: Client) -> dict:
        """Serialize a single client the way the list does."""
        return ClientSerializer(client, context=self.get_serializer_context()).data

    def _owner(self, owner_id):
        """Resolve an ``owner_id`` to a user, or raise 404 for an unknown one."""
        if owner_id is None:
            return None
        return get_object_or_404(User, pk=owner_id)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description="Free text over name, phone, email, address and reference.",
            ),
        ],
        responses={200: ClientSerializer(many=True)},
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @extend_schema(request=ClientWriteSerializer, responses={201: ClientSerializer})
    def create(self, request, *args, **kwargs):
        team = self.get_team()
        serializer = ClientWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        owner_given = "owner_id" in data
        owner = self._owner(data.pop("owner_id", None))

        try:
            client = create_client(
                team=team,
                actor=request.user,
                **({"owner": owner} if owner_given else {}),
                **data,
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(client), status=status.HTTP_201_CREATED)

    @extend_schema(request=ClientWriteSerializer, responses={200: ClientSerializer})
    def update(self, request, *args, **kwargs):
        client = self.get_object()
        serializer = ClientWriteSerializer(
            client, data=request.data, partial=kwargs.get("partial", False)
        )
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        owner_given = "owner_id" in data
        owner = self._owner(data.pop("owner_id", None))

        try:
            client = update_client(
                client=client,
                actor=request.user,
                **({"owner": owner} if owner_given else {}),
                **data,
            )
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(client))

    @extend_schema(
        responses={204: OpenApiResponse(description="Archived, and restorable.")},
        description=(
            "Archive the client. Nothing is destroyed: the notes, contacts and "
            "history stay, and POST .../restore/ brings the client back."
        ),
    )
    def destroy(self, request, *args, **kwargs):
        client = self.get_object()
        try:
            archive_client(client=client, actor=request.user)
        except CrmError as exc:
            return _error(exc, status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: ClientSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None, team_pk=None):
        self.required_capability = CLIENT_ARCHIVE
        client = self.get_object()
        try:
            restore_client(client=client)
        except CrmError as exc:
            return _error(exc, status.HTTP_409_CONFLICT)
        return Response(self._read(client))

    @extend_schema(
        request=AssignOwnerSerializer,
        responses={200: ClientSerializer},
        description="Hand the relationship to a member of this team, or to nobody.",
    )
    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None, team_pk=None):
        self.required_capability = CLIENT_ASSIGN
        client = self.get_object()

        serializer = AssignOwnerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        owner = self._owner(serializer.validated_data["owner_id"])
        try:
            assign_owner(client=client, owner=owner, actor=request.user)
        except CrmError as exc:
            return _error(exc, _status_for(exc))
        return Response(self._read(client))

    # --- spreadsheets -----------------------------------------------------

    @extend_schema(
        responses={(200, XLSX_CONTENT_TYPE): bytes},
        description=(
            "The list as an .xlsx workbook. Takes the same filters, search and "
            "ordering as the list itself, so a download is exactly the page the "
            "caller was looking at. Reads are never behind the paywall.\n\n"
            "The workbook is streamed: rows are written as they are read, so a "
            "team with a very large list can download it without the server "
            "holding the whole file in memory."
        ),
    )
    @action(detail=False, methods=["get"])
    def export(self, request, team_pk=None):
        self.required_capability = CLIENT_VIEW
        team = self.get_team()
        # A lean queryset: an export needs the owner's phone and nothing else
        # the list view joins, and it is iterated in chunks so neither the rows
        # nor the workbook are held whole.
        clients = self.filter_queryset(
            Client.objects.for_team(team).with_related().order_by("name")
        )
        response = StreamingHttpResponse(
            iter_client_export(clients.iterator(chunk_size=1000)),
            content_type=XLSX_CONTENT_TYPE,
        )
        response["Content-Disposition"] = (
            f'attachment; filename="clients-{timezone.now():%Y-%m-%d}.xlsx"'
        )
        return response

    @extend_schema(
        responses={(200, XLSX_CONTENT_TYPE): bytes},
        parameters=[
            OpenApiParameter(
                "lang",
                str,
                description="Template language: `en` (default) or `uz`.",
            )
        ],
        description=(
            "A blank workbook for import: the header row, the columns in the "
            "order import expects, dropdowns for the choice fields, and the "
            "allowed values spelled out on their own sheet. `?lang=uz` writes "
            "the headings and labels in Uzbek; import reads either language."
        ),
    )
    @action(detail=False, methods=["get"])
    def template(self, request, team_pk=None):
        self.required_capability = CLIENT_VIEW
        self.get_team()
        # `?lang=uz` writes the headings, notes and dropdown labels in Uzbek.
        # Import accepts either language, so the choice is only cosmetic.
        lang = "uz" if str(request.query_params.get("lang", "")).lower().startswith("uz") else "en"
        return _workbook_response(client_template(lang), "clients-template.xlsx")

    @extend_schema(
        request=ClientImportSerializer,
        responses={200: ClientImportResultSerializer},
        parameters=[
            OpenApiParameter(
                "dry_run",
                bool,
                description=(
                    "Walk the file and report what would happen, then roll it "
                    "back. The preview is the same code path as the import."
                ),
            ),
        ],
        description=(
            "Create and update clients from an .xlsx workbook. Rows carrying an "
            "'External ref' that already exists on this team are updated; the "
            "rest are created. A bad row is reported by its line number and the "
            "rest of the file still lands. Send `dry_run` for a preview that "
            "commits nothing."
        ),
    )
    @action(detail=False, methods=["post"], url_path="import")
    def import_from_workbook(self, request, team_pk=None):
        self.required_capability = CLIENT_CREATE
        team = self.get_team()

        upload = request.FILES.get("file")
        if upload is None:
            return _error_response("file_required", 'Attach the workbook as a file named "file".')
        if upload.size > MAX_UPLOAD_BYTES:
            return _error_response(
                "file_too_large",
                f"That file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        dry_run = _truthy(request.query_params.get("dry_run")) or _truthy(
            request.data.get("dry_run")
        )

        try:
            result = import_clients(
                team=team, actor=request.user, content=upload.read(), dry_run=dry_run
            )
        except SpreadsheetError as exc:
            return _error_response("invalid_spreadsheet", str(exc))
        return Response(result)


def _workbook_response(content: bytes, filename: str) -> HttpResponse:
    response = HttpResponse(content, content_type=XLSX_CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _error_response(code: str, message: str, http_status: int = status.HTTP_400_BAD_REQUEST):
    return Response(
        {"error": {"code": code, "message": message, "details": {}}},
        status=http_status,
    )


def _truthy(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class ClientChildViewSet(TeamScopedViewSet):
    """Rows hanging off one client, scoped through it."""

    def get_client(self) -> Client:
        team = self.get_team()
        return get_object_or_404(Client.objects.for_team(team), pk=self.kwargs["client_pk"])


@extend_schema(tags=["crm"])
class ClientContactViewSet(ClientChildViewSet):
    """People to reach at one client."""

    serializer_class = ClientContactSerializer
    ordering_fields = ["name", "created_at"]
    filterset_fields = ["is_primary"]
    search_fields = ["name", "phone", "email", "position"]

    capability_map = {
        "GET": CLIENT_VIEW,
        "POST": CLIENT_EDIT,
        "PUT": CLIENT_EDIT,
        "PATCH": CLIENT_EDIT,
        "DELETE": CLIENT_EDIT,
    }
    paywall_methods = frozenset({"POST", "PUT", "PATCH"})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ClientContact.objects.none()
        return ClientContact.objects.filter(client=self.get_client())

    def create(self, request, *args, **kwargs):
        client = self.get_client()
        serializer = ClientContactSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        contact = add_contact(client=client, is_primary=data.pop("is_primary", False), **data)
        return Response(ClientContactSerializer(contact).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        contact = self.get_object()
        serializer = ClientContactSerializer(
            contact, data=request.data, partial=kwargs.get("partial", False)
        )
        serializer.is_valid(raise_exception=True)

        data = dict(serializer.validated_data)
        is_primary = data.pop("is_primary", ...)
        contact = update_contact(contact=contact, is_primary=is_primary, **data)
        return Response(ClientContactSerializer(contact).data)

    @extend_schema(request=None, responses={200: ClientContactSerializer})
    @action(detail=True, methods=["post"], url_path="primary")
    def primary(self, request, pk=None, client_pk=None, team_pk=None):
        self.required_capability = CLIENT_EDIT
        contact = self.get_object()
        set_primary_contact(contact=contact)
        return Response(ClientContactSerializer(contact).data)


@extend_schema(tags=["crm"])
class ClientNoteViewSet(ClientChildViewSet):
    """One client's history: calls, visits, messages, notes.

    Notes are written and read, never edited — a log that can be rewritten is
    not a log, and what this answers a year later (what was said, and when) is
    only worth anything if nobody can revise it. Deleting one is left to the
    leader, for the entry logged against the wrong client.
    """

    serializer_class = ClientNoteSerializer
    filterset_fields = ["kind"]
    ordering_fields = ["occurred_at", "created_at"]
    ordering = ["-occurred_at"]
    search_fields = ["body"]
    http_method_names = ["get", "post", "delete", "head", "options"]

    capability_map = {
        "GET": CLIENT_VIEW,
        "POST": CLIENT_EDIT,
        "DELETE": CLIENT_ARCHIVE,
    }
    paywall_methods = frozenset({"POST"})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ClientNote.objects.none()
        return (
            ClientNote.objects.filter(client=self.get_client())
            .select_related("author")
            .order_by("-occurred_at")
        )

    @extend_schema(request=ClientNoteWriteSerializer, responses={201: ClientNoteSerializer})
    def create(self, request, *args, **kwargs):
        client = self.get_client()
        serializer = ClientNoteWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            note = add_note(
                client=client,
                author=request.user,
                body=serializer.validated_data["body"],
                kind=serializer.validated_data["kind"],
                occurred_at=serializer.validated_data.get("occurred_at"),
            )
        except CrmError as exc:
            return _error(exc)
        return Response(ClientNoteSerializer(note).data, status=status.HTTP_201_CREATED)


def _status_for(exc: CrmError) -> int:
    """The HTTP answer a refusal deserves.

    A duplicate is a conflict with a row that already exists, and an assignment
    the caller's role does not allow is a 403 — telling them it was a bad
    request would send them off to fix a field that was never the problem.
    """
    if exc.code in {"duplicate_phone", "duplicate_reference", "already_archived"}:
        return status.HTTP_409_CONFLICT
    if exc.code == "assign_forbidden":
        return status.HTTP_403_FORBIDDEN
    return status.HTTP_400_BAD_REQUEST
