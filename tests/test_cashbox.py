"""The team cashbox: what is in the drawer, and no way to rewrite it.

The client ledger tests guard *what a customer owes*. These guard *what we are
holding* — and, where the two meet, that one event moves both books in opposite
directions and never only one of them.
"""

from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import override_settings
from django.urls import reverse

from apps.billing.models import Plan
from apps.billing.money import Money
from apps.billing.services import mark_invoice_paid, subscribe
from apps.cashbox.models import (
    SEED_REASONS,
    Cashbox,
    CashboxEntry,
    CashboxEntryKind,
    CashboxImmutable,
    CashboxKind,
    CashboxReason,
)
from apps.cashbox.services import (
    CashboxError,
    balance,
    balance_series,
    bank_client_payment,
    cashbox_positions,
    close_cashbox,
    create_cashbox,
    create_reason,
    reason_totals,
    record_expense,
    record_income,
    reopen_cashbox,
    reverse_entry,
    seed_reasons,
    set_opening_balance,
    statement,
    team_balances,
    update_cashbox,
    update_reason,
)
from apps.crm.ledger import record_payment
from apps.crm.ledger import reverse_entry as reverse_ledger_entry
from apps.crm.models import Currency, LedgerEntry, LedgerEntryKind
from apps.crm.services import CrmError, create_client
from apps.teams.roles import (
    CASHBOX_MANAGE,
    CASHBOX_VIEW,
    Role,
    capabilities_for,
    role_can,
)
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

# 5 000 000.00 so'm in minor units — a villa's first instalment, in cash.
UZS_5M = 500_000_000
UZS_800K = 80_000_000
USD_2K = 200_000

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
def box(team, leader):
    return create_cashbox(team=team, actor=leader, name="Main cash", kind=CashboxKind.CASH)


@pytest.fixture
def bank_box(team, leader):
    return create_cashbox(team=team, actor=leader, name="Bank", kind=CashboxKind.BANK)


@pytest.fixture
def usd_box(team, leader):
    return create_cashbox(team=team, actor=leader, name="USD safe", currency=Currency.USD)


@pytest.fixture
def client_obj(team, leader):
    return create_client(team=team, actor=leader, name="Nurafshon Qurilish")


@pytest.fixture
def plan(db) -> Plan:
    return Plan.objects.create(
        code="team",
        name="Team",
        currency="UZS",
        price=Money.from_major("290000", "UZS").amount,
        seat_price=Money.from_major("45000", "UZS").amount,
        included_seats=5,
        period=Plan.Period.MONTHLY,
    )


@pytest.fixture
def other_reason(team) -> CashboxReason:
    """This team's seeded catch-all, for rows that only care about sign or shape.

    Scoped to the team: the catalogue is per team, so a bare code stops
    identifying one row the moment a test has a second team.
    """
    return CashboxReason.objects.for_team(team).get(code="other")


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def boxes_url(team):
    return reverse("cashbox:cashbox-list", kwargs={"team_pk": team.pk})


def box_url(team, box):
    return reverse("cashbox:cashbox-detail", kwargs={"team_pk": team.pk, "pk": box.pk})


def entries_url(team, box):
    return reverse("cashbox:entry-list", kwargs={"team_pk": team.pk, "cashbox_pk": box.pk})


def summary_url(team):
    return reverse("cashbox:summary", kwargs={"team_pk": team.pk})


# --- capabilities -----------------------------------------------------------


def test_only_the_leader_touches_the_cashbox():
    assert role_can(Role.LEADER, CASHBOX_VIEW)
    assert role_can(Role.LEADER, CASHBOX_MANAGE)
    assert CASHBOX_VIEW not in capabilities_for(Role.MEMBER)
    assert CASHBOX_MANAGE not in capabilities_for(Role.MEMBER)


# --- what the database refuses to store -------------------------------------


def test_an_expense_that_raises_the_balance_is_not_storable(box, other_reason):
    with pytest.raises(IntegrityError), transaction.atomic():
        CashboxEntry.objects.create(
            cashbox=box,
            kind=CashboxEntryKind.EXPENSE,
            reason=other_reason,
            amount=UZS_800K,  # positive: not an expense
            occurred_on=date(2026, 3, 1),
        )


def test_income_that_lowers_the_balance_is_not_storable(box, other_reason):
    with pytest.raises(IntegrityError), transaction.atomic():
        CashboxEntry.objects.create(
            cashbox=box,
            kind=CashboxEntryKind.INCOME,
            reason=other_reason,
            amount=-UZS_800K,
            occurred_on=date(2026, 3, 1),
        )


def test_a_zero_movement_is_not_storable(box, other_reason):
    with pytest.raises(IntegrityError), transaction.atomic():
        CashboxEntry.objects.create(
            cashbox=box,
            kind=CashboxEntryKind.INCOME,
            reason=other_reason,
            amount=0,
            occurred_on=date(2026, 3, 1),
        )


def test_a_reversal_needs_something_to_reverse(box, other_reason):
    with pytest.raises(IntegrityError), transaction.atomic():
        CashboxEntry.objects.create(
            cashbox=box,
            kind=CashboxEntryKind.REVERSAL,
            reason=other_reason,
            amount=-UZS_800K,
            occurred_on=date(2026, 3, 1),
        )


def test_an_entry_cannot_be_rewritten(box):
    entry = record_income(cashbox=box, amount=UZS_5M, reason="other")
    entry.amount = 1
    with pytest.raises(CashboxImmutable):
        entry.save()


def test_two_open_boxes_cannot_share_a_name(team, leader, box):
    with pytest.raises(CashboxError) as exc:
        create_cashbox(team=team, actor=leader, name="main cash")
    assert exc.value.code == "duplicate_name"


def test_a_closed_box_gives_its_name_back(team, leader, box):
    close_cashbox(cashbox=box, actor=leader)
    again = create_cashbox(team=team, actor=leader, name="Main cash")
    assert again.pk != box.pk


# --- the sign convention ----------------------------------------------------


