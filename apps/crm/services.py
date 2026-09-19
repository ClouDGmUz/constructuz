"""Client operations.

Everything that writes a client goes through here rather than through a
serializer's ``save()``. Three reasons, all of which the Telegram bot will need
as soon as it grows a "add this caller as a client" button:

- the duplicate-phone rule has to be one rule, not one per entry point
- assigning an owner is a capability check, and a capability check belongs
  next to the write it guards, not in a view that may be bypassed
- archival and restoration are single writes that should stay single writes

The database constraints in :mod:`.models` are the backstop. These functions
are what turn a violation into an error a person can read.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.teams.roles import CLIENT_ASSIGN

from .models import Client, ClientContact, ClientNote

# Fields a caller may set directly. Ownership, archival and audit columns are
# deliberately absent: each has its own function, because each has its own rule.
WRITABLE_FIELDS = frozenset(
    {
        "kind",
        "status",
        "source",
        "name",
        "phone",
        "email",
        "country",
        "region",
        "district",
        "city",
        "address_line",
        "postal_code",
        "latitude",
        "longitude",
        "website",
        "tax_id",
        "external_ref",
    }
)


class CrmError(Exception):
    """A client operation was refused; ``code`` is machine-readable."""

    def __init__(self, message: str, code: str = "crm_error"):
        super().__init__(message)
        self.code = code


@transaction.atomic
def create_client(*, team, actor, owner=None, unique_index=None, **fields) -> Client:
    """Create a client for ``team``.

    Naming an ``owner`` needs the assign capability, so a member creates the
    client unassigned and a leader picks up who it belongs to. Silently
    dropping the owner instead would be worse: the caller would be told the
    assignment happened when it had not.

    ``unique_index`` is a :class:`TeamClientIndex` a bulk caller already holds.
    Passing it turns two existence queries per row into one pass over a
    snapshot; the database constraints still decide under a race.
    """
    data = _clean(fields)
    if not data.get("name"):
        raise CrmError("A client needs a name.", code="name_required")

    if owner is not None:
        _assert_may_assign(team=team, actor=actor)
        _assert_team_member(team=team, user=owner)

    client = Client(team=team, created_by=actor, owner=owner, **data)
    return _save(client, index=unique_index)


@transaction.atomic
def update_client(*, client: Client, actor, owner=..., unique_index=None, **fields) -> Client:
    """Update a client in place.

    ``owner`` is a sentinel-defaulted keyword so that "leave the owner alone",
    "assign this person" and "unassign" (``owner=None``) are three distinct
    requests rather than two.
    """
    if client.is_archived:
        raise CrmError("Restore this client before editing it.", code="client_archived")

    data = _clean(fields)
    if "name" in data and not data["name"]:
        raise CrmError("A client needs a name.", code="name_required")

    for field, value in data.items():
        setattr(client, field, value)

    if owner is not ...:
        _assert_may_assign(team=client.team, actor=actor)
        if owner is not None:
            _assert_team_member(team=client.team, user=owner)
        client.owner = owner

    return _save(client, index=unique_index)


@transaction.atomic
def assign_owner(*, client: Client, owner, actor) -> Client:
    """Hand the relationship to someone, or to nobody (``owner=None``)."""
    _assert_may_assign(team=client.team, actor=actor)
    if owner is not None:
        _assert_team_member(team=client.team, user=owner)
    client.owner = owner
    client.save(update_fields=["owner", "updated_at"])
    return client


@transaction.atomic
def archive_client(*, client: Client, actor) -> Client:
    """Take a client out of the list without losing it.

    Deliberately not a delete: the notes, the contacts and the history of who
    this customer was are the point of the module, and a mis-tap should not be
    able to destroy them.
    """
    if client.is_archived:
        raise CrmError("That client is already archived.", code="already_archived")
    client.archived_at = timezone.now()
    client.archived_by = actor
    client.save(update_fields=["archived_at", "archived_by", "updated_at"])
    return client


@transaction.atomic
def restore_client(*, client: Client) -> Client:
    """Bring an archived client back into the list.

    Restoring can never clash: an archived client keeps its phone number
    reserved, because the unique index does not care whether a row is archived.
    That is the point — re-entering a number that is in the archive is refused
    with a message that says so, rather than quietly creating the second copy
    of a customer somebody archived last month.
    """
    if not client.is_archived:
        raise CrmError("That client is not archived.", code="not_archived")

    client.archived_at = None
    client.archived_by = None
    client.save(update_fields=["archived_at", "archived_by", "updated_at"])
    return client


@transaction.atomic
def add_contact(*, client: Client, is_primary: bool = False, **fields) -> ClientContact:
    contact = ClientContact(client=client, is_primary=False, **fields)
    contact.save()
    if is_primary:
        set_primary_contact(contact=contact)
    return contact


@transaction.atomic
def update_contact(*, contact: ClientContact, is_primary=..., **fields) -> ClientContact:
    for field, value in fields.items():
        setattr(contact, field, value)
    contact.save()
    if is_primary is not ... and bool(is_primary) != contact.is_primary:
        if is_primary:
            set_primary_contact(contact=contact)
        else:
            contact.is_primary = False
            contact.save(update_fields=["is_primary", "updated_at"])
    return contact


@transaction.atomic
def set_primary_contact(*, contact: ClientContact) -> ClientContact:
    """Promote one contact, demoting whoever held it.

    Both writes are in one transaction and the incumbent steps down first: the
    partial unique index would reject any interleaving that left two primaries.
    """
    ClientContact.objects.select_for_update().filter(
        client=contact.client, is_primary=True
    ).exclude(pk=contact.pk).update(is_primary=False)

    if not contact.is_primary:
        contact.is_primary = True
        contact.save(update_fields=["is_primary", "updated_at"])
    return contact


@transaction.atomic
def add_note(*, client: Client, author, body: str, kind: str, occurred_at=None) -> ClientNote:
    if not body or not body.strip():
        raise CrmError("A note needs a body.", code="body_required")
    return ClientNote.objects.create(
        client=client,
        author=author,
        body=body.strip(),
        kind=kind,
        occurred_at=occurred_at or timezone.now(),
    )


# --- helpers ---------------------------------------------------------------


def _clean(fields: dict) -> dict:
    """Drop anything not writable, so a stray key cannot set a column."""
    return {key: value for key, value in fields.items() if key in WRITABLE_FIELDS}


DUPLICATE_PHONE_MESSAGE = (
    "Another client on this team already uses that phone number. It may be one "
    "of the archived ones."
)
DUPLICATE_REF_MESSAGE = "Another client on this team already uses that reference."


class TeamClientIndex:
    """One team's taken phones and references, read once and kept current.

    An import asks "is this phone taken?" and "is this reference taken?" for
    every row. Asking the database each time is two queries per row, which is
    the difference between an import that scales and one that does not. This
    holds the snapshot those questions are answered from and updates it as rows
    are written.

    It is not the authority. Two requests can pass the check at the same
    instant, and the partial unique indexes in :mod:`.models` are what actually
    decide; :func:`_save` still translates their verdict.
    """

    def __init__(self, team):
        self.team = team
        self._phones: dict[str, object] = {}
        self._refs: dict[str, object] = {}
        self._held: dict[object, tuple[str, str]] = {}
        for pk, phone, reference in Client.objects.filter(team=team).values_list(
            "pk", "phone", "external_ref"
        ):
            self._held[pk] = (phone, reference)
            if phone:
                self._phones.setdefault(phone, pk)
            if reference:
                self._refs.setdefault(reference, pk)

    def check(self, client: Client) -> None:
        """Raise the same refusal ``_assert_unique`` would, without a query."""
        if client.phone:
            holder = self._phones.get(client.phone)
            if holder is not None and holder != client.pk:
                raise CrmError(DUPLICATE_PHONE_MESSAGE, code="duplicate_phone")
        if client.external_ref:
            holder = self._refs.get(client.external_ref)
            if holder is not None and holder != client.pk:
                raise CrmError(DUPLICATE_REF_MESSAGE, code="duplicate_reference")

    def remember(self, client: Client) -> None:
        """Record what ``client`` now holds, releasing whatever it held before.

        The release matters on update: a client whose phone changed must stop
        reserving the old one, or a later row reusing it would be refused
        against a number nobody holds any more.
        """
        previous = self._held.get(client.pk)
        if previous:
            old_phone, old_ref = previous
            if old_phone and self._phones.get(old_phone) == client.pk:
                del self._phones[old_phone]
            if old_ref and self._refs.get(old_ref) == client.pk:
                del self._refs[old_ref]

        if client.phone:
            self._phones[client.phone] = client.pk
        if client.external_ref:
            self._refs[client.external_ref] = client.pk
        self._held[client.pk] = (client.phone, client.external_ref)

    def reference_holder(self, reference: str):
        """The primary key already holding ``reference``, or ``None``.

        Lets an importer decide "update" against the snapshot it is already
        carrying, rather than asking the table once more per row.
        """
        if not reference:
            return None
        return self._refs.get(reference)


def _save(client: Client, *, index: TeamClientIndex | None = None) -> Client:
    """Save, turning the partial unique indexes into readable refusals.

    Two passes, because neither alone is enough. The look-up names the problem
    in the case that actually happens — somebody re-entering a number that is
    already on the list, possibly on a client that was archived. The constraint
    is what truly decides, since two requests can pass the look-up at the same
    instant, so its verdict is translated as well.

    When an ``index`` is supplied it answers the look-up for a bulk caller; the
    constraint pass is unchanged, because it is the one that is never optional.
    """
    if index is None:
        _assert_unique(client)
    else:
        index.check(client)
    try:
        client.save()
    except IntegrityError as exc:
        # SQLite names the columns, PostgreSQL names the constraint.
        message = str(exc)
        if "unique_client_phone_per_team" in message or "crm_client.phone" in message:
            raise CrmError(DUPLICATE_PHONE_MESSAGE, code="duplicate_phone") from exc
        if "unique_client_ref_per_team" in message or "crm_client.external_ref" in message:
            raise CrmError(DUPLICATE_REF_MESSAGE, code="duplicate_reference") from exc
        raise
    if index is not None:
        index.remember(client)
    return client


def _assert_unique(client: Client) -> None:
    siblings = Client.objects.filter(team=client.team).exclude(pk=client.pk)
    if client.phone and siblings.filter(phone=client.phone).exists():
        raise CrmError(DUPLICATE_PHONE_MESSAGE, code="duplicate_phone")
    if client.external_ref and siblings.filter(external_ref=client.external_ref).exists():
        raise CrmError(DUPLICATE_REF_MESSAGE, code="duplicate_reference")


def _assert_may_assign(*, team, actor) -> None:
    membership = team.memberships.filter(user=actor).first()
    if membership is None or not membership.can(CLIENT_ASSIGN):
        raise CrmError(
            "Your role on this team does not allow assigning a client owner.",
            code="assign_forbidden",
        )


def _assert_team_member(*, team, user) -> None:
    if not team.memberships.filter(user=user).exists():
        raise CrmError(
            "A client can only be owned by a member of the same team.",
            code="owner_not_a_member",
        )
