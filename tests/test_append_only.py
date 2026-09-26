"""The four books refuse to be rewritten by any route, not only by ``save``.

Each book's own tests prove an edit through ``save`` is refused. These prove
the routes that skip ``save`` — ``delete()`` on a row, ``update()`` and
``delete()`` on a queryset — are refused as well, and that a cascade from a
parent row still goes through, since it deletes with its own SQL.
"""

import pytest
from django.contrib.auth import get_user_model

from apps.cashbox.models import CashboxEntry, CashboxImmutable
from apps.cashbox.services import create_cashbox, record_income
from apps.crm.ledger import record_payment, reverse_entry
from apps.crm.models import LedgerEntry, LedgerImmutable
from apps.crm.services import create_client
from apps.products.services import create_product
from apps.suppliers.ledger import record_entry
from apps.suppliers.models import SupplierEntry, SupplierEntryImmutable
from apps.suppliers.services import create_supplier
from apps.teams.models import Team
from apps.teams.services import create_team
from apps.warehouse.models import StockMovement, StockMovementImmutable
from apps.warehouse.services import create_warehouse
from apps.warehouse.stock import write_off

User = get_user_model()
pytestmark = pytest.mark.django_db


@pytest.fixture
def books(db):
    """One team with rows in all four books, reversals included."""
    leader = User.objects.create_user(phone="+998901112233", first_name="Lead")
    team = create_team(name="Brigade 7", created_by=leader)

    client = create_client(team=team, actor=leader, name="Acme")
    box = create_cashbox(team=team, actor=leader, name="Drawer")
    payment = record_payment(client=client, amount=1_000, currency="UZS", actor=leader, cashbox=box)
    reverse_entry(entry=payment, actor=leader)
    record_income(cashbox=box, amount=500, reason="other")

    supplier = create_supplier(team=team, actor=leader, name="Quarry")
    yard = create_warehouse(team=team, actor=leader, name="Yard")
    sand = create_product(team=team, actor=leader, name="Sand", unit="m3", price=0)
    record_entry(
        supplier=supplier,
        kind="purchase",
        currency="UZS",
        warehouse=yard,
        lines=[{"product": sand, "quantity": 5, "unit_price": 100}],
    )
    write_off(warehouse=yard, product=sand, quantity=1)
    return team


BOOKS = [
    (LedgerEntry, LedgerImmutable),
    (CashboxEntry, CashboxImmutable),
    (SupplierEntry, SupplierEntryImmutable),
    (StockMovement, StockMovementImmutable),
]


@pytest.mark.parametrize(("model", "error"), BOOKS)
def test_a_row_cannot_be_deleted(books, model, error):
    with pytest.raises(error):
        model.objects.first().delete()


@pytest.mark.parametrize(("model", "error"), BOOKS)
def test_rows_cannot_be_deleted_in_bulk(books, model, error):
    count = model.objects.count()
    with pytest.raises(error):
        model.objects.all().delete()
    assert model.objects.count() == count


@pytest.mark.parametrize(("model", "error"), BOOKS)
def test_rows_cannot_be_rewritten_in_bulk(books, model, error):
    with pytest.raises(error):
        model.objects.all().update(created_by=None)


def test_a_cascade_still_takes_book_rows_with_it(db):
    leader = User.objects.create_user(phone="+998904445566", first_name="Lead")
    team = create_team(name="Short-lived", created_by=leader)
    client = create_client(team=team, actor=leader, name="Acme")
    record_payment(client=client, amount=1_000, currency="UZS", actor=leader)

    # Django's collector, not the guarded queryset, removes the ledger rows.
    team.delete()

    assert not Team.objects.filter(pk=team.pk).exists()
    assert not LedgerEntry.objects.exists()
