"""The payables book: what a team owes each supplier.

The third append-only book, so the tests prove the same three rules the client
ledger's and the cashbox's do — a balance is only ever the sum of the rows, the
sign belongs to the kind, and a correction is a reversal — plus the one thing
new here: a payment made from a cashbox is one event across both books,
recorded together, refused together and reversed together.
"""

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse

from apps.cashbox.models import CashboxEntry
from apps.cashbox.services import (
    CashboxError,
    close_cashbox,
    create_cashbox,
    record_income,
)
from apps.cashbox.services import balance as cashbox_balance
from apps.cashbox.services import reverse_entry as reverse_cashbox_entry
from apps.suppliers.ledger import (
    balances,
    record_entry,
    reverse_entry,
    statement,
    team_payables,
)
from apps.suppliers.models import SupplierEntry, SupplierEntryImmutable, SupplierEntryKind
from apps.suppliers.services import SupplierError, create_supplier
from apps.teams.roles import PAYABLE_MANAGE, PAYABLE_VIEW, Role, capabilities_for, role_can
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

# 5 000 000.00 so'm of sand, 2 000 000.00 paid.
SAND = 500_000_000
PART = 200_000_000
USD_300 = 30_000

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
    return create_team(name="Boshqa Brigada", created_by=outsider)


@pytest.fixture
def quarry(team, leader):
    return create_supplier(team=team, actor=leader, name="Qum karyeri")


@pytest.fixture
def drawer(team, leader):
    box = create_cashbox(team=team, actor=leader, name="Drawer")
    record_income(cashbox=box, amount=SAND, reason="sales", actor=leader)
    return box


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def entries_url(team, supplier):
    return reverse("suppliers:entry-list", kwargs={"team_pk": team.pk, "supplier_pk": supplier.pk})


def reverse_url(team, supplier, entry):
    return reverse(
        "suppliers:entry-reverse",
        kwargs={"team_pk": team.pk, "supplier_pk": supplier.pk, "pk": entry.pk},
    )


def owed(supplier, currency="UZS") -> int:
    return balances(supplier)[currency].amount


# --- capabilities -----------------------------------------------------------


def test_what_the_team_owes_is_the_leaders_alone():
    assert role_can(Role.LEADER, PAYABLE_VIEW)
    assert role_can(Role.LEADER, PAYABLE_MANAGE)
    assert PAYABLE_VIEW not in capabilities_for(Role.MEMBER)
    assert PAYABLE_MANAGE not in capabilities_for(Role.MEMBER)


# --- the book ---------------------------------------------------------------


def test_a_purchase_raises_the_debt_and_a_payment_lowers_it(quarry, leader):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS", actor=leader)
    record_entry(supplier=quarry, kind="payment", amount=PART, currency="UZS", actor=leader)
    assert owed(quarry) == SAND - PART


def test_a_return_lowers_the_debt_without_money_moving(quarry, leader):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    entry = record_entry(supplier=quarry, kind="return", amount=PART, currency="UZS")
    assert entry.amount == -PART
    assert entry.cashbox_entry is None
    assert owed(quarry) == SAND - PART


def test_the_sign_is_the_kinds_not_the_callers(quarry):
    with pytest.raises(SupplierError) as exc:
        record_entry(supplier=quarry, kind="purchase", amount=-SAND, currency="UZS")
    assert exc.value.code == "bad_amount"


def test_the_database_refuses_a_payment_that_raises_the_debt(quarry):
    with pytest.raises(IntegrityError), transaction.atomic():
        SupplierEntry.objects.create(
            supplier=quarry, kind="payment", amount=PART, currency="UZS", occurred_on="2026-09-01"
        )


def test_a_row_cannot_be_edited(quarry):
    entry = record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    entry.description = "changed"
    with pytest.raises(SupplierEntryImmutable):
        entry.save()


def test_currencies_are_never_added_together(quarry, team):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    record_entry(supplier=quarry, kind="purchase", amount=USD_300, currency="USD")
    assert owed(quarry, "UZS") == SAND
    assert owed(quarry, "USD") == USD_300
    assert team_payables(team)["USD"].amount == USD_300


def test_paying_ahead_leaves_the_supplier_owing_the_team(quarry):
    record_entry(supplier=quarry, kind="payment", amount=PART, currency="UZS")
    assert owed(quarry) == -PART


def test_a_reversal_undoes_a_row_and_both_stay(quarry, leader):
    purchase = record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    reversal = reverse_entry(entry=purchase, actor=leader, reason="Wrong supplier")

    assert owed(quarry) == 0
    assert reversal.kind == SupplierEntryKind.REVERSAL
    assert SupplierEntry.objects.for_supplier(quarry).count() == 2

    with pytest.raises(SupplierError) as exc:
        reverse_entry(entry=purchase)
    assert exc.value.code == "already_reversed"
    with pytest.raises(SupplierError) as exc:
        reverse_entry(entry=reversal)
    assert exc.value.code == "already_reversal"


