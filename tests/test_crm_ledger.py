"""The client ledger: one table, two currencies, and no way to rewrite it."""

from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Plan
from apps.billing.money import Money
from apps.billing.services import mark_invoice_paid, subscribe
from apps.crm.ledger import (
    add_installment,
    balances,
    cancel_installment,
    cancel_schedule,
    client_summary,
    create_schedule,
    generate_installments,
    post_due_installments,
    post_installment,
    record_entry,
    record_payment,
    reverse_entry,
    schedule_progress,
    statement,
    update_installment,
    update_schedule,
)
from apps.crm.models import (
    Currency,
    LedgerEntry,
    LedgerEntryKind,
    LedgerImmutable,
    ScheduledPayment,
)
from apps.crm.services import CrmError, create_client
from apps.teams.roles import LEDGER_MANAGE, LEDGER_VIEW, Role, capabilities_for, role_can
from apps.teams.services import add_member_by_phone, create_team

User = get_user_model()
pytestmark = pytest.mark.django_db

LEADER_PHONE = "+998901112233"
MEMBER_PHONE = "+998902223344"
OUTSIDER_PHONE = "+998903334455"

# 15 000 000.00 so'm, in minor units. A villa's first instalment.
UZS_15M = 1_500_000_000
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
def client_obj(team, leader):
    return create_client(team=team, actor=leader, name="Nurafshon Qurilish")


@pytest.fixture
def other_client(team, leader):
    return create_client(team=team, actor=leader, name="Boshqa Mijoz")


@pytest.fixture
def schedule(client_obj, leader):
    """Three months of the 2026 season, in so'm."""
    return create_schedule(
        client=client_obj,
        actor=leader,
        title="Villa contract",
        starts_on=date(2026, 3, 1),
        ends_on=date(2026, 5, 31),
    )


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


def auth(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def ledger_url(team, client):
    return reverse("crm:ledger-list", kwargs={"team_pk": team.pk, "client_pk": client.pk})


def balance_url(team, client):
    return reverse("crm:client-balance", kwargs={"team_pk": team.pk, "client_pk": client.pk})


def schedules_url(team, client):
    return reverse("crm:schedule-list", kwargs={"team_pk": team.pk, "client_pk": client.pk})


# --- capabilities -----------------------------------------------------------


def test_only_the_leader_touches_client_money():
    assert role_can(Role.LEADER, LEDGER_VIEW)
    assert role_can(Role.LEADER, LEDGER_MANAGE)
    assert LEDGER_VIEW not in capabilities_for(Role.MEMBER)
    assert LEDGER_MANAGE not in capabilities_for(Role.MEMBER)


# --- what the database refuses to store -------------------------------------


def test_a_payment_that_raises_a_balance_is_not_storable(client_obj):
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            client=client_obj,
            kind=LedgerEntryKind.PAYMENT,
            amount=UZS_15M,  # positive: would mean paying made them owe more
            currency=Currency.UZS,
            occurred_on=date(2026, 3, 1),
        )


def test_a_charge_that_lowers_a_balance_is_not_storable(client_obj):
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            client=client_obj,
            kind=LedgerEntryKind.CHARGE,
            amount=-UZS_15M,
            currency=Currency.UZS,
            occurred_on=date(2026, 3, 1),
        )


def test_a_zero_entry_is_not_storable(client_obj):
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            client=client_obj,
            kind=LedgerEntryKind.REVERSAL,
            amount=0,
            currency=Currency.UZS,
            occurred_on=date(2026, 3, 1),
        )


def test_a_reversal_must_name_what_it_reverses(client_obj):
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(
            client=client_obj,
            kind=LedgerEntryKind.REVERSAL,
            amount=UZS_15M,
            currency=Currency.UZS,
            occurred_on=date(2026, 3, 1),
        )


def test_the_ledger_is_append_only(client_obj, leader):
    entry = record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=UZS_15M,
        currency=Currency.UZS,
        actor=leader,
    )
    entry.amount = 1
    with pytest.raises(LedgerImmutable):
        entry.save()


def test_one_amount_per_date(schedule):
    add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    with pytest.raises(IntegrityError), transaction.atomic():
        ScheduledPayment.objects.create(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)


def test_an_instalment_amount_is_positive(schedule):
    with pytest.raises(IntegrityError), transaction.atomic():
        ScheduledPayment.objects.create(schedule=schedule, due_on=date(2026, 3, 1), amount=0)