def test_the_caller_never_types_a_minus(box):
    income = record_income(cashbox=box, amount=UZS_5M, reason="other")
    expense = record_expense(cashbox=box, amount=UZS_800K, reason="fuel")

    assert income.amount == UZS_5M
    assert expense.amount == -UZS_800K
    assert income.direction == "in"
    assert expense.direction == "out"
    assert balance(box) == Money(UZS_5M - UZS_800K, "UZS")


def test_a_negative_amount_is_refused_before_the_database_sees_it(box):
    with pytest.raises(CashboxError) as exc:
        record_income(cashbox=box, amount=-UZS_5M)
    assert exc.value.code == "bad_amount"


def test_an_entry_takes_its_currency_from_its_box(usd_box):
    entry = record_income(cashbox=usd_box, amount=USD_2K, reason="other")
    assert entry.currency == "USD"
    assert "$" in entry.display_amount or "USD" in entry.display_amount


# --- reasons ----------------------------------------------------------------


def test_a_movement_without_a_reason_is_refused(box):
    with pytest.raises(CashboxError) as exc:
        record_expense(cashbox=box, amount=UZS_800K)
    assert exc.value.code == "reason_required"


def test_an_unknown_reason_is_refused(box):
    with pytest.raises(CashboxError) as exc:
        record_expense(cashbox=box, amount=UZS_800K, reason="rocket_fuel")
    assert exc.value.code == "bad_reason"


def test_an_opening_balance_takes_the_system_reason(box):
    entry = set_opening_balance(cashbox=box, amount=UZS_5M)

    assert entry.reason.code == "opening"
    assert entry.reason.is_system is True


def test_a_reason_history_uses_cannot_be_deleted(box):
    entry = record_expense(cashbox=box, amount=UZS_800K, reason="fuel")

    with pytest.raises(ProtectedError), transaction.atomic():
        entry.reason.delete()


def test_the_reasons_catalogue_is_offered_through_the_api(api_client, team, leader, box):
    url = reverse("cashbox:reasons", kwargs={"team_pk": team.pk})
    rows = auth(api_client, leader).get(url).data
    codes = {row["code"] for row in rows}

    assert "fuel" in codes
    # The opening balance is the code's to post, not a person's to pick.
    assert "opening" not in codes