def test_the_statement_runs_a_balance_oldest_first(quarry):
    record_entry(
        supplier=quarry, kind="purchase", amount=SAND, currency="UZS", occurred_on="2026-09-01"
    )
    record_entry(
        supplier=quarry, kind="payment", amount=PART, currency="UZS", occurred_on="2026-09-10"
    )
    rows = statement(quarry, "UZS")
    assert [row["balance"].amount for row in rows] == [SAND, SAND - PART]


# --- paying from a cashbox --------------------------------------------------


def test_a_payment_from_a_box_empties_the_box_and_the_debt_together(quarry, drawer, leader):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    payment = record_entry(
        supplier=quarry,
        kind="payment",
        amount=PART,
        currency="UZS",
        cashbox=drawer,
        cashbox_reason="materials",
        actor=leader,
    )

    assert owed(quarry) == SAND - PART
    assert cashbox_balance(drawer).amount == SAND - PART
    banked = payment.cashbox_entry
    assert banked.amount == -PART
    assert banked.reason.code == "materials"
    assert banked.counterparty == "Qum karyeri"


def test_a_box_refusal_takes_the_payment_with_it(quarry, team, leader):
    # Only an empty box can be closed.
    shut = create_cashbox(team=team, actor=leader, name="Old drawer")
    close_cashbox(cashbox=shut, actor=leader)
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=quarry,
            kind="payment",
            amount=PART,
            currency="UZS",
            cashbox=shut,
            cashbox_reason="materials",
        )
    assert exc.value.code == "cashbox_closed"
    assert not SupplierEntry.objects.exists()


def test_a_payment_must_match_the_boxs_currency_and_reason(quarry, drawer):
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=quarry,
            kind="payment",
            amount=USD_300,
            currency="USD",
            cashbox=drawer,
            cashbox_reason="materials",
        )
    assert exc.value.code == "currency_mismatch"

    # A reason money only arrives under is not one it can leave under.
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=quarry,
            kind="payment",
            amount=PART,
            currency="UZS",
            cashbox=drawer,
            cashbox_reason="sales",
        )
    assert exc.value.code == "reason_direction"
    assert not SupplierEntry.objects.exists()
    assert not CashboxEntry.objects.filter(kind="expense").exists()


def test_only_a_payment_leaves_a_box(quarry, drawer):
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=quarry,
            kind="purchase",
            amount=SAND,
            currency="UZS",
            cashbox=drawer,
            cashbox_reason="materials",
        )
    assert exc.value.code == "not_a_payment"


def test_a_box_of_another_team_is_refused(quarry, other_team, outsider):
    theirs = create_cashbox(team=other_team, actor=outsider, name="Theirs")
    with pytest.raises(SupplierError) as exc:
        record_entry(
            supplier=quarry,
            kind="payment",
            amount=PART,
            currency="UZS",
            cashbox=theirs,
            cashbox_reason="materials",
        )
    assert exc.value.code == "wrong_team"


def test_reversing_the_payment_puts_the_money_back(quarry, drawer, leader):
    payment = record_entry(
        supplier=quarry,
        kind="payment",
        amount=PART,
        currency="UZS",
        cashbox=drawer,
        cashbox_reason="materials",
    )
    reversal = reverse_entry(entry=payment, actor=leader)

    assert owed(quarry) == 0
    assert cashbox_balance(drawer).amount == SAND
    # The box's correction is linked to this one, as the original was.
    assert reversal.cashbox_entry.reverses_id == payment.cashbox_entry_id


def test_the_cash_side_alone_cannot_be_reversed(quarry, drawer):
    payment = record_entry(
        supplier=quarry,
        kind="payment",
        amount=PART,
        currency="UZS",
        cashbox=drawer,
        cashbox_reason="materials",
    )
    with pytest.raises(CashboxError) as exc:
        reverse_cashbox_entry(entry=payment.cashbox_entry)
    assert exc.value.code == "reverse_at_source"
    assert cashbox_balance(drawer).amount == SAND - PART


def test_a_payment_from_a_box_since_closed_is_not_reversed(quarry, drawer, leader):
    payment = record_entry(
        supplier=quarry,
        kind="payment",
        amount=SAND,
        currency="UZS",
        cashbox=drawer,
        cashbox_reason="materials",
    )
    close_cashbox(cashbox=drawer, actor=leader)

    # The box closed at zero, and the money cannot come back into it unseen.
    with pytest.raises(SupplierError) as exc:
        reverse_entry(entry=payment, actor=leader)
    assert exc.value.code == "cashbox_closed"
    assert owed(quarry) == -SAND
    assert cashbox_balance(drawer).amount == 0


# --- the API ----------------------------------------------------------------