# --- schedules --------------------------------------------------------------


def test_a_schedule_ends_after_it_starts(client_obj, leader):
    with pytest.raises(CrmError) as exc:
        create_schedule(
            client=client_obj,
            actor=leader,
            starts_on=date(2026, 5, 1),
            ends_on=date(2026, 3, 1),
        )
    assert exc.value.code == "bad_range"


def test_a_date_outside_the_range_is_refused(schedule):
    with pytest.raises(CrmError) as exc:
        add_installment(schedule=schedule, due_on=date(2026, 6, 15), amount=UZS_15M)
    assert exc.value.code == "outside_range"


def test_the_range_cannot_shrink_past_its_own_instalments(schedule):
    add_installment(schedule=schedule, due_on=date(2026, 5, 1), amount=UZS_15M)
    with pytest.raises(CrmError) as exc:
        update_schedule(schedule=schedule, ends_on=date(2026, 4, 1))
    assert exc.value.code == "range_excludes_installments"


def test_generate_splits_a_total_exactly(schedule):
    total = 10_000_000
    installments = generate_installments(schedule=schedule, total=total, cadence="monthly")

    assert [i.due_on for i in installments] == [
        date(2026, 3, 1),
        date(2026, 4, 1),
        date(2026, 5, 1),
    ]
    # The last instalment absorbs the remainder, so the parts add back exactly.
    assert [i.amount for i in installments] == [3_333_333, 3_333_333, 3_333_334]
    assert sum(i.amount for i in installments) == total


def test_generate_can_use_a_weekly_cadence_and_a_count(schedule):
    installments = generate_installments(
        schedule=schedule, total=4_000_000, cadence="weekly", count=4
    )
    assert len(installments) == 4
    assert installments[1].due_on - installments[0].due_on == timedelta(days=7)


def test_generate_refuses_a_count_that_does_not_fit(schedule):
    with pytest.raises(CrmError) as exc:
        generate_installments(schedule=schedule, total=100_000_000, cadence="monthly", count=12)
    assert exc.value.code == "range_too_short"


def test_generate_refuses_to_run_twice(schedule):
    generate_installments(schedule=schedule, total=9_000_000, cadence="monthly")
    with pytest.raises(CrmError) as exc:
        generate_installments(schedule=schedule, total=9_000_000, cadence="monthly")
    assert exc.value.code == "schedule_not_empty"


def test_a_cancelled_plan_can_be_generated_again(schedule):
    first = generate_installments(schedule=schedule, total=9_000_000, cadence="monthly")
    for installment in first:
        cancel_installment(installment=installment)

    # Same dates, a new total: the cancelled rows stay, but plan nothing.
    second = generate_installments(schedule=schedule, total=12_000_000, cadence="monthly")

    assert [i.due_on for i in second] == [i.due_on for i in first]
    assert sum(i.amount for i in second) == 12_000_000
    assert schedule.installments.count() == len(first) * 2


def test_a_cancelled_instalment_gives_up_its_date(schedule):
    wrong = add_installment(schedule=schedule, due_on=schedule.starts_on, amount=5_000_000)
    cancel_installment(installment=wrong)

    right = add_installment(schedule=schedule, due_on=schedule.starts_on, amount=4_000_000)
    assert right.pk != wrong.pk

    # And only the live one holds it.
    with pytest.raises(CrmError) as exc:
        add_installment(schedule=schedule, due_on=schedule.starts_on, amount=1)
    assert exc.value.code == "duplicate_due_date"


def test_moving_an_instalment_onto_a_cancelled_one_s_date_is_allowed(schedule):
    later = schedule.starts_on + timedelta(days=10)
    cancelled = add_installment(schedule=schedule, due_on=later, amount=1_000_000)
    cancel_installment(installment=cancelled)
    moving = add_installment(schedule=schedule, due_on=schedule.starts_on, amount=2_000_000)

    moved = update_installment(installment=moving, due_on=later)
    assert moved.due_on == later


def test_two_live_instalments_cannot_share_a_date_in_the_database(schedule):
    add_installment(schedule=schedule, due_on=schedule.starts_on, amount=1_000_000)
    with pytest.raises(IntegrityError), transaction.atomic():
        ScheduledPayment.objects.create(
            schedule=schedule, due_on=schedule.starts_on, amount=2_000_000
        )