def test_a_movement_without_a_reason_is_refused_through_the_api(api_client, team, leader, box):
    response = auth(api_client, leader).post(
        entries_url(team, box), {"kind": "expense", "amount": UZS_800K}
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "reason_required"


def test_a_reason_is_bound_to_the_way_money_moves(box):
    """A salary is not a thing money arrives as."""
    with pytest.raises(CashboxError) as exc:
        record_income(cashbox=box, amount=UZS_5M, reason="salary")
    assert exc.value.code == "reason_direction"

    with pytest.raises(CashboxError) as exc:
        record_expense(cashbox=box, amount=UZS_5M, reason="investment")
    assert exc.value.code == "reason_direction"


def test_a_reason_that_runs_both_ways_takes_either(box):
    assert record_income(cashbox=box, amount=UZS_5M, reason="other").amount > 0
    assert record_expense(cashbox=box, amount=UZS_800K, reason="other").amount < 0


def test_reversing_an_income_keeps_its_money_in_reason(box):
    """The check is on what a person posts, not on what a correction writes.

    A reversal carries the original's reason against the opposite sign, so
    undoing money in *is* money out under a reason that only admits money in.
    Enforcing the direction on every row rather than on the choice would make
    a mistake impossible to correct.
    """
    entry = record_income(cashbox=box, amount=UZS_5M, reason="sales")
    reversal = reverse_entry(entry=entry, reason="Paid the wrong box")

    assert reversal.amount == -entry.amount
    assert reversal.reason.code == "sales"
    assert balance(box) == Money(0, "UZS")


def test_a_person_cannot_post_under_the_systems_own_reason(box):
    """Refused by the service, not only by the serializer's queryset.

    The service is what writes the row, so the rule belongs where a second
    caller cannot get around it.
    """
    with pytest.raises(CashboxError) as exc:
        record_income(cashbox=box, amount=UZS_5M, reason="opening")
    assert exc.value.code == "bad_reason"


def test_a_retired_reason_cannot_be_posted_under(box):
    reason = CashboxReason.objects.for_team(box.team).get(code="fuel")
    reason.is_active = False
    reason.save(update_fields=["is_active"])

    with pytest.raises(CashboxError) as exc:
        record_expense(cashbox=box, amount=UZS_800K, reason="fuel")
    assert exc.value.code == "bad_reason"


# --- a catalogue per team ---------------------------------------------------


def test_a_new_team_is_given_the_starting_catalogue(team):
    catalogue = CashboxReason.objects.for_team(team)

    assert catalogue.count() == len(SEED_REASONS)
    assert catalogue.get(code="salary").direction == "out"
    assert catalogue.get(code="sales").direction == "in"
    assert catalogue.get(code="other").direction == "both"


def test_two_teams_hold_their_own_rows_under_the_same_code(team, other_team):
    ours = CashboxReason.objects.for_team(team).get(code="fuel")
    theirs = CashboxReason.objects.for_team(other_team).get(code="fuel")

    assert ours.pk != theirs.pk
    # Renaming ours is not an edit to anybody else's book.
    ours.name = "Diesel"
    ours.save(update_fields=["name"])
    theirs.refresh_from_db()
    assert theirs.name == "Fuel and transport"


def test_a_reason_from_another_teams_catalogue_is_unknown_here(box, other_team):
    theirs = CashboxReason.objects.for_team(other_team).get(code="fuel")
    theirs.code = "their_own_fuel"
    theirs.save(update_fields=["code"])

    with pytest.raises(CashboxError) as exc:
        record_expense(cashbox=box, amount=UZS_800K, reason="their_own_fuel")
    assert exc.value.code == "bad_reason"


def test_seeding_a_team_twice_changes_nothing(team):
    before = CashboxReason.objects.for_team(team).get(code="fuel")
    before.name = "Diesel"
    before.save(update_fields=["name"])

    assert seed_reasons(team) == 0
    before.refresh_from_db()
    assert before.name == "Diesel"
    assert CashboxReason.objects.for_team(team).count() == len(SEED_REASONS)


def test_the_catalogue_can_be_asked_for_one_direction(api_client, team, leader, box):
    url = reverse("cashbox:reasons", kwargs={"team_pk": team.pk})

    incoming = {row["code"] for row in auth(api_client, leader).get(url, {"direction": "in"}).data}
    outgoing = {row["code"] for row in auth(api_client, leader).get(url, {"direction": "out"}).data}

    assert "sales" in incoming and "salary" not in incoming
    assert "salary" in outgoing and "sales" not in outgoing
    # A reason that runs both ways belongs in both answers.
    assert "other" in incoming and "other" in outgoing


def test_the_catalogue_is_only_this_teams(api_client, team, other_team, leader):
    CashboxReason.objects.for_team(other_team).filter(code="fuel").update(code="their_own_fuel")

    url = reverse("cashbox:reasons", kwargs={"team_pk": team.pk})
    codes = {row["code"] for row in auth(api_client, leader).get(url).data}

    assert "fuel" in codes
    assert "their_own_fuel" not in codes


def test_a_movement_in_the_wrong_direction_is_refused_through_the_api(
    api_client, team, leader, box
):
    response = auth(api_client, leader).post(
        entries_url(team, box), {"kind": "income", "amount": UZS_5M, "reason": "salary"}
    )

    assert response.status_code == 400
    assert response.data["error"]["code"] == "reason_direction"


# --- keeping the catalogue --------------------------------------------------


def reasons_url(team):
    return reverse("cashbox:reasons", kwargs={"team_pk": team.pk})


def reason_url(team, reason):
    return reverse("cashbox:reason-detail", kwargs={"team_pk": team.pk, "pk": reason.pk})


def test_a_leader_adds_a_reason_and_its_code_comes_from_its_name(team):
    reason = create_reason(team=team, name="Crane hire", direction="out")

    assert reason.code == "crane_hire"
    assert reason.direction == "out"
    # After everything already there, so it lands at the foot of the picker.
    assert reason.sort_order > CashboxReason.objects.for_team(team).get(code="other").sort_order


def test_a_new_reason_can_be_posted_under_at_once(team, box):
    create_reason(team=team, name="Crane hire", direction="out")
    entry = record_expense(cashbox=box, amount=UZS_800K, reason="crane_hire")

    assert entry.reason.name == "Crane hire"


def test_a_second_reason_of_the_same_name_is_refused(team):
    create_reason(team=team, name="Crane hire", direction="out")

    with pytest.raises(CashboxError) as exc:
        create_reason(team=team, name="Crane hire", direction="out")
    assert exc.value.code == "duplicate_reason"


def test_two_teams_may_each_add_a_reason_of_the_same_name(team, other_team):
    ours = create_reason(team=team, name="Crane hire", direction="out")
    theirs = create_reason(team=other_team, name="Crane hire", direction="out")

    assert ours.code == theirs.code == "crane_hire"
    assert ours.pk != theirs.pk


def test_a_name_with_nothing_to_slugify_is_refused(team):
    with pytest.raises(CashboxError) as exc:
        create_reason(team=team, name="!!!", direction="out")
    assert exc.value.code == "bad_code"


def test_a_reason_can_be_renamed_without_moving_its_history(team, box):
    entry = record_expense(cashbox=box, amount=UZS_800K, reason="fuel")
    reason = CashboxReason.objects.for_team(team).get(code="fuel")

    update_reason(reason=reason, name="Diesel")

    entry.refresh_from_db()
    # The row still quotes the same bucket; only what it is called changed.
    assert entry.reason.code == "fuel"
    assert entry.reason.name == "Diesel"


def test_narrowing_a_direction_leaves_the_rows_already_posted(team, box):
    entry = record_income(cashbox=box, amount=UZS_5M, reason="other")
    reason = CashboxReason.objects.for_team(team).get(code="other")

    update_reason(reason=reason, direction="out")

    entry.refresh_from_db()
    assert entry.amount > 0
    assert entry.reason.direction == "out"
    # From here on, though, it is money out only.
    with pytest.raises(CashboxError) as exc:
        record_income(cashbox=box, amount=UZS_5M, reason="other")
    assert exc.value.code == "reason_direction"


def test_the_systems_own_reason_cannot_be_edited(team):
    opening = CashboxReason.objects.for_team(team).get(code="opening")

    with pytest.raises(CashboxError) as exc:
        update_reason(reason=opening, name="Float")
    assert exc.value.code == "system_reason"


def test_a_leader_adds_a_reason_through_the_api(api_client, team, leader):
    response = auth(api_client, leader).post(
        reasons_url(team), {"name": "Crane hire", "direction": "out"}
    )

    assert response.status_code == 201
    assert response.data["code"] == "crane_hire"
    assert response.data["direction"] == "out"


def test_a_duplicate_reason_is_a_conflict_through_the_api(api_client, team, leader):
    create_reason(team=team, name="Crane hire", direction="out")

    response = auth(api_client, leader).post(
        reasons_url(team), {"name": "Crane hire", "direction": "out"}
    )

    assert response.status_code == 409
    assert response.data["error"]["code"] == "duplicate_reason"


def test_a_member_reaches_none_of_the_catalogue(api_client, team, member):
    """Cash is leader-only, so the catalogue is too — read as well as write.

    A member cannot see a box or a movement; a list of what the team spends
    money on would say much the same thing by another route.
    """
    assert auth(api_client, member).get(reasons_url(team)).status_code == 403

    response = auth(api_client, member).post(
        reasons_url(team), {"name": "Crane hire", "direction": "out"}
    )
    assert response.status_code == 403


def test_a_retired_reason_leaves_the_picker_and_can_come_back(api_client, team, leader):
    reason = create_reason(team=team, name="Crane hire", direction="out")

    auth(api_client, leader).patch(reason_url(team, reason), {"is_active": False})

    codes = {row["code"] for row in auth(api_client, leader).get(reasons_url(team)).data}
    assert "crane_hire" not in codes

    # Still listed when asked for, which is how it is brought back.
    retired = auth(api_client, leader).get(reasons_url(team), {"include_retired": "1"}).data
    assert "crane_hire" in {row["code"] for row in retired}

    auth(api_client, leader).patch(reason_url(team, reason), {"is_active": True})
    codes = {row["code"] for row in auth(api_client, leader).get(reasons_url(team)).data}
    assert "crane_hire" in codes


def test_there_is_no_delete_on_a_reason(api_client, team, leader):
    reason = create_reason(team=team, name="Crane hire", direction="out")

    response = auth(api_client, leader).delete(reason_url(team, reason))
    assert response.status_code == 405


def test_the_code_cannot_be_changed_through_the_api(api_client, team, leader):
    reason = create_reason(team=team, name="Crane hire", direction="out")

    auth(api_client, leader).patch(reason_url(team, reason), {"code": "something_else"})

    reason.refresh_from_db()
    assert reason.code == "crane_hire"


def test_another_teams_reason_is_not_reachable(api_client, team, other_team, leader):
    theirs = create_reason(team=other_team, name="Crane hire", direction="out")

    response = auth(api_client, leader).patch(
        reverse("cashbox:reason-detail", kwargs={"team_pk": team.pk, "pk": theirs.pk}),
        {"name": "Ours now"},
    )

    assert response.status_code == 404


def test_the_systems_own_reason_is_not_in_the_catalogue_a_leader_manages(api_client, team, leader):
    rows = auth(api_client, leader).get(reasons_url(team), {"include_retired": "1"}).data
    assert "opening" not in {row["code"] for row in rows}


@ENFORCED
def test_an_unpaid_team_reads_its_catalogue_but_cannot_change_it(api_client, team, leader):
    """The same line the rest of cash draws: reads stay outside the wall."""
    client = auth(api_client, leader)

    assert client.get(reasons_url(team)).status_code == 200

    response = client.post(reasons_url(team), {"name": "Crane hire", "direction": "out"})
    assert response.status_code == 402


# --- opening balances -------------------------------------------------------


def test_an_opening_balance_is_the_first_row_or_nothing(box):
    set_opening_balance(cashbox=box, amount=UZS_5M, occurred_on=date(2026, 1, 1))
    assert balance(box) == Money(UZS_5M, "UZS")

    with pytest.raises(CashboxError) as exc:
        set_opening_balance(cashbox=box, amount=UZS_800K)
    assert exc.value.code == "cashbox_not_empty"


# --- reversal ---------------------------------------------------------------


def test_a_reversal_posts_the_opposite_and_keeps_both(box, leader):
    entry = record_expense(cashbox=box, amount=UZS_800K, reason="materials")
    reversal = reverse_entry(entry=entry, actor=leader, reason="Wrong box")

    assert reversal.amount == UZS_800K
    assert reversal.reverses_id == entry.pk
    # The reason travels with it, so the report cancels in the same bucket.
    assert reversal.reason.code == "materials"
    assert balance(box) == Money(0, "UZS")
    assert CashboxEntry.objects.for_cashbox(box).count() == 2


def test_an_entry_is_reversed_once(box, leader):
    entry = record_income(cashbox=box, amount=UZS_5M, reason="other")
    reverse_entry(entry=entry, actor=leader)

    with pytest.raises(CashboxError) as exc:
        reverse_entry(entry=entry, actor=leader)
    assert exc.value.code == "already_reversed"


def test_a_reversal_cannot_itself_be_reversed(box, leader):
    entry = record_income(cashbox=box, amount=UZS_5M, reason="other")
    reversal = reverse_entry(entry=entry, actor=leader)

    with pytest.raises(CashboxError) as exc:
        reverse_entry(entry=reversal, actor=leader)
    assert exc.value.code == "already_reversal"


# --- closing ----------------------------------------------------------------


def test_a_box_holding_money_cannot_be_closed(box, leader):
    record_income(cashbox=box, amount=UZS_5M, reason="other")

    with pytest.raises(CashboxError) as exc:
        close_cashbox(cashbox=box, actor=leader)
    assert exc.value.code == "cashbox_not_empty"


def test_an_emptied_box_closes_and_keeps_its_history(box, leader):
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    record_expense(cashbox=box, amount=UZS_5M, reason="salary")

    close_cashbox(cashbox=box, actor=leader)
    box.refresh_from_db()

    assert box.is_closed
    assert box.closed_by == leader
    assert CashboxEntry.objects.for_cashbox(box).count() == 2


def test_a_closed_box_takes_no_new_rows(box, leader):
    close_cashbox(cashbox=box, actor=leader)
    with pytest.raises(CashboxError) as exc:
        record_income(cashbox=box, amount=UZS_5M, reason="other")
    assert exc.value.code == "cashbox_closed"


def test_a_closed_box_takes_no_reversal_either(box, leader):
    income = record_income(cashbox=box, amount=UZS_5M, reason="other")
    record_expense(cashbox=box, amount=UZS_5M, reason="salary")
    close_cashbox(cashbox=box, actor=leader)

    # It closed at zero; a reversal now would leave it holding -5M for good.
    with pytest.raises(CashboxError) as exc:
        reverse_entry(entry=income, actor=leader)
    assert exc.value.code == "cashbox_closed"
    assert balance(box) == Money(0, "UZS")


def test_a_payment_banked_in_a_closed_box_is_not_reversed_by_halves(
    api_client, team, box, client_obj, leader
):
    entry = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )
    record_expense(cashbox=box, amount=UZS_5M, reason="salary")
    close_cashbox(cashbox=box, actor=leader)

    url = reverse(
        "crm:ledger-reverse",
        kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "pk": entry.pk},
    )
    response = auth(api_client, leader).post(url, {"reason": "Cheque bounced"})

    assert response.status_code == 409
    assert response.data["error"]["code"] == "cashbox_closed"
    # Neither book moved: the ledger reversal went down with the drawer's.
    assert not entry.is_reversed
    assert LedgerEntry.objects.for_client(client_obj).count() == 1
    assert balance(box) == Money(0, "UZS")

    reopen_cashbox(cashbox=box)
    reverse_ledger_entry(entry=entry, actor=leader)
    assert balance(box) == Money(-UZS_5M, "UZS")


