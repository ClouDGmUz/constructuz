"""The client ledger, and the payment schedules that feed it.

Two ideas hold this module together.

**One ledger, and nothing else.** A client's balance is ``SUM(amount)`` over
:class:`~apps.crm.models.LedgerEntry`, filtered to one currency. There is no
cached total on the client, none on the schedule, and none in a report — so
there is nothing that can drift out of step with the rows it claims to
summarise. Balances are cheap because ``crm_ledger_balance`` covers exactly
that query; they are correct because there is only one way to ask.

**A plan is not a movement.** A schedule says the client will pay 30 000 000 on
the first of each month. That is not money, and until it is posted it changes
no balance — otherwise next March's instalment would be a debt today. Posting
an instalment writes exactly one charge, and the ``posted_entry`` OneToOne is
what makes "exactly one" a fact rather than a hope.

Corrections never rewrite a row. :func:`reverse_entry` posts the opposite, so
the history records both the mistake and the fix.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.billing.models import add_months
from apps.billing.money import Money

from .models import (
    CREDIT_KINDS,
    DEBIT_KINDS,
    Client,
    Currency,
    LedgerEntry,
    LedgerEntryKind,
    PaymentSchedule,
    ScheduledPayment,
)
from .services import CrmError

# How instalments are spread across a date range by :func:`generate_installments`.
CADENCES = {
    "weekly": 7,
    "biweekly": 14,
    "monthly": None,  # whole months, clamped to the end of a short month
}


# --- schedules --------------------------------------------------------------


@transaction.atomic
def create_schedule(
    *,
    client: Client,
    actor,
    starts_on: date,
    ends_on: date,
    currency: str = Currency.UZS,
    title: str = "",
    note: str = "",
) -> PaymentSchedule:
    if ends_on < starts_on:
        raise CrmError("A schedule ends on or after the day it starts.", code="bad_range")
    _validated_currency(currency)
    return PaymentSchedule.objects.create(
        client=client,
        created_by=actor,
        starts_on=starts_on,
        ends_on=ends_on,
        currency=str(currency).upper(),
        title=title,
        note=note,
    )


@transaction.atomic
def update_schedule(*, schedule: PaymentSchedule, **fields) -> PaymentSchedule:
    """Retitle a schedule, or move its range.

    The currency is not editable. Instalments and posted charges were agreed in
    it, and re-denominating them by changing one field would silently restate
    every amount underneath.
    """
    if schedule.is_cancelled:
        raise CrmError("That schedule is cancelled.", code="schedule_cancelled")

    for field in ("title", "note", "starts_on", "ends_on"):
        if field in fields and fields[field] is not None:
            setattr(schedule, field, fields[field])

    if schedule.ends_on < schedule.starts_on:
        raise CrmError("A schedule ends on or after the day it starts.", code="bad_range")

    stragglers = schedule.installments.filter(cancelled_at__isnull=True).exclude(
        due_on__range=(schedule.starts_on, schedule.ends_on)
    )
    if stragglers.exists():
        raise CrmError(
            "That range would leave instalments outside it. Move or cancel them first.",
            code="range_excludes_installments",
        )

    schedule.save()
    return schedule


@transaction.atomic
def cancel_schedule(*, schedule: PaymentSchedule, actor) -> PaymentSchedule:
    """Call off the rest of a plan.

    Posted charges stay exactly where they are: they are money the client was
    billed, and cancelling a plan is not the same as saying the billing never
    happened. Use a credit or a reversal for that.
    """
    if schedule.is_cancelled:
        raise CrmError("That schedule is already cancelled.", code="already_cancelled")

    now = timezone.now()
    schedule.cancelled_at = now
    schedule.cancelled_by = actor
    schedule.save(update_fields=["cancelled_at", "cancelled_by", "updated_at"])

    schedule.installments.filter(cancelled_at__isnull=True, posted_entry__isnull=True).update(
        cancelled_at=now, updated_at=now
    )
    return schedule


# --- instalments ------------------------------------------------------------


@transaction.atomic
def add_installment(
    *, schedule: PaymentSchedule, due_on: date, amount: int, note: str = ""
) -> ScheduledPayment:
    """One date inside the range, one amount against it."""
    _assert_open(schedule)
    _assert_in_range(schedule, due_on)
    amount = _validated_amount(amount)

    # A cancelled instalment no longer claims its date: cancelling one and
    # adding the corrected one on the same day is how a plan is fixed.
    existing = schedule.installments.filter(due_on=due_on, cancelled_at__isnull=True).first()
    if existing is not None:
        raise CrmError(
            f"This schedule already has an instalment on {due_on}.",
            code="duplicate_due_date",
        )

    return ScheduledPayment.objects.create(
        schedule=schedule, due_on=due_on, amount=amount, note=note
    )


@transaction.atomic
def update_installment(
    *, installment: ScheduledPayment, due_on: date | None = None, amount=None, note=None
) -> ScheduledPayment:
    """Change a date or an amount, while it is still only a plan.

    A posted instalment is locked: its charge is in the ledger, and editing the
    plan afterwards would leave the two disagreeing about what was billed.
    """
    if installment.is_posted:
        raise CrmError(
            "That instalment is already posted. Reverse the charge to change it.",
            code="already_posted",
        )
    if installment.is_cancelled:
        raise CrmError("That instalment is cancelled.", code="installment_cancelled")

    schedule = installment.schedule
    _assert_open(schedule)

    if due_on is not None and due_on != installment.due_on:
        _assert_in_range(schedule, due_on)
        clash = schedule.installments.filter(due_on=due_on, cancelled_at__isnull=True)
        if clash.exclude(pk=installment.pk).exists():
            raise CrmError(
                f"This schedule already has an instalment on {due_on}.",
                code="duplicate_due_date",
            )
        installment.due_on = due_on

    if amount is not None:
        installment.amount = _validated_amount(amount)
    if note is not None:
        installment.note = note

    installment.save()
    return installment


@transaction.atomic
def cancel_installment(*, installment: ScheduledPayment) -> ScheduledPayment:
    if installment.is_posted:
        raise CrmError(
            "That instalment is already posted. Reverse the charge instead.",
            code="already_posted",
        )
    if installment.is_cancelled:
        raise CrmError("That instalment is already cancelled.", code="already_cancelled")

    installment.cancelled_at = timezone.now()
    installment.save(update_fields=["cancelled_at", "updated_at"])
    return installment


@transaction.atomic
def generate_installments(
    *,
    schedule: PaymentSchedule,
    total: int,
    cadence: str = "monthly",
    count: int | None = None,
    first_due_on: date | None = None,
) -> list[ScheduledPayment]:
    """Spread ``total`` across the range, one instalment per period.

    Integer arithmetic throughout, and the last instalment absorbs the
    remainder — 10 000 000 over three months is 3 333 333 + 3 333 333 +
    3 333 334, which adds back to exactly what was agreed. Splitting with
    floats is how a schedule ends up 1 tiyin short of its own contract.
    """
    _assert_open(schedule)
    total = _validated_amount(total)

    if cadence not in CADENCES:
        raise CrmError(
            f"Unknown cadence '{cadence}'. Use one of: {', '.join(CADENCES)}.",
            code="bad_cadence",
        )
    # Cancelled instalments stay on the record but plan nothing, so they do
    # not stand in the way — otherwise "cancel them before generating" would
    # be advice that can never be followed.
    if schedule.installments.filter(cancelled_at__isnull=True).exists():
        raise CrmError(
            "This schedule already has instalments. Cancel them before generating.",
            code="schedule_not_empty",
        )

    start = first_due_on or schedule.starts_on
    _assert_in_range(schedule, start)

    dates = _due_dates(start, schedule.ends_on, cadence, count)
    if not dates:
        raise CrmError("That range holds no instalment dates.", code="empty_range")
    if count is not None and len(dates) < count:
        raise CrmError(
            f"{count} instalment(s) do not fit between {start} and {schedule.ends_on}.",
            code="range_too_short",
        )

    base, remainder = divmod(total, len(dates))
    if base <= 0:
        raise CrmError(
            "That total is too small to split over this many dates.", code="amount_too_small"
        )

    installments = [
        ScheduledPayment(
            schedule=schedule,
            due_on=due_on,
            amount=base + (remainder if index == len(dates) - 1 else 0),
        )
        for index, due_on in enumerate(dates)
    ]
    return ScheduledPayment.objects.bulk_create(installments)


def _due_dates(start: date, end: date, cadence: str, count: int | None) -> list[date]:
    step = CADENCES[cadence]
    limit = count or 600  # a hard stop, so a bad range cannot spin forever
    dates: list[date] = []
    cursor = start

    while cursor <= end and len(dates) < limit:
        dates.append(cursor)
        # Months are counted from the start each time, not from the previous
        # date, so a schedule beginning on the 31st does not walk back to the
        # 28th in February and stay there for the rest of the year.
        cursor = add_months(start, len(dates)) if step is None else cursor + timedelta(days=step)

    return dates


# --- posting ----------------------------------------------------------------


@transaction.atomic
def post_installment(
    *, installment: ScheduledPayment, actor=None, occurred_on: date | None = None
) -> LedgerEntry:
    """Turn a planned instalment into a charge on the ledger.

    Locks the row first: a cron sweep and an operator pressing the button at the
    same moment must produce one charge, not two. The OneToOne is the backstop
    if they somehow both get through.
    """
    locked = (
        ScheduledPayment.objects.select_for_update()
        .select_related("schedule", "schedule__client")
        .get(pk=installment.pk)
    )
    if locked.is_cancelled:
        raise CrmError("That instalment is cancelled.", code="installment_cancelled")
    if locked.is_posted:
        raise CrmError("That instalment is already posted.", code="already_posted")

    schedule = locked.schedule
    entry = _append(
        client=schedule.client,
        kind=LedgerEntryKind.CHARGE,
        amount=locked.amount,
        currency=schedule.currency,
        occurred_on=occurred_on or locked.due_on,
        description=schedule.title or "Scheduled payment",
        installment=locked,
        actor=actor,
    )
    locked.posted_entry = entry
    locked.save(update_fields=["posted_entry", "updated_at"])
    return entry


def post_due_installments(*, today: date | None = None, team=None) -> list[LedgerEntry]:
    """Post every instalment that has come due and is not yet on the ledger.

    Run from cron (``manage.py crm_post_due``). Safe to run as often as you
    like: an instalment already posted is skipped, not posted twice.

    An archived client is skipped, as the reminder sweep already skips them:
    charges piling up on a customer nobody sees in the list are debts nobody
    will chase. Nothing is lost — restoring the client puts its schedules
    back in reach, and the next run posts everything that came due while it
    was archived, on its own due date. Posting by hand still works, for a
    team that archives a client and still bills them.
    """
    today = today or timezone.localdate()
    pending = (
        ScheduledPayment.objects.filter(
            due_on__lte=today,
            cancelled_at__isnull=True,
            posted_entry__isnull=True,
            schedule__cancelled_at__isnull=True,
            schedule__client__archived_at__isnull=True,
        )
        .select_related("schedule", "schedule__client")
        .order_by("due_on")
    )
    if team is not None:
        pending = pending.filter(schedule__client__team=team)

    posted: list[LedgerEntry] = []
    for installment in pending:
        try:
            posted.append(post_installment(installment=installment))
        except CrmError:
            # Raced with another run, or cancelled between the two queries.
            continue
    return posted


# --- the ledger -------------------------------------------------------------


@transaction.atomic
def record_payment(
    *,
    client: Client,
    amount: int,
    currency: str,
    occurred_on: date | None = None,
    method: str = "",
    reference: str = "",
    description: str = "",
    installment: ScheduledPayment | None = None,
    actor=None,
    cashbox=None,
) -> LedgerEntry:
    """Money received from a client.

    ``amount`` is given as a positive number of minor units — the caller says
    how much came in, not which sign the ledger keeps it under.

    Paying an instalment that has not been posted posts it first, in the same
    transaction. Otherwise an early payment would leave the balance in credit
    against a charge that exists only as a plan.

    Naming a ``cashbox`` also puts the money in that box, in this same
    transaction — the customer's debt falling and the drawer filling are two
    halves of one event, and a crash between them would leave a payment nobody
    is holding. It stays optional because the two are genuinely separable: a
    bank transfer is on the ledger the day it lands and in the box only once
    somebody has seen the statement.
    """
    amount = _validated_amount(amount)
    currency = _validated_currency(currency)

    if installment is not None:
        _assert_installment_matches(client=client, currency=currency, installment=installment)
        if not installment.is_posted:
            try:
                post_installment(installment=installment, actor=actor)
            except CrmError as exc:
                # Posted between our read and the lock — by the cron sweep, or
                # by a second payment against the same instalment. The charge
                # is there either way, which is all this step was for.
                if exc.code != "already_posted":
                    raise
            installment.refresh_from_db()

    entry = _append(
        client=client,
        kind=LedgerEntryKind.PAYMENT,
        amount=-amount,
        currency=currency,
        occurred_on=occurred_on,
        description=description,
        method=method,
        reference=reference,
        installment=installment,
        actor=actor,
    )

    if cashbox is not None:
        # Local import: the cashbox models point back at LedgerEntry, and this
        # is the one place the dependency runs the other way.
        from apps.cashbox.services import CashboxError, bank_client_payment

        try:
            bank_client_payment(cashbox=cashbox, ledger_entry=entry, actor=actor)
        except CashboxError as exc:
            # Refused by the box — wrong team, wrong currency, closed. The
            # ledger row goes with it rather than standing alone: the caller
            # asked for one event, not half of one.
            raise CrmError(str(exc), code=exc.code) from exc

    return entry


@transaction.atomic
def record_entry(
    *,
    client: Client,
    kind: str,
    amount: int,
    currency: str,
    occurred_on: date | None = None,
    description: str = "",
    method: str = "",
    reference: str = "",
    installment: ScheduledPayment | None = None,
    actor=None,
    cashbox=None,
) -> LedgerEntry:
    """Any non-reversal movement, with ``amount`` always positive.

    The sign belongs to the kind, not to whoever is typing. A charge of 500 and
    a payment of 500 are both "500" to the person entering them; which way each
    moves the balance is this function's business.

    A ``cashbox`` is passed through to :func:`record_payment`, and refused for
    every other kind: a charge or a write-off moves no money into a drawer.
    """
    if cashbox is not None and kind != LedgerEntryKind.PAYMENT:
        raise CrmError("Only a payment goes into a cashbox.", code="not_a_payment")
    if kind == LedgerEntryKind.PAYMENT:
        return record_payment(
            cashbox=cashbox,
            client=client,
            amount=amount,
            currency=currency,
            occurred_on=occurred_on,
            method=method,
            reference=reference,
            description=description,
            installment=installment,
            actor=actor,
        )
    if kind == LedgerEntryKind.REVERSAL:
        raise CrmError("Use reverse_entry to reverse a row.", code="use_reverse")
    if kind not in DEBIT_KINDS | CREDIT_KINDS:
        raise CrmError(f"Unknown ledger entry kind '{kind}'.", code="bad_kind")

    amount = _validated_amount(amount)
    currency = _validated_currency(currency)
    if installment is not None:
        _assert_installment_matches(client=client, currency=currency, installment=installment)

    signed = amount if kind in DEBIT_KINDS else -amount
    return _append(
        client=client,
        kind=kind,
        amount=signed,
        currency=currency,
        occurred_on=occurred_on,
        description=description,
        method=method,
        reference=reference,
        installment=installment,
        actor=actor,
    )


@transaction.atomic
def reverse_entry(
    *, entry: LedgerEntry, actor=None, reason: str = "", occurred_on: date | None = None
) -> LedgerEntry:
    """Undo a row by posting its opposite.

    Nothing is edited and nothing is deleted, so the statement shows the
    mistake, the correction, and who made it. Reversing the charge that a
    scheduled instalment produced also releases the instalment, which can then
    be corrected and posted again.

    A payment that was banked is taken back out of its cashbox at the same
    time. Unwinding one and not the other is how a drawer comes to hold money
    the ledger says was never received.
    """
    locked = LedgerEntry.objects.select_for_update().get(pk=entry.pk)
    if locked.kind == LedgerEntryKind.REVERSAL:
        raise CrmError("A reversal cannot itself be reversed.", code="already_reversal")
    if LedgerEntry.objects.filter(reverses=locked).exists():
        raise CrmError("That entry has already been reversed.", code="already_reversed")

    posting = ScheduledPayment.objects.filter(posted_entry=locked).first()

    reversal = _append(
        client=locked.client,
        kind=LedgerEntryKind.REVERSAL,
        amount=-locked.amount,
        currency=locked.currency,
        occurred_on=occurred_on,
        description=f"Reversal of {locked.get_kind_display().lower()}",
        # A reversal of the posted charge belongs to no instalment: the
        # instalment is released below and may be posted again, and counting
        # this row against it would make it look part-paid.
        installment=None if posting is not None else locked.installment,
        actor=actor,
        reverses=locked,
        reversal_reason=reason,
    )

    if posting is not None:
        posting.posted_entry = None
        posting.save(update_fields=["posted_entry", "updated_at"])

    banked = locked.banked_entry
    if banked is not None:
        # Local import, for the reason given in record_payment.
        from apps.cashbox.services import CashboxError
        from apps.cashbox.services import reverse_entry as reverse_cashbox_entry

        try:
            reverse_cashbox_entry(
                entry=banked,
                actor=actor,
                reason=reason or "Client payment reversed",
                occurred_on=occurred_on,
            )
        except CashboxError as exc:
            # A closed box, most likely. The ledger reversal goes with it, for
            # the reason given in the docstring.
            raise CrmError(str(exc), code=exc.code) from exc

    return reversal


def _append(
    *,
    client: Client,
    kind: str,
    amount: int,
    currency: str,
    occurred_on: date | None = None,
    description: str = "",
    method: str = "",
    reference: str = "",
    installment: ScheduledPayment | None = None,
    actor=None,
    reverses: LedgerEntry | None = None,
    reversal_reason: str = "",
) -> LedgerEntry:
    """The one place a ledger row is written."""
    return LedgerEntry.objects.create(
        client=client,
        kind=kind,
        amount=amount,
        currency=str(currency).upper(),
        occurred_on=occurred_on or timezone.localdate(),
        description=description,
        method=method,
        reference=reference,
        installment=installment,
        reverses=reverses,
        reversal_reason=reversal_reason,
        created_by=actor,
    )


# --- reading it back --------------------------------------------------------


def balances(client: Client) -> dict[str, Money]:
    """What the client owes, per currency. Positive means they owe.

    Every currency the deployment quotes is present, zero included, so a client
    screen renders the same shape whether or not anyone has been billed in USD.
    """
    totals = dict.fromkeys(Currency.values, 0)
    rows = LedgerEntry.objects.for_client(client).values("currency").annotate(total=Sum("amount"))
    for row in rows:
        totals[row["currency"]] = row["total"] or 0
    return {currency: Money(total, currency) for currency, total in totals.items()}


def statement(client: Client, currency: str, *, since: date | None = None) -> list[dict]:
    """Every movement in one currency, oldest first, with a running balance.

    The running total is computed here rather than stored, which is the whole
    point: it can only ever agree with the rows above it.
    """
    currency = _validated_currency(currency)
    entries = (
        LedgerEntry.objects.for_client(client)
        .in_currency(currency)
        # `reversal` is a reverse OneToOne the serializer reads per row.
        .select_related("created_by", "reversal")
        .order_by("occurred_on", "created_at")
    )
    if since is not None:
        entries = entries.filter(occurred_on__gte=since)

    running = 0
    rows = []
    for entry in entries:
        running += entry.amount
        rows.append({"entry": entry, "balance": Money(running, currency)})
    return rows


def schedule_progress(
    schedule: PaymentSchedule, *, today: date | None = None, allocations: dict | None = None
) -> list[dict]:
    """Each instalment with what has been paid against it, in two queries.

    ``allocations`` — instalment id to the signed sum of what was settled
    against it — lets a caller reading many schedules fetch them all in one
    query (see :func:`_allocations`) rather than one per schedule.
    """
    today = today or timezone.localdate()
    currency = schedule.currency

    if allocations is None:
        allocations = _allocations(LedgerEntry.objects.filter(installment__schedule=schedule))

    rows = []
    for installment in schedule.installments.all():
        # Credits are stored negative; what was paid against the instalment is
        # that sum flipped back to a positive amount.
        allocated = -(allocations.get(installment.pk) or 0)
        remaining = max(installment.amount - allocated, 0)
        rows.append(
            {
                "installment": installment,
                "allocated": Money(allocated, currency),
                "remaining": Money(remaining, currency),
                "state": installment_state(installment, allocated, remaining, today),
            }
        )
    return rows


def installment_state(installment, allocated: int, remaining: int, today: date) -> str:
    """Where one date stands: planned, due, overdue, settled, cancelled.

    Derived on every read rather than stored. A stored state is a state that
    goes stale the morning a date passes and nothing happens to notice.
    """
    if installment.is_cancelled:
        return "cancelled"
    if remaining == 0:
        return "settled"
    if installment.due_on < today:
        return "overdue"
    if installment.due_on == today:
        return "due"
    return "planned"


def client_summary(client: Client, *, today: date | None = None) -> dict:
    """Balance, what was billed and paid, and what is still to come.

    Per currency and never across it. The balance comes from the ledger; the
    scheduled figures come from the plans, and the two are reported side by
    side rather than added, because one is money and the other is an intention.
    """
    today = today or timezone.localdate()
    summary = {
        currency: {
            "balance": Money(0, currency),
            "charged": Money(0, currency),
            "paid": Money(0, currency),
            "scheduled_total": Money(0, currency),
            "scheduled_remaining": Money(0, currency),
            "overdue": Money(0, currency),
            "next_due_on": None,
            "next_due_amount": None,
        }
        for currency in Currency.values
    }

    for currency, balance in balances(client).items():
        summary[currency]["balance"] = balance

    movements = (
        LedgerEntry.objects.for_client(client)
        .values("currency", "kind")
        .annotate(total=Sum("amount"))
    )
    for row in movements:
        bucket = summary.get(row["currency"])
        if bucket is None:  # a currency retired from the choices
            continue
        if row["kind"] == LedgerEntryKind.CHARGE:
            bucket["charged"] = Money(row["total"] or 0, row["currency"])
        elif row["kind"] == LedgerEntryKind.PAYMENT:
            bucket["paid"] = Money(-(row["total"] or 0), row["currency"])

    schedules = client.schedules.filter(cancelled_at__isnull=True)
    # One query for what was settled against every live schedule, instead of
    # one per schedule: a client on a long contract collects a schedule per
    # phase, and the balance screen should not get slower with each.
    allocations = _allocations(
        LedgerEntry.objects.filter(
            installment__schedule__client=client,
            installment__schedule__cancelled_at__isnull=True,
        )
    )
    for schedule in schedules.prefetch_related("installments"):
        bucket = summary.get(schedule.currency)
        if bucket is None:
            continue
        for row in schedule_progress(schedule, today=today, allocations=allocations):
            installment = row["installment"]
            if installment.is_cancelled:
                continue
            bucket["scheduled_total"] += Money(installment.amount, schedule.currency)
            bucket["scheduled_remaining"] += row["remaining"]
            if row["state"] == "overdue":
                bucket["overdue"] += row["remaining"]
            unpaid_ahead = row["state"] in {"planned", "due"} and row["remaining"].amount > 0
            if unpaid_ahead and (
                bucket["next_due_on"] is None or installment.due_on < bucket["next_due_on"]
            ):
                bucket["next_due_on"] = installment.due_on
                bucket["next_due_amount"] = row["remaining"]

    return summary


# --- helpers ---------------------------------------------------------------


def _allocations(entries) -> dict:
    """Instalment id to the signed sum settled against it, charges left out.

    The charge is the instalment itself arriving on the ledger; everything
    else naming an instalment — payments, credits, their reversals — is what
    was done about it.
    """
    return dict(
        entries.exclude(kind=LedgerEntryKind.CHARGE)
        .values_list("installment_id")
        .annotate(total=Sum("amount"))
    )


def _assert_open(schedule: PaymentSchedule) -> None:
    if schedule.is_cancelled:
        raise CrmError("That schedule is cancelled.", code="schedule_cancelled")


def _assert_in_range(schedule: PaymentSchedule, day: date) -> None:
    if not schedule.covers(day):
        raise CrmError(
            f"{day} is outside this schedule's range "
            f"({schedule.starts_on} to {schedule.ends_on}).",
            code="outside_range",
        )


def _assert_installment_matches(*, client: Client, currency: str, installment) -> None:
    if installment.schedule.client_id != client.pk:
        raise CrmError("That instalment belongs to another client.", code="wrong_client")
    if installment.currency != currency:
        raise CrmError(
            f"That instalment is in {installment.currency}, not {currency}.",
            code="currency_mismatch",
        )
    if installment.is_cancelled:
        raise CrmError("That instalment is cancelled.", code="installment_cancelled")


def _validated_amount(amount) -> int:
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise CrmError("Amounts are whole minor units.", code="bad_amount")
    if amount <= 0:
        raise CrmError("Amounts are given as a positive number.", code="bad_amount")
    return amount


def _validated_currency(currency: str) -> str:
    code = str(currency).upper()
    if code not in Currency.values:
        raise CrmError(f"Unknown currency '{currency}'.", code="bad_currency")
    return code


# Re-exported for the views, which filter on it.
LEDGER_KINDS = [choice for choice, _label in LedgerEntryKind.choices]

__all__ = [
    "CADENCES",
    "LEDGER_KINDS",
    "add_installment",
    "balances",
    "cancel_installment",
    "cancel_schedule",
    "client_summary",
    "create_schedule",
    "installment_state",
    "generate_installments",
    "post_due_installments",
    "post_installment",
    "record_entry",
    "record_payment",
    "reverse_entry",
    "schedule_progress",
    "statement",
    "update_installment",
    "update_schedule",
]