def test_monthly_dates_do_not_walk_backwards_from_a_long_month(client_obj, leader):
    schedule = create_schedule(
        client=client_obj,
        actor=leader,
        starts_on=date(2026, 1, 31),
        ends_on=date(2026, 4, 30),
    )
    installments = generate_installments(schedule=schedule, total=4_000_000, cadence="monthly")
    # February clamps to the 28th, and March returns to the 31st rather than
    # staying there for the rest of the year.
    assert [i.due_on for i in installments] == [
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
        date(2026, 4, 30),
    ]


# --- posting ----------------------------------------------------------------


def test_posting_an_instalment_writes_one_charge(schedule, leader):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    entry = post_installment(installment=installment, actor=leader)

    installment.refresh_from_db()
    assert installment.posted_entry_id == entry.pk
    assert entry.kind == LedgerEntryKind.CHARGE
    assert entry.amount == UZS_15M
    assert entry.occurred_on == date(2026, 3, 1)
    assert balances(schedule.client)["UZS"].amount == UZS_15M


def test_an_instalment_is_posted_at_most_once(schedule, leader):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    post_installment(installment=installment, actor=leader)

    installment.refresh_from_db()
    with pytest.raises(CrmError) as exc:
        post_installment(installment=installment, actor=leader)
    assert exc.value.code == "already_posted"
    assert LedgerEntry.objects.filter(client=schedule.client).count() == 1


def test_a_posted_instalment_cannot_be_edited(schedule, leader):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    post_installment(installment=installment, actor=leader)
    installment.refresh_from_db()

    with pytest.raises(CrmError) as exc:
        update_installment(installment=installment, amount=1)
    assert exc.value.code == "already_posted"

    with pytest.raises(CrmError) as exc:
        cancel_installment(installment=installment)
    assert exc.value.code == "already_posted"


def test_a_plan_is_not_a_balance(schedule, client_obj):
    generate_installments(schedule=schedule, total=9_000_000, cadence="monthly")
    # Three instalments agreed, nothing posted: the client owes nothing yet.
    assert balances(client_obj)["UZS"].amount == 0


def test_the_sweep_posts_what_is_due_and_skips_the_rest(client_obj, leader):
    today = timezone.localdate()
    schedule = create_schedule(
        client=client_obj,
        actor=leader,
        starts_on=today - timedelta(days=30),
        ends_on=today + timedelta(days=30),
    )
    add_installment(schedule=schedule, due_on=today - timedelta(days=1), amount=1_000_000)
    add_installment(schedule=schedule, due_on=today, amount=2_000_000)
    add_installment(schedule=schedule, due_on=today + timedelta(days=1), amount=4_000_000)

    posted = post_due_installments()
    assert len(posted) == 2
    assert balances(client_obj)["UZS"].amount == 3_000_000

    # Running it again posts nothing twice.
    assert post_due_installments() == []
    assert balances(client_obj)["UZS"].amount == 3_000_000


def test_the_sweep_leaves_an_archived_client_until_it_is_restored(schedule, leader, client_obj):
    from apps.crm.services import archive_client, restore_client

    due = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    archive_client(client=client_obj, actor=leader)

    # Nobody sees this client in the list, so nothing piles up on it.
    assert post_due_installments(today=date(2026, 4, 1)) == []
    assert balances(client_obj)["UZS"].amount == 0

    # Brought back, it catches up — on the date the charge fell due.
    client_obj.refresh_from_db()
    restore_client(client=client_obj)
    [charge] = post_due_installments(today=date(2026, 4, 1))
    assert charge.occurred_on == date(2026, 3, 1)
    assert charge.installment_id == due.pk

    # Posting by hand ignores the archive: that is a deliberate act.
    later = add_installment(schedule=schedule, due_on=date(2026, 3, 15), amount=UZS_15M)
    archive_client(client=client_obj, actor=leader)
    post_installment(installment=later, actor=leader)
    assert balances(client_obj)["UZS"].amount == 2 * UZS_15M


def test_cancelling_a_schedule_leaves_posted_charges_alone(schedule, leader, client_obj):
    first = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    add_installment(schedule=schedule, due_on=date(2026, 4, 1), amount=UZS_15M)
    post_installment(installment=first, actor=leader)

    cancel_schedule(schedule=schedule, actor=leader)

    # The charge raised is money the client was billed; only the plan stops.
    assert balances(client_obj)["UZS"].amount == UZS_15M
    assert schedule.installments.filter(cancelled_at__isnull=False).count() == 1