def test_a_closed_box_can_be_reopened(box, leader):
    close_cashbox(cashbox=box, actor=leader)
    reopen_cashbox(cashbox=box)
    box.refresh_from_db()

    assert not box.is_closed
    assert record_income(cashbox=box, amount=UZS_5M, reason="other").pk is not None


def test_the_currency_is_not_editable(box):
    updated = update_cashbox(cashbox=box, name="Site drawer", note="Ground floor")
    assert updated.name == "Site drawer"
    assert updated.currency == "UZS"
    # Not in the accepted fields at all: a caller that sends it is ignored
    # rather than silently restating every row underneath.
    update_cashbox(cashbox=box, currency="USD")
    box.refresh_from_db()
    assert box.currency == "UZS"


# --- reading it back --------------------------------------------------------


def test_a_statement_carries_a_running_balance(box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 3, 1))
    record_expense(cashbox=box, amount=UZS_800K, reason="other", occurred_on=date(2026, 3, 5))
    record_income(cashbox=box, amount=UZS_800K, reason="other", occurred_on=date(2026, 3, 9))

    rows = statement(box)
    assert [row["balance"].amount for row in rows] == [
        UZS_5M,
        UZS_5M - UZS_800K,
        UZS_5M,
    ]


def test_a_page_starts_where_the_last_one_ended(box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 2, 20))
    record_expense(cashbox=box, amount=UZS_800K, reason="other", occurred_on=date(2026, 3, 5))

    rows = statement(box, since=date(2026, 3, 1))
    assert len(rows) == 1
    # The March page opens on February's closing figure, not on zero.
    assert rows[0]["balance"] == Money(UZS_5M - UZS_800K, "UZS")


