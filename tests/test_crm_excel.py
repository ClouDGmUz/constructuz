"""Clients as a spreadsheet: export, the blank template, and import."""

from io import BytesIO

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from apps.crm.excel import COLUMNS, FIELDS, HEADERS, HEADERS_UZ, XLSX_CONTENT_TYPE
from apps.crm.models import Client
from apps.crm.services import create_client
from apps.teams.roles import Role
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

ENFORCED = override_settings(BILLING_ENFORCED=True)


@pytest.fixture
def leader(db):
    return User.objects.create_user(phone=LEADER_PHONE, first_name="Lead")


@pytest.fixture
def member(db):
    return User.objects.create_user(phone=MEMBER_PHONE, first_name="Mem")


@pytest.fixture
def outsider(db):
    return User.objects.create_user(phone=OUTSIDER_PHONE, first_name="Out")


@pytest.fixture
def team(leader, member):
    team = create_team(name="Brigade 7", created_by=leader)
    add_member_by_phone(team=team, phone=MEMBER_PHONE, role=Role.MEMBER, actor=leader)
    return team


@pytest.fixture
def other_team(outsider):
    return create_team(name="Rivals", created_by=outsider)


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def export_url(team):
    return reverse("crm:client-export", kwargs={"team_pk": team.pk})


def import_url(team):
    return reverse("crm:client-import", kwargs={"team_pk": team.pk})


def template_url(team):
    return reverse("crm:client-template", kwargs={"team_pk": team.pk})