# --- payments ---------------------------------------------------------------


def test_paying_an_unposted_instalment_posts_its_charge_first(schedule, leader, client_obj):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)

    record_payment(
        client=client_obj,
        amount=UZS_15M,
        currency=Currency.UZS,
        occurred_on=date(2026, 3, 1),
        method="bank_transfer",
        reference="TX-9001",
        installment=installment,
        actor=leader,
    )

    # Charge and payment both on the ledger, netting to nothing owed.
    assert LedgerEntry.objects.filter(client=client_obj).count() == 2
    assert balances(client_obj)["UZS"].amount == 0

    installment.refresh_from_db()
    assert installment.is_posted


def test_a_payment_racing_the_post_of_its_instalment_still_lands(schedule, leader, client_obj):
    # The caller read the instalment while it was still a plan...
    stale = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    # ...and the cron sweep posted it before the payment took the lock.
    post_installment(installment=ScheduledPayment.objects.get(pk=stale.pk))
    assert not stale.is_posted

    record_payment(
        client=client_obj,
        amount=UZS_15M,
        currency=Currency.UZS,
        installment=stale,
        actor=leader,
    )

    # One charge, not two, and the payment against it.
    kinds = sorted(LedgerEntry.objects.filter(client=client_obj).values_list("kind", flat=True))
    assert kinds == ["charge", "payment"]
    assert balances(client_obj)["UZS"].amount == 0


def test_a_part_payment_leaves_the_rest_outstanding(schedule, leader, client_obj):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    record_payment(
        client=client_obj,
        amount=UZS_15M // 3,
        currency=Currency.UZS,
        installment=installment,
        actor=leader,
    )

    assert balances(client_obj)["UZS"].amount == UZS_15M - UZS_15M // 3

    row = schedule_progress(schedule)[0]
    assert row["allocated"].amount == UZS_15M // 3
    assert row["remaining"].amount == UZS_15M - UZS_15M // 3
    assert row["state"] in {"planned", "due", "overdue"}


def test_settling_an_instalment_marks_it_settled(schedule, leader, client_obj):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    record_payment(
        client=client_obj, amount=UZS_15M, currency=Currency.UZS, installment=installment
    )
    assert schedule_progress(schedule)[0]["state"] == "settled"


def test_a_payment_in_the_wrong_currency_is_refused(schedule, client_obj):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    with pytest.raises(CrmError) as exc:
        record_payment(
            client=client_obj, amount=USD_2K, currency=Currency.USD, installment=installment
        )
    assert exc.value.code == "currency_mismatch"


def test_a_payment_cannot_settle_another_clients_instalment(schedule, other_client):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    with pytest.raises(CrmError) as exc:
        record_payment(
            client=other_client,
            amount=UZS_15M,
            currency=Currency.UZS,
            installment=installment,
        )
    assert exc.value.code == "wrong_client"


def test_amounts_are_always_given_positive(client_obj):
    with pytest.raises(CrmError) as exc:
        record_payment(client=client_obj, amount=-100, currency=Currency.UZS)
    assert exc.value.code == "bad_amount"


# --- two currencies, never added --------------------------------------------