def test_currencies_are_reported_side_by_side_never_added(team, box, usd_box):
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    record_income(cashbox=usd_box, amount=USD_2K, reason="other")

    holdings = team_balances(team)
    assert holdings["UZS"] == Money(UZS_5M, "UZS")
    assert holdings["USD"] == Money(USD_2K, "USD")


def test_every_quoted_currency_is_present_even_at_zero(team, box):
    holdings = team_balances(team)
    assert set(holdings) == set(Currency.values)
    assert holdings["USD"] == Money(0, "USD")


def test_each_box_reports_its_own_position(team, box, bank_box):
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    record_income(cashbox=bank_box, amount=UZS_800K, reason="other")

    positions = {row["cashbox"].name: row for row in cashbox_positions(team)}
    assert positions["Main cash"]["balance"] == Money(UZS_5M, "UZS")
    assert positions["Bank"]["balance"] == Money(UZS_800K, "UZS")
    assert positions["Main cash"]["movements"] == 1


def test_categories_report_in_and_out_separately(team, box):
    # "Other" is the seeded reason that genuinely runs both ways, which is what
    # this is about: one bucket that took money in and paid money out.
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    record_expense(cashbox=box, amount=UZS_5M, reason="other")

    row = next(r for r in reason_totals(team, currency="UZS") if r["reason"] == "other")
    # Netting these to zero would say nothing happened. Something did.
    assert row["incoming"] == Money(UZS_5M, "UZS")
    assert row["outgoing"] == Money(UZS_5M, "UZS")
    assert row["net"] == Money(0, "UZS")
    assert row["movements"] == 2


def test_a_reason_report_is_per_currency(team, box, usd_box):
    record_expense(cashbox=box, amount=UZS_800K, reason="fuel")
    record_expense(cashbox=usd_box, amount=USD_2K, reason="fuel")

    uzs = next(r for r in reason_totals(team, currency="UZS") if r["reason"] == "fuel")
    usd = next(r for r in reason_totals(team, currency="USD") if r["reason"] == "fuel")
    assert uzs["outgoing"] == Money(UZS_800K, "UZS")
    assert usd["outgoing"] == Money(USD_2K, "USD")


# --- the shape of it over time ----------------------------------------------


def test_a_series_buckets_by_month_and_carries_the_running_balance(team, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 1, 10))
    record_expense(cashbox=box, amount=UZS_800K, reason="fuel", occurred_on=date(2026, 2, 5))

    series = balance_series(
        team, currency="UZS", since=date(2026, 1, 1), until=date(2026, 2, 28), interval="month"
    )

    assert series["opening"] == 0
    assert [b["period"] for b in series["buckets"]] == ["2026-01", "2026-02"]
    january, february = series["buckets"]
    assert january["incoming"] == UZS_5M
    assert january["outgoing"] == 0
    assert january["balance"] == UZS_5M
    assert february["outgoing"] == UZS_800K
    assert february["balance"] == UZS_5M - UZS_800K


def test_a_series_fills_the_quiet_buckets(team, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 1, 10))
    record_expense(cashbox=box, amount=UZS_800K, reason="fuel", occurred_on=date(2026, 3, 5))

    series = balance_series(team, currency="UZS", interval="month")

    # A month nothing happened in is a flat point, not a gap.
    assert [b["period"] for b in series["buckets"]] == ["2026-01", "2026-02", "2026-03"]
    february = series["buckets"][1]
    assert february["movements"] == 0
    assert february["balance"] == UZS_5M


def test_a_series_opens_where_the_asked_for_range_does(team, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 1, 10))
    record_expense(cashbox=box, amount=UZS_800K, reason="fuel", occurred_on=date(2026, 2, 5))

    series = balance_series(team, currency="UZS", since=date(2026, 2, 1), interval="month")

    assert series["opening"] == UZS_5M
    assert [b["period"] for b in series["buckets"]] == ["2026-02"]
    assert series["buckets"][0]["balance"] == UZS_5M - UZS_800K


