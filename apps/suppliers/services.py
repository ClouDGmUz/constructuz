"""Everything that writes to a team's supplier list.

Views stay thin and the rules live here, as in the rest of the codebase. There
are only two rules worth the name, and both are the client list's:

* A phone number is normalised before it is stored or compared, and appears at
  most once per team. The look-up names the problem; the partial unique index
  is what actually decides when two requests race, so its refusal is
  translated too.
* A supplier is never destroyed — ``archive_supplier`` takes it out of the list
  and leaves the row for whatever comes to point at it.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.core.phone import normalize_phone

from .models import Supplier

DUPLICATE_PHONE_MESSAGE = (
    "Another supplier on this team already uses that phone number. It may be one "
    "that was archived."
)

#: Free-text fields a caller may set on create and change on update.
_TEXT_FIELDS = ("contact_name", "address", "note")


class SupplierError(Exception):
    """A refusal the supplier list can explain, carrying a machine-readable code."""

    def __init__(self, message: str, *, code: str = "supplier_error"):
        super().__init__(message)
        self.code = code


@transaction.atomic
def create_supplier(
    *,
    team,
    actor=None,
    name: str,
    phone: str = "",
    contact_name: str = "",
    address: str = "",
    note: str = "",
) -> Supplier:
    """Add a supplier to a team's list."""
    supplier = Supplier(
        team=team,
        name=_validated_name(name),
        phone=_validated_phone(phone),
        contact_name=(contact_name or "").strip(),
        address=(address or "").strip(),
        note=note or "",
        created_by=actor,
    )
    return _save(supplier)


@transaction.atomic
def update_supplier(*, supplier: Supplier, **fields) -> Supplier:
    """Change what the list says about one supplier.

    ``is_active`` is not accepted here: archiving and restoring are their own
    calls, so there is exactly one way across that line.
    """
    if "name" in fields:
        supplier.name = _validated_name(fields["name"])
    if "phone" in fields:
        supplier.phone = _validated_phone(fields["phone"])
    for field in _TEXT_FIELDS:
        if field in fields:
            value = fields[field] or ""
            # A note keeps its own line breaks and spacing; a one-line field
            # does not need a stray space someone pasted in.
            setattr(supplier, field, value if field == "note" else value.strip())
    return _save(supplier)


def archive_supplier(*, supplier: Supplier) -> Supplier:
    """Take a supplier off the list without taking it out of the past."""
    if not supplier.is_active:
        raise SupplierError(f"'{supplier.name}' is already archived.", code="already_archived")
    supplier.is_active = False
    supplier.save(update_fields=["is_active", "updated_at"])
    return supplier


def restore_supplier(*, supplier: Supplier) -> Supplier:
    """Bring an archived supplier back.

    Can never clash on the phone: an archived row keeps its number, so no other
    supplier on the team could have taken it in the meantime.
    """
    if supplier.is_active:
        raise SupplierError(f"'{supplier.name}' is not archived.", code="not_archived")
    supplier.is_active = True
    supplier.save(update_fields=["is_active", "updated_at"])
    return supplier


# --- validation -------------------------------------------------------------


def _validated_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise SupplierError("A supplier needs a name.", code="name_required")
    return name


def _validated_phone(phone: str) -> str:
    """E.164, or blank. A number is optional — plenty of suppliers are a shop."""
    if not phone or not str(phone).strip():
        return ""
    try:
        return normalize_phone(phone)
    except ValidationError as exc:
        raise SupplierError(exc.messages[0], code="bad_phone") from exc


def _save(supplier: Supplier) -> Supplier:
    """Save, turning the phone's partial unique index into a readable refusal.

    The look-up names the problem in the case that actually happens; the
    constraint decides when two requests pass the look-up at the same instant.
    """
    if supplier.phone:
        siblings = Supplier.objects.filter(team=supplier.team).exclude(pk=supplier.pk)
        if siblings.filter(phone=supplier.phone).exists():
            raise SupplierError(DUPLICATE_PHONE_MESSAGE, code="duplicate_phone")
    try:
        # A savepoint, so a lost race leaves the caller's transaction usable.
        with transaction.atomic():
            supplier.save()
    except IntegrityError as exc:
        # SQLite names the columns, PostgreSQL names the constraint.
        message = str(exc)
        if "unique_supplier_phone_per_team" in message or "suppliers_supplier.phone" in message:
            raise SupplierError(DUPLICATE_PHONE_MESSAGE, code="duplicate_phone") from exc
        raise
    return supplier


__all__ = [
    "SupplierError",
    "archive_supplier",
    "create_supplier",
    "restore_supplier",
    "update_supplier",
]