def test_the_two_currencies_are_kept_apart(client_obj, leader):
    record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=UZS_15M,
        currency=Currency.UZS,
        actor=leader,
    )
    record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=USD_2K,
        currency=Currency.USD,
        actor=leader,
    )
    record_payment(client=client_obj, amount=USD_2K // 2, currency=Currency.USD, actor=leader)

    totals = balances(client_obj)
    assert totals["UZS"].amount == UZS_15M
    assert totals["USD"].amount == USD_2K // 2
    # Every currency is present even with no movement, so a screen renders the
    # same shape either way.
    assert set(totals) == set(Currency.values)


def test_money_still_refuses_to_add_two_currencies(client_obj):
    totals = balances(client_obj)
    with pytest.raises(ValueError):
        totals["UZS"] + totals["USD"]


def test_an_unknown_currency_is_refused(client_obj):
    with pytest.raises(CrmError) as exc:
        record_payment(client=client_obj, amount=100, currency="EUR")
    assert exc.value.code == "bad_currency"


# --- corrections ------------------------------------------------------------


def test_a_reversal_undoes_the_balance_and_keeps_the_history(client_obj, leader):
    payment = record_payment(client=client_obj, amount=UZS_15M, currency=Currency.UZS, actor=leader)
    assert balances(client_obj)["UZS"].amount == -UZS_15M

    reverse_entry(entry=payment, actor=leader, reason="Bank returned it")

    assert balances(client_obj)["UZS"].amount == 0
    assert LedgerEntry.objects.filter(client=client_obj).count() == 2
    payment.refresh_from_db()
    assert payment.is_reversed


def test_an_entry_is_reversed_only_once(client_obj, leader):
    payment = record_payment(client=client_obj, amount=UZS_15M, currency=Currency.UZS)
    reverse_entry(entry=payment, actor=leader)

    with pytest.raises(CrmError) as exc:
        reverse_entry(entry=payment, actor=leader)
    assert exc.value.code == "already_reversed"


def test_a_reversal_cannot_itself_be_reversed(client_obj, leader):
    payment = record_payment(client=client_obj, amount=UZS_15M, currency=Currency.UZS)
    reversal = reverse_entry(entry=payment, actor=leader)

    with pytest.raises(CrmError) as exc:
        reverse_entry(entry=reversal, actor=leader)
    assert exc.value.code == "already_reversal"


def test_reversing_a_posted_charge_releases_the_instalment(schedule, leader, client_obj):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    charge = post_installment(installment=installment, actor=leader)

    reverse_entry(entry=charge, actor=leader, reason="Wrong contract")

    installment.refresh_from_db()
    assert not installment.is_posted
    assert balances(client_obj)["UZS"].amount == 0

    # Released means correctable, and then postable again.
    update_installment(installment=installment, amount=UZS_15M // 2)
    post_installment(installment=installment, actor=leader)
    assert balances(client_obj)["UZS"].amount == UZS_15M // 2

    # The reversal is not counted as money paid against the instalment.
    assert schedule_progress(schedule)[0]["allocated"].amount == 0


# --- reading it back --------------------------------------------------------


def test_the_statement_carries_a_running_balance(client_obj, leader):
    record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=3_000_000,
        currency=Currency.UZS,
        occurred_on=date(2026, 3, 1),
        actor=leader,
    )
    record_payment(
        client=client_obj,
        amount=1_000_000,
        currency=Currency.UZS,
        occurred_on=date(2026, 3, 10),
        actor=leader,
    )
    record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CREDIT,
        amount=500_000,
        currency=Currency.UZS,
        occurred_on=date(2026, 3, 20),
        actor=leader,
    )

    rows = statement(client_obj, "UZS")
    assert [row["balance"].amount for row in rows] == [3_000_000, 2_000_000, 1_500_000]
    assert rows[-1]["balance"].amount == balances(client_obj)["UZS"].amount


def test_the_summary_reports_overdue_and_what_is_next(client_obj, leader):
    today = timezone.localdate()
    schedule = create_schedule(
        client=client_obj,
        actor=leader,
        starts_on=today - timedelta(days=10),
        ends_on=today + timedelta(days=30),
    )
    add_installment(schedule=schedule, due_on=today - timedelta(days=5), amount=1_000_000)
    add_installment(schedule=schedule, due_on=today + timedelta(days=10), amount=2_000_000)

    summary = client_summary(client_obj)["UZS"]
    assert summary["scheduled_total"].amount == 3_000_000
    assert summary["overdue"].amount == 1_000_000
    assert summary["next_due_on"] == today + timedelta(days=10)
    assert summary["next_due_amount"].amount == 2_000_000
    # Nothing is posted, so nothing is owed yet.
    assert summary["balance"].amount == 0


# --- the API ----------------------------------------------------------------


def test_a_member_cannot_see_client_money(api_client, team, member, client_obj):
    client = auth(api_client, member)
    assert client.get(ledger_url(team, client_obj)).status_code == 403
    assert client.get(balance_url(team, client_obj)).status_code == 403
    assert client.get(schedules_url(team, client_obj)).status_code == 403


def test_an_outsider_gets_404(api_client, team, outsider, client_obj):
    assert auth(api_client, outsider).get(ledger_url(team, client_obj)).status_code == 404