def test_a_series_can_be_bucketed_by_day_and_week(team, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 2, 3))
    record_expense(cashbox=box, amount=UZS_800K, reason="fuel", occurred_on=date(2026, 2, 9))

    daily = balance_series(
        team, currency="UZS", since=date(2026, 2, 3), until=date(2026, 2, 9), interval="day"
    )
    assert len(daily["buckets"]) == 7

    # The 3rd is a Tuesday and the 9th a Monday, so they are two weeks apart
    # starting on the Monday before each.
    weekly = balance_series(
        team, currency="UZS", since=date(2026, 2, 3), until=date(2026, 2, 9), interval="week"
    )
    assert [b["period"] for b in weekly["buckets"]] == ["2026-02-02", "2026-02-09"]
    assert weekly["buckets"][0]["incoming"] == UZS_5M
    assert weekly["buckets"][1]["outgoing"] == UZS_800K


def test_a_series_is_one_currency_and_can_narrow_to_one_box(team, box, bank_box, usd_box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 2, 3))
    record_income(cashbox=bank_box, amount=UZS_800K, reason="other", occurred_on=date(2026, 2, 3))
    record_income(cashbox=usd_box, amount=USD_2K, reason="other", occurred_on=date(2026, 2, 3))

    all_boxes = balance_series(team, currency="UZS", interval="month")
    assert all_boxes["buckets"][0]["incoming"] == UZS_5M + UZS_800K

    just_bank = balance_series(team, currency="UZS", interval="month", cashbox=bank_box)
    assert just_bank["buckets"][0]["incoming"] == UZS_800K


def test_a_series_refuses_an_unknown_interval(team):
    with pytest.raises(CashboxError) as excinfo:
        balance_series(team, currency="UZS", interval="fortnight")

    assert excinfo.value.code == "bad_interval"


# --- where the two books meet -----------------------------------------------


def test_a_payment_lowers_the_debt_and_raises_the_drawer(box, client_obj, leader):
    entry = record_payment(
        client=client_obj,
        amount=UZS_5M,
        currency="UZS",
        actor=leader,
        cashbox=box,
    )

    banked = CashboxEntry.objects.get(source_ledger_entry=entry)
    # One event, two books, opposite signs.
    assert entry.amount == -UZS_5M
    assert banked.amount == UZS_5M
    assert banked.reason.code == "client_payment"
    assert banked.counterparty == client_obj.name
    assert balance(box) == Money(UZS_5M, "UZS")


def test_a_payment_reaches_a_box_once(box, client_obj, leader):
    entry = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )
    with pytest.raises(CashboxError) as exc:
        bank_client_payment(cashbox=box, ledger_entry=entry, actor=leader)
    assert exc.value.code == "already_banked"


def test_a_payment_banked_in_the_wrong_box_can_be_moved_to_the_right_one(
    box, bank_box, client_obj, leader
):
    entry = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )
    reverse_entry(entry=entry.cashbox_entries.get(), actor=leader, reason="Wrong drawer")

    rebanked = bank_client_payment(cashbox=bank_box, ledger_entry=entry, actor=leader)

    assert balance(box) == Money(0, "UZS")
    assert balance(bank_box) == Money(UZS_5M, "UZS")
    assert entry.banked_entry == rebanked
    # And it is still in one box only.
    with pytest.raises(CashboxError) as exc:
        bank_client_payment(cashbox=box, ledger_entry=entry, actor=leader)
    assert exc.value.code == "already_banked"


def test_reversing_a_rebanked_payment_empties_the_box_it_is_in_now(
    box, bank_box, client_obj, leader
):
    entry = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )
    reverse_entry(entry=entry.cashbox_entries.get(), actor=leader)
    bank_client_payment(cashbox=bank_box, ledger_entry=entry, actor=leader)

    reverse_ledger_entry(entry=entry, actor=leader, reason="Cheque bounced")

    assert balance(box) == Money(0, "UZS")
    assert balance(bank_box) == Money(0, "UZS")


def test_a_payment_cannot_go_into_another_team_s_box(client_obj, other_team, outsider, leader):
    theirs = create_cashbox(team=other_team, actor=outsider, name="Their cash")

    with pytest.raises(CrmError) as exc:
        record_payment(
            client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=theirs
        )
    assert exc.value.code == "wrong_team"
    # The ledger row goes with it: the caller asked for one event, not half.
    assert not LedgerEntry.objects.for_client(client_obj).exists()


def test_a_payment_cannot_go_into_a_box_of_another_currency(usd_box, client_obj, leader):
    with pytest.raises(CrmError) as exc:
        record_payment(
            client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=usd_box
        )
    assert exc.value.code == "currency_mismatch"
    assert not LedgerEntry.objects.for_client(client_obj).exists()


def test_only_a_payment_can_be_banked(box, client_obj, leader):
    from apps.crm.ledger import record_entry as record_ledger_entry

    charge = record_ledger_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=UZS_5M,
        currency="UZS",
        actor=leader,
    )
    with pytest.raises(CashboxError) as exc:
        bank_client_payment(cashbox=box, ledger_entry=charge, actor=leader)
    assert exc.value.code == "not_a_payment"


def test_reversing_a_banked_payment_empties_the_drawer_too(box, client_obj, leader):
    entry = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )
    reverse_ledger_entry(entry=entry, actor=leader, reason="Cheque bounced")

    # The debt is back, and so is the empty drawer.
    assert LedgerEntry.objects.for_client(client_obj).in_currency("UZS").balance() == 0
    assert balance(box) == Money(0, "UZS")
    assert CashboxEntry.objects.for_cashbox(box).count() == 2


def test_a_payment_without_a_box_touches_no_cashbox(box, client_obj, leader):
    record_payment(client=client_obj, amount=UZS_5M, currency="UZS", actor=leader)
    assert not CashboxEntry.objects.for_cashbox(box).exists()


# --- the API ----------------------------------------------------------------


def test_a_member_cannot_see_the_cashbox(api_client, team, member, box):
    assert auth(api_client, member).get(boxes_url(team)).status_code == 403