def test_the_leader_records_a_payment_from_a_box(api_client, team, leader, quarry, drawer):
    client = auth(api_client, leader)
    response = client.post(
        entries_url(team, quarry),
        {
            "kind": "payment",
            "amount": PART,
            "currency": "UZS",
            "cashbox_id": str(drawer.pk),
            "cashbox_reason": "materials",
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    assert response.data["amount"] == -PART
    assert response.data["cashbox"] == {"id": str(drawer.pk), "name": "Drawer"}


def test_a_member_sees_the_directory_but_not_the_debt(api_client, team, member, leader, quarry):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    client = auth(api_client, member)

    listed = client.get(reverse("suppliers:supplier-list", kwargs={"team_pk": team.pk}))
    assert listed.status_code == 200
    assert listed.data["results"][0]["balances"] is None

    assert client.get(entries_url(team, quarry)).status_code == 403
    assert (
        client.post(
            entries_url(team, quarry),
            {"kind": "purchase", "amount": SAND},
            format="json",
        ).status_code
        == 403
    )
    balance_url = reverse(
        "suppliers:supplier-balance", kwargs={"team_pk": team.pk, "pk": quarry.pk}
    )
    assert client.get(balance_url).status_code == 403


def test_the_leaders_list_carries_each_suppliers_balance(api_client, team, leader, quarry):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    record_entry(supplier=quarry, kind="purchase", amount=USD_300, currency="USD")
    create_supplier(team=team, actor=leader, name="Settled")

    listed = auth(api_client, leader).get(
        reverse("suppliers:supplier-list", kwargs={"team_pk": team.pk})
    )
    by_name = {row["name"]: row["balances"] for row in listed.data["results"]}
    assert {row["currency"]: row["balance"] for row in by_name["Qum karyeri"]} == {
        "UZS": SAND,
        "USD": USD_300,
    }
    assert by_name["Settled"] == []


def test_the_team_total_is_per_currency(api_client, team, leader, quarry):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    response = auth(api_client, leader).get(
        reverse("suppliers:supplier-payables", kwargs={"team_pk": team.pk})
    )
    assert {row["currency"]: row["balance"] for row in response.data} == {"UZS": SAND, "USD": 0}


def test_the_statement_endpoint(api_client, team, leader, quarry):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    url = reverse("suppliers:supplier-statement", kwargs={"team_pk": team.pk, "pk": quarry.pk})
    response = auth(api_client, leader).get(url, {"currency": "UZS"})
    assert response.status_code == 200
    assert response.data[0]["balance"] == SAND
    assert response.data[0]["entry"]["kind"] == "purchase"


def test_a_reversal_through_the_api_and_no_edit_or_delete(api_client, team, leader, quarry, drawer):
    client = auth(api_client, leader)
    payment = record_entry(
        supplier=quarry,
        kind="payment",
        amount=PART,
        currency="UZS",
        cashbox=drawer,
        cashbox_reason="materials",
    )
    detail = reverse(
        "suppliers:entry-detail",
        kwargs={"team_pk": team.pk, "supplier_pk": quarry.pk, "pk": payment.pk},
    )
    assert client.patch(detail, {"description": "x"}, format="json").status_code == 405
    assert client.delete(detail).status_code == 405

    reversed_ = client.post(reverse_url(team, quarry, payment), {"reason": "Typo"}, format="json")
    assert reversed_.status_code == 201
    assert client.post(reverse_url(team, quarry, payment)).status_code == 409
    assert cashbox_balance(drawer).amount == SAND


def test_the_cashbox_says_which_rows_paid_a_supplier(api_client, team, leader, quarry, drawer):
    record_entry(
        supplier=quarry,
        kind="payment",
        amount=PART,
        currency="UZS",
        cashbox=drawer,
        cashbox_reason="materials",
    )
    url = reverse("cashbox:entry-list", kwargs={"team_pk": team.pk, "cashbox_pk": drawer.pk})
    rows = auth(api_client, leader).get(url).data["results"]
    assert sorted(row["is_supplier_payment"] for row in rows) == [False, True]


def test_another_teams_box_is_a_404(api_client, team, leader, quarry, other_team, outsider):
    theirs = create_cashbox(team=other_team, actor=outsider, name="Theirs")
    response = auth(api_client, leader).post(
        entries_url(team, quarry),
        {"kind": "payment", "amount": PART, "cashbox_id": str(theirs.pk)},
        format="json",
    )
    assert response.status_code == 404


@ENFORCED
def test_a_lapsed_team_reads_what_it_owes_and_cannot_record_more(api_client, team, leader, quarry):
    record_entry(supplier=quarry, kind="purchase", amount=SAND, currency="UZS")
    client = auth(api_client, leader)
    assert client.get(entries_url(team, quarry)).status_code == 200
    walled = client.post(
        entries_url(team, quarry), {"kind": "purchase", "amount": 1}, format="json"
    )
    assert walled.status_code == 402