def workbook_bytes(rows) -> bytes:
    """A sheet shaped like the template, from ``{field: value}`` rows."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clients"
    sheet.append(list(HEADERS))
    for row in rows:
        sheet.append([row.get(column.field, "") for column in COLUMNS])
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def upload(content: bytes, name: str = "clients.xlsx") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, content, content_type=XLSX_CONTENT_TYPE)


def response_body(response) -> bytes:
    """The bytes of a response, streaming or not.

    An export is streamed so that a large list is never held whole; the test
    client hands that back as ``streaming_content``, which has to be joined.
    """
    if getattr(response, "streaming_content", None) is not None:
        return b"".join(response.streaming_content)
    return response.content


def workbook_of(response):
    return load_workbook(BytesIO(response_body(response)), data_only=True)


def rows_of(response) -> list[list]:
    sheet = workbook_of(response).active
    return [list(row) for row in sheet.iter_rows(values_only=True)]


# --- export -----------------------------------------------------------------


def test_export_is_a_workbook_of_the_list(api_client, team, leader, member):
    create_client(team=team, actor=leader, name="Alisher Qurilish", phone="+998911112233")
    create_client(
        team=team,
        actor=leader,
        name="Bek Qurilish",
        phone="+998911112244",
        external_ref="EXT-2",
        owner=member,
    )

    response = auth(api_client, leader).get(export_url(team))

    assert response.status_code == 200
    assert response["Content-Type"] == XLSX_CONTENT_TYPE
    assert "clients-" in response["Content-Disposition"]
    assert response["Content-Disposition"].endswith('.xlsx"')

    rows = rows_of(response)
    assert rows[0] == list(HEADERS)
    assert [row[0] for row in rows[1:]] == ["Alisher Qurilish", "Bek Qurilish"]
    assert rows[2][FIELDS.index("owner_phone")] == MEMBER_PHONE


def test_the_exported_sheet_is_ready_to_work_in(api_client, team, leader):
    create_client(team=team, actor=leader, name="Alisher")

    sheet = workbook_of(auth(api_client, leader).get(export_url(team))).active

    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref is not None
    # Phone numbers must not be re-read as numbers, which would drop the plus.
    phone_column = FIELDS.index("phone") + 1
    assert sheet.cell(row=2, column=phone_column).number_format == "@"


def test_export_honours_the_list_filters(api_client, team, leader):
    create_client(team=team, actor=leader, name="A Lead", status="lead")
    create_client(team=team, actor=leader, name="An Active", status="active")

    response = auth(api_client, leader).get(export_url(team), {"status": "active"})

    assert [row[0] for row in rows_of(response)[1:]] == ["An Active"]


def test_an_unpaid_team_can_still_export(api_client, team, leader):
    create_client(team=team, actor=leader, name="Alisher")

    with override_settings(BILLING_ENFORCED=True):
        response = auth(api_client, leader).get(export_url(team))
    assert response.status_code == 200


def test_export_is_scoped_to_the_caller_team(api_client, team, outsider):
    assert auth(api_client, outsider).get(export_url(team)).status_code == 404


# --- template ---------------------------------------------------------------


def test_the_template_has_the_headers_import_expects(api_client, team, leader):
    response = auth(api_client, leader).get(template_url(team))

    assert response.status_code == 200
    assert response["Content-Type"] == XLSX_CONTENT_TYPE
    assert rows_of(response)[0] == list(HEADERS)


def test_the_template_carries_the_lists_and_a_guide(api_client, team, leader):
    book = workbook_of(auth(api_client, leader).get(template_url(team)))

    assert book.sheetnames == ["Clients", "Lists", "Guide"]

    # The dropdowns cite a sheet the person can read, rather than a hidden list.
    lists = book["Lists"]
    kind_column = [lists.cell(row=row, column=1).value for row in range(2, 4)]
    assert set(kind_column) == {"Company", "Individual"}

    guide = "\n".join(str(cell[0].value or "") for cell in book["Guide"].iter_rows())
    assert "External ref" in guide


def test_the_template_says_which_columns_are_required(api_client, team, leader):
    book = workbook_of(auth(api_client, leader).get(template_url(team)))
    sheet = book["Clients"]

    name = sheet.cell(row=1, column=FIELDS.index("name") + 1)
    assert name.comment is not None
    assert name.comment.text.startswith("Required")

    phone = sheet.cell(row=1, column=FIELDS.index("phone") + 1)
    assert phone.comment is not None
    assert phone.comment.text.startswith("Optional")

    guide = "\n".join(str(cell[0].value or "") for cell in book["Guide"].iter_rows())
    assert "Required: Name." in guide


def test_the_template_can_be_written_in_uzbek(api_client, team, leader):
    response = auth(api_client, leader).get(f"{template_url(team)}?lang=uz")

    assert response.status_code == 200
    assert rows_of(response)[0][FIELDS.index("name")] == "Mijoz nomi"

    book = workbook_of(response)
    kind_column = [book["Lists"].cell(row=row, column=1).value for row in range(2, 4)]
    assert set(kind_column) == {"Kompaniya", "Jismoniy shaxs"}

    guide = "\n".join(str(cell[0].value or "") for cell in book["Guide"].iter_rows())
    assert "Majburiy" in guide


def test_an_uzbek_template_sheet_imports(api_client, team, leader):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([HEADERS_UZ[field] for field in FIELDS])
    row = {"name": "Nurafshon Qurilish", "kind": "Kompaniya", "phone": "90 111 22 33"}
    sheet.append([row.get(field, "") for field in FIELDS])
    buffer = BytesIO()
    workbook.save(buffer)

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(buffer.getvalue())}, format="multipart"
    )

    assert response.status_code == 200
    assert response.data["created"] == 1
    client = Client.objects.get(team=team, name="Nurafshon Qurilish")
    assert client.kind == "company"  # the Uzbek label resolved to the value


# --- import -----------------------------------------------------------------


def test_import_creates_clients(api_client, team, leader):
    content = workbook_bytes(
        [
            {"name": "Nurafshon Qurilish", "kind": "company", "phone": "90 111 22 33"},
            {"name": "Aziz", "kind": "individual", "external_ref": "EXT-9"},
        ]
    )

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert response.status_code == 200
    assert response.data["created"] == 2
    assert response.data["updated"] == 0
    assert response.data["errors"] == []

    nurafshon = Client.objects.get(team=team, name="Nurafshon Qurilish")
    assert nurafshon.phone == "+998901112233"  # normalised on the way in


def test_import_updates_a_client_matched_by_reference(api_client, team, leader):
    client = create_client(team=team, actor=leader, name="Old name", external_ref="EXT-1")
    content = workbook_bytes([{"name": "New name", "external_ref": "EXT-1"}])

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert (response.data["created"], response.data["updated"]) == (0, 1)
    client.refresh_from_db()
    assert client.name == "New name"


def test_a_reference_repeated_in_the_file_updates_rather_than_duplicates(api_client, team, leader):
    content = workbook_bytes(
        [
            {"name": "First", "external_ref": "EXT-1"},
            {"name": "Second", "external_ref": "EXT-1"},
        ]
    )

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert (response.data["created"], response.data["updated"]) == (1, 1)
    assert Client.objects.filter(team=team, external_ref="EXT-1").count() == 1
    assert Client.objects.get(team=team).name == "Second"


def test_a_phone_repeated_in_the_file_is_refused_with_its_row(api_client, team, leader):
    content = workbook_bytes(
        [
            {"name": "First", "phone": "+998911112233"},
            {"name": "Second", "phone": "+998911112233"},
        ]
    )

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert response.data["created"] == 1
    assert response.data["errors"][0]["row"] == 3
    assert "phone number" in response.data["errors"][0]["message"]


def test_headers_are_matched_loosely(api_client, team, leader):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Client Name", "phone_number", "External Reference"])
    sheet.append(["Loose", "90 111 22 33", "EXT-7"])
    buffer = BytesIO()
    workbook.save(buffer)

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(buffer.getvalue())}, format="multipart"
    )

    assert response.data["created"] == 1
    client = Client.objects.get(team=team)
    assert client.name == "Loose"
    assert client.phone == "+998901112233"
    assert client.external_ref == "EXT-7"


def test_a_bad_row_is_reported_and_the_rest_still_lands(api_client, team, leader):
    content = workbook_bytes(
        [
            {"name": "Good", "phone": "+998911112233"},
            {"name": "Bad kind", "kind": "not-a-kind"},
        ]
    )

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert response.data["created"] == 1
    assert len(response.data["errors"]) == 1
    assert response.data["errors"][0]["row"] == 3
    assert "not-a-kind" in response.data["errors"][0]["message"]
    assert Client.objects.filter(team=team, name="Good").exists()


def test_import_needs_a_file(api_client, team, leader):
    response = auth(api_client, leader).post(import_url(team), {}, format="multipart")

    assert response.status_code == 400
    assert response.data["error"]["code"] == "file_required"


def test_import_of_something_that_is_not_a_workbook_is_refused(api_client, team, leader):
    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(b"not a workbook", "x.xlsx")}, format="multipart"
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "invalid_spreadsheet"


def test_a_member_cannot_assign_an_owner_by_import(api_client, team, member):
    content = workbook_bytes([{"name": "Owned", "owner_phone": LEADER_PHONE}])

    response = auth(api_client, member).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert response.data["created"] == 0
    assert response.data["errors"][0]["message"].startswith("Your role")


@ENFORCED
def test_an_unpaid_team_cannot_import(api_client, team, leader):
    content = workbook_bytes([{"name": "New lead"}])

    response = auth(api_client, leader).post(
        import_url(team), {"file": upload(content)}, format="multipart"
    )

    assert response.status_code == 402
    assert response.data["error"]["code"] == "subscription_required"


def test_import_is_scoped_to_the_caller_team(api_client, team, outsider):
    response = auth(api_client, outsider).post(
        import_url(team),
        {"file": upload(workbook_bytes([{"name": "Sneaky"}]))},
        format="multipart",
    )

    assert response.status_code == 404


# --- preview ----------------------------------------------------------------


def test_a_preview_reports_what_would_happen_without_writing(api_client, team, leader):
    content = workbook_bytes(
        [
            {"name": "New", "external_ref": "EXT-1"},
            {"name": "Bad kind", "kind": "not-a-kind"},
        ]
    )

    response = auth(api_client, leader).post(
        import_url(team) + "?dry_run=1", {"file": upload(content)}, format="multipart"
    )

    assert response.status_code == 200
    assert response.data["created"] == 1
    assert response.data["errors"][0]["row"] == 3
    assert response.data["preview"] == [
        {
            "row": 2,
            "action": "create",
            "name": "New",
            "phone": "",
            "external_ref": "EXT-1",
        }
    ]
    # The rehearsal left nothing behind.
    assert not Client.objects.filter(team=team).exists()


def test_a_preview_then_a_commit_imports_once(api_client, team, leader):
    content = workbook_bytes([{"name": "New", "external_ref": "EXT-1"}])
    http = auth(api_client, leader)

    preview = http.post(
        import_url(team) + "?dry_run=1", {"file": upload(content)}, format="multipart"
    )
    assert preview.data["created"] == 1
    assert not Client.objects.filter(team=team).exists()

    commit = http.post(import_url(team), {"file": upload(content)}, format="multipart")
    assert commit.data["created"] == 1
    assert Client.objects.filter(team=team, external_ref="EXT-1").count() == 1


def test_a_preview_of_an_update_names_the_client_it_would_change(api_client, team, leader):
    create_client(team=team, actor=leader, name="Old", external_ref="EXT-1")
    content = workbook_bytes([{"name": "New", "external_ref": "EXT-1"}])

    response = auth(api_client, leader).post(
        import_url(team) + "?dry_run=1", {"file": upload(content)}, format="multipart"
    )

    assert response.data["updated"] == 1
    assert response.data["preview"][0]["action"] == "update"
    # And the client on the books is untouched.
    assert Client.objects.get(team=team).name == "Old"