def test_a_leader_sets_a_range_picks_dates_and_records_payment(
    api_client, team, leader, client_obj
):
    client = auth(api_client, leader)

    created = client.post(
        schedules_url(team, client_obj),
        {
            "title": "Villa contract",
            "currency": "UZS",
            "starts_on": "2026-03-01",
            "ends_on": "2026-05-31",
        },
    )
    assert created.status_code == 201
    schedule_id = created.data["id"]

    installments_url = reverse(
        "crm:installment-list",
        kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "schedule_pk": schedule_id},
    )
    first = client.post(installments_url, {"due_on": "2026-03-15", "amount": UZS_15M})
    assert first.status_code == 201
    assert first.data["amount_display"] == "15000000.00 UZS"

    outside = client.post(installments_url, {"due_on": "2026-08-01", "amount": UZS_15M})
    assert outside.status_code == 400
    assert outside.data["error"]["code"] == "outside_range"

    paid = client.post(
        ledger_url(team, client_obj),
        {
            "kind": "payment",
            "amount": UZS_15M,
            "currency": "UZS",
            "occurred_on": "2026-03-15",
            "method": "cash",
            "reference": "R-42",
            "installment_id": first.data["id"],
        },
    )
    assert paid.status_code == 201
    assert paid.data["amount"] == -UZS_15M

    rows = {row["currency"]: row for row in client.get(balance_url(team, client_obj)).data}
    assert rows["UZS"]["balance"] == 0
    assert rows["UZS"]["charged"] == UZS_15M
    assert rows["UZS"]["paid"] == UZS_15M
    assert rows["USD"]["balance"] == 0


def test_generate_over_the_range_through_the_api(api_client, team, leader, schedule):
    url = reverse(
        "crm:schedule-generate",
        kwargs={"team_pk": team.pk, "client_pk": schedule.client.pk, "pk": schedule.pk},
    )
    response = auth(api_client, leader).post(url, {"total": 10_000_000, "cadence": "monthly"})
    assert response.status_code == 201
    assert [row["amount"] for row in response.data] == [3_333_333, 3_333_333, 3_333_334]


def test_progress_reports_what_each_date_still_owes(api_client, team, leader, schedule):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    record_payment(
        client=schedule.client,
        amount=UZS_15M // 2,
        currency=Currency.UZS,
        installment=installment,
    )

    url = reverse(
        "crm:schedule-progress",
        kwargs={"team_pk": team.pk, "client_pk": schedule.client.pk, "pk": schedule.pk},
    )
    row = auth(api_client, leader).get(url).data[0]
    assert row["allocated"] == UZS_15M // 2
    assert row["remaining"] == UZS_15M - UZS_15M // 2


def test_the_ledger_offers_no_edit_and_no_delete(api_client, team, leader, client_obj):
    entry = record_payment(client=client_obj, amount=UZS_15M, currency=Currency.UZS)
    url = reverse(
        "crm:ledger-detail",
        kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "pk": entry.pk},
    )
    client = auth(api_client, leader)
    assert client.patch(url, {"amount": 1}).status_code == 405
    assert client.delete(url).status_code == 405
    assert client.get(url).status_code == 200


def test_reversing_through_the_api(api_client, team, leader, client_obj):
    entry = record_payment(client=client_obj, amount=UZS_15M, currency=Currency.UZS)
    url = reverse(
        "crm:ledger-reverse",
        kwargs={"team_pk": team.pk, "client_pk": client_obj.pk, "pk": entry.pk},
    )
    response = auth(api_client, leader).post(url, {"reason": "Cheque bounced"})
    assert response.status_code == 201
    assert response.data["kind"] == "reversal"
    assert balances(client_obj)["UZS"].amount == 0


def test_the_statement_endpoint_is_per_currency(api_client, team, leader, client_obj):
    record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=USD_2K,
        currency=Currency.USD,
        actor=leader,
    )
    url = reverse("crm:client-statement", kwargs={"team_pk": team.pk, "client_pk": client_obj.pk})
    client = auth(api_client, leader)

    assert client.get(url, {"currency": "USD"}).data[0]["balance"] == USD_2K
    assert client.get(url, {"currency": "UZS"}).data == []
    assert client.get(url, {"currency": "EUR"}).status_code == 400


@ENFORCED
def test_an_unpaid_team_still_reads_what_it_is_owed(api_client, team, leader, client_obj):
    record_entry(
        client=client_obj,
        kind=LedgerEntryKind.CHARGE,
        amount=UZS_15M,
        currency=Currency.UZS,
        actor=leader,
    )
    client = auth(api_client, leader)
    assert client.get(ledger_url(team, client_obj)).status_code == 200
    assert client.get(balance_url(team, client_obj)).status_code == 200