def test_an_outsider_gets_404(api_client, team, outsider, box):
    assert auth(api_client, outsider).get(boxes_url(team)).status_code == 404


def test_a_box_from_another_team_is_not_reachable(api_client, team, leader, other_team, outsider):
    theirs = create_cashbox(team=other_team, actor=outsider, name="Their cash")
    assert auth(api_client, leader).get(box_url(team, theirs)).status_code == 404


def test_the_leader_opens_a_box_and_moves_money(api_client, team, leader):
    client = auth(api_client, leader)

    created = client.post(boxes_url(team), {"name": "Site drawer", "kind": "cash"})
    assert created.status_code == 201
    assert created.data["balance"] == 0

    box_id = created.data["id"]
    url = reverse("cashbox:entry-list", kwargs={"team_pk": team.pk, "cashbox_pk": box_id})

    posted = client.post(
        url,
        {"kind": "expense", "amount": UZS_800K, "reason": "fuel", "counterparty": "Lukoil"},
    )
    assert posted.status_code == 201
    assert posted.data["amount"] == -UZS_800K
    assert posted.data["direction"] == "out"

    listed = client.get(boxes_url(team)).data["results"]
    assert listed[0]["balance"] == -UZS_800K


def test_the_cashbox_offers_no_edit_and_no_delete_of_a_row(api_client, team, leader, box):
    entry = record_income(cashbox=box, amount=UZS_5M, reason="other")
    url = reverse(
        "cashbox:entry-detail",
        kwargs={"team_pk": team.pk, "cashbox_pk": box.pk, "pk": entry.pk},
    )
    client = auth(api_client, leader)

    assert client.put(url, {"amount": 1}).status_code == 405
    assert client.patch(url, {"amount": 1}).status_code == 405
    assert client.delete(url).status_code == 405


def test_reversing_through_the_api(api_client, team, leader, box):
    entry = record_expense(cashbox=box, amount=UZS_800K, reason="fuel")
    url = reverse(
        "cashbox:entry-reverse",
        kwargs={"team_pk": team.pk, "cashbox_pk": box.pk, "pk": entry.pk},
    )
    response = auth(api_client, leader).post(url, {"reason": "Paid from the bank instead"})

    assert response.status_code == 201
    assert response.data["amount"] == UZS_800K
    assert balance(box) == Money(0, "UZS")


def test_banking_a_payment_through_the_api(api_client, team, leader, box, client_obj):
    entry = record_payment(client=client_obj, amount=UZS_5M, currency="UZS", actor=leader)
    url = reverse("cashbox:entry-bank-payment", kwargs={"team_pk": team.pk, "cashbox_pk": box.pk})
    response = auth(api_client, leader).post(url, {"ledger_entry_id": str(entry.pk)})

    assert response.status_code == 201
    assert response.data["amount"] == UZS_5M
    assert response.data["source_ledger_entry"] == entry.pk


def test_the_client_ledger_banks_a_payment_in_the_same_request(
    api_client, team, leader, box, client_obj
):
    url = reverse("crm:ledger-list", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk})
    response = auth(api_client, leader).post(
        url, {"kind": "payment", "amount": UZS_5M, "cashbox_id": str(box.pk)}
    )

    assert response.status_code == 201, response.data
    assert response.data["is_banked"] is True
    assert balance(box) == Money(UZS_5M, "UZS")


def test_the_client_ledger_refuses_a_box_it_cannot_bank_into(
    api_client, team, leader, box, client_obj, other_team, outsider
):
    url = reverse("crm:ledger-list", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk})
    theirs = create_cashbox(team=other_team, actor=outsider, name="Their cash")
    client = auth(api_client, leader)

    # Another team's box does not exist, as far as this team can tell.
    response = client.post(url, {"kind": "payment", "amount": "100", "cashbox_id": str(theirs.pk)})
    assert response.status_code == 404

    # A charge moves no money into a drawer.
    response = client.post(url, {"kind": "charge", "amount": "100", "cashbox_id": str(box.pk)})
    assert response.status_code == 400

    # A closed box takes the ledger row down with it: one event, not half.
    close_cashbox(cashbox=box, actor=leader)
    response = client.post(url, {"kind": "payment", "amount": "100", "cashbox_id": str(box.pk)})
    assert response.status_code == 409
    assert response.data["error"]["code"] == "cashbox_closed"
    assert not LedgerEntry.objects.for_client(client_obj).exists()


def test_banking_the_same_payment_twice_is_a_conflict(api_client, team, leader, box, client_obj):
    entry = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )
    url = reverse("cashbox:entry-bank-payment", kwargs={"team_pk": team.pk, "cashbox_pk": box.pk})
    response = auth(api_client, leader).post(url, {"ledger_entry_id": str(entry.pk)})

    assert response.status_code == 409
    assert response.data["error"]["code"] == "already_banked"


def test_a_reversed_payment_cannot_be_banked(api_client, team, leader, box, client_obj):
    entry = record_payment(client=client_obj, amount=UZS_5M, currency="UZS", actor=leader)
    reverse_ledger_entry(entry=entry, actor=leader, reason="Cheque bounced")

    url = reverse("cashbox:entry-bank-payment", kwargs={"team_pk": team.pk, "cashbox_pk": box.pk})
    response = auth(api_client, leader).post(url, {"ledger_entry_id": str(entry.pk)})

    # The ledger says the money never came; the drawer must not say otherwise.
    assert response.status_code == 409
    assert response.data["error"]["code"] == "payment_reversed"
    assert balance(box) == Money(0, "UZS")


def test_the_summary_reports_every_currency_and_every_box(api_client, team, leader, box, usd_box):
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    record_income(cashbox=usd_box, amount=USD_2K, reason="other")

    data = auth(api_client, leader).get(summary_url(team)).data
    holdings = {row["currency"]: row["balance"] for row in data["holdings"]}

    assert holdings == {"UZS": UZS_5M, "USD": USD_2K}
    assert {row["name"] for row in data["cashboxes"]} == {"Main cash", "USD safe"}


