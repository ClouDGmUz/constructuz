"""Everything that writes to a team's list of warehouses.

The stock itself is :mod:`apps.warehouse.stock`; this is only the directory of
places. Two rules, both about not losing goods:

* A name appears at most once per team. The look-up names the problem; the
  unique constraint decides when two requests race, so its refusal is
  translated too.
* A warehouse is never destroyed, and is archived only once it is empty.
  Archiving takes it out of the pickers, and goods in a yard nobody can pick
  are goods nobody will ever write off, move or count again.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction

from .models import Warehouse

DUPLICATE_NAME_MESSAGE = (
    "Another warehouse on this team already has that name. It may be one that was archived."
)

#: Free-text fields a caller may set on create and change on update.
_TEXT_FIELDS = ("address", "note")


class StockError(Exception):
    """A refusal the warehouse or its stock can explain, with a machine-readable code."""

    def __init__(self, message: str, *, code: str = "stock_error"):
        super().__init__(message)
        self.code = code


@transaction.atomic
def create_warehouse(
    *, team, actor=None, name: str, address: str = "", note: str = ""
) -> Warehouse:
    """Add a place the team keeps goods."""
    warehouse = Warehouse(
        team=team,
        name=_validated_name(name),
        address=(address or "").strip(),
        note=note or "",
        created_by=actor,
    )
    return _save(warehouse)


@transaction.atomic
def update_warehouse(*, warehouse: Warehouse, **fields) -> Warehouse:
    """Rename a warehouse or change its address and note.

    ``is_active`` is not accepted here: archiving and restoring are their own
    calls, so the "only when empty" rule has exactly one door to guard.
    """
    if "name" in fields:
        warehouse.name = _validated_name(fields["name"])
    for field in _TEXT_FIELDS:
        if field in fields:
            value = fields[field] or ""
            setattr(warehouse, field, value if field == "note" else value.strip())
    return _save(warehouse)


@transaction.atomic
def archive_warehouse(*, warehouse: Warehouse) -> Warehouse:
    """Take an empty warehouse off the list without taking it out of the past."""
    from .stock import has_stock

    locked = Warehouse.objects.select_for_update().get(pk=warehouse.pk)
    if not locked.is_active:
        raise StockError(f"'{locked.name}' is already archived.", code="already_archived")
    if has_stock(locked):
        raise StockError(
            f"'{locked.name}' still holds goods. Move them to another warehouse or write "
            "them off first.",
            code="warehouse_not_empty",
        )
    locked.is_active = False
    locked.save(update_fields=["is_active", "updated_at"])
    return locked


def restore_warehouse(*, warehouse: Warehouse) -> Warehouse:
    """Bring an archived warehouse back. Cannot clash: the name was never released."""
    if warehouse.is_active:
        raise StockError(f"'{warehouse.name}' is not archived.", code="not_archived")
    warehouse.is_active = True
    warehouse.save(update_fields=["is_active", "updated_at"])
    return warehouse


# --- validation -------------------------------------------------------------


def _validated_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise StockError("A warehouse needs a name.", code="name_required")
    return name


def _save(warehouse: Warehouse) -> Warehouse:
    """Save, turning the name's unique constraint into a readable refusal."""
    siblings = Warehouse.objects.filter(team=warehouse.team).exclude(pk=warehouse.pk)
    if siblings.filter(name__iexact=warehouse.name).exists():
        raise StockError(DUPLICATE_NAME_MESSAGE, code="duplicate_name")
    try:
        # A savepoint, so a lost race leaves the caller's transaction usable.
        with transaction.atomic():
            warehouse.save()
    except IntegrityError as exc:
        # SQLite names the columns, PostgreSQL names the constraint.
        message = str(exc)
        if "unique_warehouse_name_per_team" in message or "warehouse_warehouse.name" in message:
            raise StockError(DUPLICATE_NAME_MESSAGE, code="duplicate_name") from exc
        raise
    return warehouse


__all__ = [
    "StockError",
    "archive_warehouse",
    "create_warehouse",
    "restore_warehouse",
    "update_warehouse",
]