@ENFORCED
def test_an_unpaid_team_cannot_post_new_movements(api_client, team, leader, client_obj):
    response = auth(api_client, leader).post(
        ledger_url(team, client_obj),
        {"kind": "payment", "amount": UZS_15M, "currency": "UZS"},
    )
    assert response.status_code == 402


@ENFORCED
def test_a_paid_team_posts_movements(api_client, team, leader, client_obj, plan):
    invoice = subscribe(team=team, plan=plan, actor=leader)
    mark_invoice_paid(invoice=invoice, gateway="manual", external_id="tx-ledger")

    response = auth(api_client, leader).post(
        ledger_url(team, client_obj),
        {"kind": "payment", "amount": UZS_15M, "currency": "UZS"},
    )
    assert response.status_code == 201


def test_editing_and_cancelling_a_date_through_the_api(api_client, team, leader, schedule):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    url = reverse(
        "crm:installment-detail",
        kwargs={
            "team_pk": team.pk,
            "client_pk": schedule.client.pk,
            "schedule_pk": schedule.pk,
            "pk": installment.pk,
        },
    )
    client = auth(api_client, leader)

    moved = client.patch(url, {"due_on": "2026-04-10", "amount": 500_000})
    assert moved.status_code == 200
    assert moved.data["due_on"] == "2026-04-10"
    assert moved.data["amount"] == 500_000

    assert client.delete(url).status_code == 204
    installment.refresh_from_db()
    assert installment.is_cancelled


def test_posting_a_date_to_the_ledger_through_the_api(api_client, team, leader, schedule):
    installment = add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=UZS_15M)
    url = reverse(
        "crm:installment-post",
        kwargs={
            "team_pk": team.pk,
            "client_pk": schedule.client.pk,
            "schedule_pk": schedule.pk,
            "pk": installment.pk,
        },
    )
    client = auth(api_client, leader)

    posted = client.post(url)
    assert posted.status_code == 201
    assert posted.data["kind"] == "charge"
    assert balances(schedule.client)["UZS"].amount == UZS_15M

    # Pressing it twice is a conflict, not a second charge.
    again = client.post(url)
    assert again.status_code == 409
    assert again.data["error"]["code"] == "already_posted"


def test_retitling_and_cancelling_a_schedule_through_the_api(api_client, team, leader, schedule):
    url = reverse(
        "crm:schedule-detail",
        kwargs={"team_pk": team.pk, "client_pk": schedule.client.pk, "pk": schedule.pk},
    )
    client = auth(api_client, leader)

    renamed = client.patch(url, {"title": "Villa contract, revised"})
    assert renamed.status_code == 200
    assert renamed.data["title"] == "Villa contract, revised"

    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 409


def test_a_schedule_reports_its_own_total(api_client, team, leader, schedule):
    add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=3_000_000)
    add_installment(schedule=schedule, due_on=date(2026, 4, 1), amount=2_000_000)

    row = auth(api_client, leader).get(schedules_url(team, schedule.client)).data["results"][0]
    assert row["installment_count"] == 2
    assert row["total"] == 5_000_000
    assert row["total_display"] == "50000.00 UZS"


def test_the_cron_command_posts_what_is_due(client_obj, leader, capsys):
    today = timezone.localdate()
    schedule = create_schedule(
        client=client_obj,
        actor=leader,
        starts_on=today - timedelta(days=5),
        ends_on=today + timedelta(days=5),
    )
    add_installment(schedule=schedule, due_on=today, amount=2_500_000)

    call_command("crm_post_due")
    assert balances(client_obj)["UZS"].amount == 2_500_000
    assert "1 instalment(s) posted." in capsys.readouterr().out

    call_command("crm_post_due", "--quiet-if-empty")
    assert balances(client_obj)["UZS"].amount == 2_500_000


def test_the_cron_command_accepts_a_date(client_obj, leader):
    schedule = create_schedule(
        client=client_obj,
        actor=leader,
        starts_on=date(2026, 3, 1),
        ends_on=date(2026, 5, 31),
    )
    add_installment(schedule=schedule, due_on=date(2026, 3, 1), amount=1_000_000)
    add_installment(schedule=schedule, due_on=date(2026, 5, 1), amount=1_000_000)

    call_command("crm_post_due", "--date", "2026-03-31")
    assert balances(client_obj)["UZS"].amount == 1_000_000