def test_the_statement_endpoint_opens_on_the_previous_balance(api_client, team, leader, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 2, 20))
    record_expense(cashbox=box, amount=UZS_800K, reason="other", occurred_on=date(2026, 3, 5))

    url = reverse("cashbox:cashbox-statement", kwargs={"team_pk": team.pk, "pk": box.pk})
    data = auth(api_client, leader).get(url, {"since": "2026-03-01"}).data

    assert data["opening"] == UZS_5M
    assert data["closing"] == UZS_5M - UZS_800K
    assert len(data["rows"]) == 1


def test_a_malformed_date_is_a_400_not_a_500(api_client, team, leader, box):
    url = reverse("cashbox:cashbox-statement", kwargs={"team_pk": team.pk, "pk": box.pk})
    response = auth(api_client, leader).get(url, {"since": "last tuesday"})

    assert response.status_code == 400
    assert response.data["error"]["code"] == "bad_date"


def test_the_reason_report_through_the_api(api_client, team, leader, box):
    record_expense(cashbox=box, amount=UZS_800K, reason="salary")
    url = reverse("cashbox:report", kwargs={"team_pk": team.pk})

    rows = auth(api_client, leader).get(url, {"currency": "UZS"}).data
    salary = next(row for row in rows if row["reason"] == "salary")

    assert salary["outgoing"] == UZS_800K
    assert salary["incoming"] == 0


def test_the_series_through_the_api(api_client, team, leader, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other", occurred_on=date(2026, 1, 10))
    url = reverse("cashbox:report-series", kwargs={"team_pk": team.pk})

    data = auth(api_client, leader).get(url, {"currency": "UZS", "interval": "month"}).data

    assert data["currency"] == "UZS"
    assert data["interval"] == "month"
    assert data["buckets"][0]["period"] == "2026-01"
    assert data["buckets"][0]["incoming"] == UZS_5M


def test_the_series_refuses_a_bad_interval_through_the_api(api_client, team, leader):
    url = reverse("cashbox:report-series", kwargs={"team_pk": team.pk})
    response = auth(api_client, leader).get(url, {"interval": "fortnight"})

    assert response.status_code == 400
    assert response.data["error"]["code"] == "bad_interval"


def test_a_member_cannot_read_the_series(api_client, team, member, box):
    url = reverse("cashbox:report-series", kwargs={"team_pk": team.pk})
    assert auth(api_client, member).get(url).status_code == 403


def test_closing_a_box_that_still_holds_money_is_a_conflict(api_client, team, leader, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    response = auth(api_client, leader).delete(box_url(team, box))

    assert response.status_code == 409
    assert response.data["error"]["code"] == "cashbox_not_empty"


def test_closed_boxes_are_out_of_the_list_but_still_reachable(api_client, team, leader, box):
    close_cashbox(cashbox=box, actor=leader)
    client = auth(api_client, leader)

    assert client.get(boxes_url(team)).data["results"] == []
    assert len(client.get(boxes_url(team), {"include_closed": "true"}).data["results"]) == 1
    assert client.get(box_url(team, box)).status_code == 200


def test_reopening_through_the_api(api_client, team, leader, box):
    close_cashbox(cashbox=box, actor=leader)
    url = reverse("cashbox:cashbox-reopen", kwargs={"team_pk": team.pk, "pk": box.pk})

    response = auth(api_client, leader).post(url)
    assert response.status_code == 200
    assert response.data["is_closed"] is False


# --- the paywall ------------------------------------------------------------


@ENFORCED
def test_an_unpaid_team_still_reads_its_own_books(api_client, team, leader, box):
    record_income(cashbox=box, amount=UZS_5M, reason="other")
    client = auth(api_client, leader)

    assert client.get(boxes_url(team)).status_code == 200
    assert client.get(summary_url(team)).status_code == 200


@ENFORCED
def test_an_unpaid_team_cannot_post_new_movements(api_client, team, leader, box):
    response = auth(api_client, leader).post(
        entries_url(team, box), {"kind": "expense", "amount": UZS_800K}
    )
    assert response.status_code == 402


@ENFORCED
def test_a_paid_team_posts_movements(api_client, team, leader, box, plan):
    invoice = subscribe(team=team, plan=plan, actor=leader)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-cashbox")

    response = auth(api_client, leader).post(
        entries_url(team, box), {"kind": "expense", "amount": UZS_800K, "reason": "fuel"}
    )
    assert response.status_code == 201


# --- scoping ----------------------------------------------------------------


def test_a_box_belongs_to_exactly_one_team(team, other_team, leader, outsider):
    ours = create_cashbox(team=team, actor=leader, name="Shared name")
    theirs = create_cashbox(team=other_team, actor=outsider, name="Shared name")

    # The same name in two teams is fine; the rows never mix.
    record_income(cashbox=ours, amount=UZS_5M, reason="other")
    assert Cashbox.objects.for_team(team).count() == 1
    assert balance(theirs) == Money(0, "UZS")


def test_the_ledger_says_whether_a_payment_is_already_banked(
    api_client, team, leader, box, client_obj
):
    loose = record_payment(client=client_obj, amount=UZS_800K, currency="UZS", actor=leader)
    banked = record_payment(
        client=client_obj, amount=UZS_5M, currency="UZS", actor=leader, cashbox=box
    )

    url = reverse("crm:ledger-list", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk})
    rows = {row["id"]: row for row in auth(api_client, leader).get(url).data["results"]}

    # Without this an interface offers "put it in the drawer" on a row that is
    # already there — a button that can only answer 409.
    assert rows[str(banked.pk)]["is_banked"] is True
    assert rows[str(loose.pk)]["is_banked"] is False

    # Taken back out of the box, it is free to bank again — the button returns.
    reverse_entry(entry=banked.cashbox_entries.get(), actor=leader)
    rows = {row["id"]: row for row in auth(api_client, leader).get(url).data["results"]}
    assert rows[str(banked.pk)]["is_banked"] is False
