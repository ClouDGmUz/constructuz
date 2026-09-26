"""Cashbox operations: opening a box, moving money, reading the position.

Everything that writes a row goes through here rather than through a
serializer's ``save()``, for the same reasons the client ledger does: the sign
convention has to be one rule rather than one per entry point, and a balance
that is only ever ``SUM(amount)`` stays honest only while nothing else is
allowed to write.

Three rules hold the module together.

**The sign belongs to the kind, not to whoever is typing.** Every public
function takes ``amount`` as a positive number of minor units. An expense of
800 000 and an income of 800 000 are both "800 000" to the person entering
them; which way each moves the balance is this module's business.

**A box holds one currency.** There is no exchange rate in this system, and
inventing one would turn a balance into a guess. Every total is per box, or per
currency across boxes, and never across currencies.

**Corrections never rewrite a row.** :func:`reverse_entry` posts the opposite,
so the history records both the mistake and the fix.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from django.utils.text import slugify

from apps.billing.money import Money

from .models import (
    CLIENT_PAYMENT_REASON_CODE,
    IN_KINDS,
    OPENING_REASON_CODE,
    OUT_KINDS,
    SEED_REASONS,
    Cashbox,
    CashboxEntry,
    CashboxEntryKind,
    CashboxReason,
    CashboxReasonDirection,
    Currency,
)


class CashboxError(Exception):
    """A cashbox operation was refused; ``code`` is machine-readable."""

    def __init__(self, message: str, code: str = "cashbox_error"):
        super().__init__(message)
        self.code = code


# --- the reasons catalogue --------------------------------------------------


def seed_reasons(team) -> int:
    """Give a team the starting catalogue. Returns how many rows were written.

    Idempotent by ``(team, code)``, so running it twice on a team that already
    has its catalogue adds nothing and overwrites nothing — a team that has
    renamed "Fuel and transport" keeps its own name for it.

    Unlike billing's provisioning, a failure here is not survivable and must
    not be swallowed: a movement has to name a reason, so a team with an empty
    catalogue cannot record money at all.
    """
    existing = set(CashboxReason.objects.for_team(team).values_list("code", flat=True))
    fresh = [
        CashboxReason(
            team=team,
            code=code,
            name=name,
            direction=direction,
            is_system=is_system,
            sort_order=sort_order,
        )
        for code, name, direction, is_system, sort_order in SEED_REASONS
        if code not in existing
    ]
    CashboxReason.objects.bulk_create(fresh)
    return len(fresh)


def create_reason(
    *,
    team,
    name: str,
    direction: str,
    code: str = "",
    sort_order: int | None = None,
) -> CashboxReason:
    """Add a reason to a team's catalogue.

    The code is derived from the name rather than asked for, because a code is
    a reporting key and not a thing anybody wants to invent twice. A caller
    that has its own may pass one.

    A collision is refused rather than suffixed: ``fuel_2`` in a report is a
    bucket nobody can explain, and two reasons with one name is almost always
    somebody adding a row that already exists.
    """
    name = (name or "").strip()
    if not name:
        raise CashboxError("A reason needs a name.", code="name_required")

    code = (code or slugify(name)).strip().replace("-", "_")[:48].strip("_")
    if not code:
        raise CashboxError(
            "That name has no letters or digits to make a code from.", code="bad_code"
        )
    if direction not in CashboxReasonDirection.values:
        raise CashboxError(f"Unknown direction '{direction}'.", code="bad_direction")

    if CashboxReason.objects.for_team(team).filter(code=code).exists():
        raise CashboxError(
            f"This team already has a reason called '{name}'.", code="duplicate_reason"
        )

    if sort_order is None:
        # After everything already there, so a new row lands at the bottom of
        # the picker rather than in the middle of a list somebody has ordered.
        last = CashboxReason.objects.for_team(team).aggregate(top=Max("sort_order"))["top"]
        sort_order = (last or 0) + 10

    return CashboxReason.objects.create(
        team=team,
        code=code,
        name=name,
        direction=direction,
        sort_order=sort_order,
    )


def update_reason(*, reason: CashboxReason, **fields) -> CashboxReason:
    """Rename, redirect, reorder or retire one reason.

    The code is not editable. A report groups by it and rows already quote it,
    so changing it would silently move history into a bucket of a new name —
    which is the one thing this module does not do.

    Narrowing a direction does not touch the rows already posted under it. The
    check happens when a movement is written, so past entries stay exactly as
    they were recorded; the narrower rule applies from here on.
    """
    if reason.is_system:
        raise CashboxError(
            f"'{reason.name}' is the system's own reason and is not editable.",
            code="system_reason",
        )

    changed = []
    if "name" in fields:
        name = (fields["name"] or "").strip()
        if not name:
            raise CashboxError("A reason needs a name.", code="name_required")
        reason.name = name
        changed.append("name")

    if "direction" in fields:
        direction = fields["direction"]
        if direction not in CashboxReasonDirection.values:
            raise CashboxError(f"Unknown direction '{direction}'.", code="bad_direction")
        reason.direction = direction
        changed.append("direction")

    if "sort_order" in fields:
        reason.sort_order = fields["sort_order"]
        changed.append("sort_order")

    if "is_active" in fields:
        reason.is_active = bool(fields["is_active"])
        changed.append("is_active")

    if changed:
        reason.save(update_fields=[*changed, "updated_at"])
    return reason


# --- boxes ------------------------------------------------------------------


@transaction.atomic
def create_cashbox(
    *,
    team,
    actor,
    name: str,
    kind: str = "cash",
    currency: str = Currency.UZS,
    note: str = "",
) -> Cashbox:
    name = _validated_name(name)
    currency = _validated_currency(currency)

    if Cashbox.objects.for_team(team).open().filter(name__iexact=name).exists():
        raise CashboxError(
            f"This team already has a cashbox called '{name}'.", code="duplicate_name"
        )

    return Cashbox.objects.create(
        team=team,
        created_by=actor,
        name=name,
        kind=kind,
        currency=currency,
        note=note,
    )


@transaction.atomic
def update_cashbox(*, cashbox: Cashbox, **fields) -> Cashbox:
    """Rename a box, or change what kind of place it is.

    The currency is not editable. Every row underneath was counted in it, and
    re-denominating them by changing one field would silently restate the whole
    history — 5 000 000 so'm is not 5 000 000 dollars, and no migration of the
    amounts can tell which one was meant.
    """
    if cashbox.is_closed:
        raise CashboxError("That cashbox is closed.", code="cashbox_closed")

    if fields.get("name") is not None:
        name = _validated_name(fields["name"])
        clash = (
            Cashbox.objects.for_team(cashbox.team)
            .open()
            .filter(name__iexact=name)
            .exclude(pk=cashbox.pk)
        )
        if clash.exists():
            raise CashboxError(
                f"This team already has a cashbox called '{name}'.", code="duplicate_name"
            )
        cashbox.name = name

    for field in ("kind", "note"):
        if fields.get(field) is not None:
            setattr(cashbox, field, fields[field])

    cashbox.save()
    return cashbox


@transaction.atomic
def close_cashbox(*, cashbox: Cashbox, actor) -> Cashbox:
    """Take a box out of use.

    Its rows stay exactly where they are: they are money that moved, and
    closing a drawer is not the same as saying the movements never happened.
    A box still holding money is refused — a non-zero balance that nobody can
    post against is money the books can never explain.
    """
    if cashbox.is_closed:
        raise CashboxError("That cashbox is already closed.", code="already_closed")

    held = balance(cashbox)
    if held.amount != 0:
        raise CashboxError(
            f"That cashbox still holds {held}. Move it out before closing.",
            code="cashbox_not_empty",
        )

    cashbox.closed_at = timezone.now()
    cashbox.closed_by = actor
    cashbox.save(update_fields=["closed_at", "closed_by", "updated_at"])
    return cashbox


@transaction.atomic
def reopen_cashbox(*, cashbox: Cashbox) -> Cashbox:
    """Put a closed box back in use, if its name is still free."""
    if not cashbox.is_closed:
        raise CashboxError("That cashbox is open.", code="already_open")

    clash = (
        Cashbox.objects.for_team(cashbox.team)
        .open()
        .filter(name__iexact=cashbox.name)
        .exclude(pk=cashbox.pk)
    )
    if clash.exists():
        raise CashboxError(
            f"Another cashbox is called '{cashbox.name}' now. Rename that one first.",
            code="duplicate_name",
        )

    cashbox.closed_at = None
    cashbox.closed_by = None
    cashbox.save(update_fields=["closed_at", "closed_by", "updated_at"])
    return cashbox


# --- movements --------------------------------------------------------------


@transaction.atomic
def record_entry(
    *,
    cashbox: Cashbox,
    kind: str,
    amount: int,
    occurred_on: date | None = None,
    reason: str = "",
    description: str = "",
    counterparty: str = "",
    reference: str = "",
    source_ledger_entry=None,
    actor=None,
) -> CashboxEntry:
    """Any non-reversal movement, with ``amount`` always positive.

    Money in or out must name a reason; the opening balance is posted under
    the system's own, so a person never chooses one for it.
    """
    if kind == CashboxEntryKind.REVERSAL:
        raise CashboxError("Use reverse_entry to reverse a row.", code="use_reverse")
    if kind not in IN_KINDS | OUT_KINDS:
        raise CashboxError(f"Unknown cashbox entry kind '{kind}'.", code="bad_kind")

    _assert_open(cashbox)
    amount = _validated_amount(amount)

    if kind == CashboxEntryKind.OPENING and cashbox.entries.exists():
        raise CashboxError(
            "An opening balance is the first row in a cashbox, not a later one.",
            code="cashbox_not_empty",
        )

    signed = amount if kind in IN_KINDS else -amount
    return _append(
        cashbox=cashbox,
        kind=kind,
        amount=signed,
        occurred_on=occurred_on,
        reason=_reason_for(cashbox.team, kind, reason),
        description=description,
        counterparty=counterparty,
        reference=reference,
        source_ledger_entry=source_ledger_entry,
        actor=actor,
    )


def record_income(*, cashbox: Cashbox, amount: int, **fields) -> CashboxEntry:
    """Money in. ``amount`` positive."""
    return record_entry(cashbox=cashbox, kind=CashboxEntryKind.INCOME, amount=amount, **fields)


def record_expense(*, cashbox: Cashbox, amount: int, **fields) -> CashboxEntry:
    """Money out. ``amount`` positive — the kind supplies the minus."""
    return record_entry(cashbox=cashbox, kind=CashboxEntryKind.EXPENSE, amount=amount, **fields)


def set_opening_balance(*, cashbox: Cashbox, amount: int, **fields) -> CashboxEntry:
    """What was already in the drawer when the team started using this screen."""
    return record_entry(cashbox=cashbox, kind=CashboxEntryKind.OPENING, amount=amount, **fields)


@transaction.atomic
def bank_client_payment(
    *,
    cashbox: Cashbox,
    ledger_entry,
    actor=None,
    occurred_on: date | None = None,
    description: str = "",
    reference: str = "",
) -> CashboxEntry:
    """Put a client's payment into a box.

    Called by :func:`apps.crm.ledger.record_payment` when it is handed a
    ``cashbox``, and available on its own for money that reached the drawer
    after the ledger row was written.

    The ledger stores a payment as a negative number — the client owes less.
    Here the same event is positive — the team holds more. Flipping the sign is
    this function's whole job, and it is the only place the two conventions
    meet.
    """
    from apps.crm.models import LedgerEntry, LedgerEntryKind  # local: crm imports this back

    _assert_open(cashbox)

    # Locked first, so two tellers banking one payment queue here rather than
    # both passing the check below — the link is a ForeignKey now, so nothing
    # in the database would stop the second.
    ledger_entry = (
        LedgerEntry.objects.select_for_update().select_related("client").get(pk=ledger_entry.pk)
    )

    if ledger_entry.client.team_id != cashbox.team_id:
        raise CashboxError("That payment belongs to another team.", code="wrong_team")
    if ledger_entry.currency != cashbox.currency:
        raise CashboxError(
            f"That payment is in {ledger_entry.currency}, and this cashbox holds "
            f"{cashbox.currency}.",
            code="currency_mismatch",
        )
    if ledger_entry.kind != LedgerEntryKind.PAYMENT:
        raise CashboxError(
            "Only a payment can be banked. Post the movement directly instead.",
            code="not_a_payment",
        )
    if ledger_entry.is_reversed:
        # The ledger says this money was never received; a drawer holding it
        # would be holding cash no statement can explain.
        raise CashboxError(
            "That payment was reversed on the ledger, so there is nothing to bank.",
            code="payment_reversed",
        )
    # A banking row that was reversed has given the money back, so the payment
    # is free to go into another box — how a payment put in the wrong drawer
    # reaches the right one.
    if CashboxEntry.objects.filter(
        source_ledger_entry=ledger_entry, reversal__isnull=True
    ).exists():
        raise CashboxError("That payment is already in a cashbox.", code="already_banked")

    return _append(
        cashbox=cashbox,
        kind=CashboxEntryKind.INCOME,
        # The ledger holds a payment negative; the drawer holds it positive.
        amount=-ledger_entry.amount,
        occurred_on=occurred_on or ledger_entry.occurred_on,
        # The system's own row for this, on this team: a banked payment is
        # posted by the code, so it is not the person's reason to choose.
        reason=_system_reason(cashbox.team, CLIENT_PAYMENT_REASON_CODE),
        description=description or f"Payment from {ledger_entry.client.name}",
        counterparty=ledger_entry.client.name,
        reference=reference or ledger_entry.reference,
        source_ledger_entry=ledger_entry,
        actor=actor,
    )


@transaction.atomic
def reverse_entry(
    *,
    entry: CashboxEntry,
    actor=None,
    reason: str = "",
    occurred_on: date | None = None,
    via_source: bool = False,
) -> CashboxEntry:
    """Undo a row by posting its opposite.

    Nothing is edited and nothing is deleted, so the book shows the mistake,
    the correction, and who made it.

    A row that paid a supplier is refused here unless the supplier's book is
    the caller (``via_source``). The payment and the cash leaving were one
    event; undoing only the cash would leave the debt marked paid with the
    money back in the drawer. A banked *client* payment has no such guard,
    because banking it was a separate act from receiving it.

    A closed box is refused, whoever the caller: it was closed at zero, and a
    reversal landing in it afterwards is money in a drawer nobody can post
    against. Reopen it, reverse, and move the money out again.
    """
    locked = CashboxEntry.objects.select_for_update().select_related("cashbox").get(pk=entry.pk)
    _assert_open(locked.cashbox)
    if locked.kind == CashboxEntryKind.REVERSAL:
        raise CashboxError("A reversal cannot itself be reversed.", code="already_reversal")
    if CashboxEntry.objects.filter(reverses=locked).exists():
        raise CashboxError("That entry has already been reversed.", code="already_reversed")
    if not via_source and hasattr(locked, "supplier_entry"):
        raise CashboxError(
            "This paid a supplier. Reverse the payment on the supplier's page, which "
            "puts the money back here as well.",
            code="reverse_at_source",
        )

    return _append(
        cashbox=locked.cashbox,
        kind=CashboxEntryKind.REVERSAL,
        amount=-locked.amount,
        occurred_on=occurred_on,
        # The reason travels with the row, so the report cancels in the bucket
        # the original landed in rather than in a bucket of its own.
        reason=locked.reason,
        description=f"Reversal of {locked.get_kind_display().lower()}",
        counterparty=locked.counterparty,
        # The reversal releases the banked payment rather than claiming it: a
        # reversal naming the payment would read as a second banking of it.
        source_ledger_entry=None,
        actor=actor,
        reverses=locked,
        reversal_reason=reason,
    )


def _append(
    *,
    cashbox: Cashbox,
    kind: str,
    amount: int,
    reason: CashboxReason,
    occurred_on: date | None = None,
    description: str = "",
    counterparty: str = "",
    reference: str = "",
    source_ledger_entry=None,
    actor=None,
    reverses: CashboxEntry | None = None,
    reversal_reason: str = "",
) -> CashboxEntry:
    """The one place a cashbox row is written."""
    return CashboxEntry.objects.create(
        cashbox=cashbox,
        kind=kind,
        amount=amount,
        occurred_on=occurred_on or timezone.localdate(),
        reason=reason,
        description=description,
        counterparty=counterparty,
        reference=reference,
        source_ledger_entry=source_ledger_entry,
        reverses=reverses,
        reversal_reason=reversal_reason,
        created_by=actor,
    )


# --- reading it back --------------------------------------------------------


def balance(cashbox: Cashbox) -> Money:
    """What is in one box right now. ``SUM(amount)``, nothing cached."""
    return Money(CashboxEntry.objects.for_cashbox(cashbox).balance(), cashbox.currency)


def team_balances(team) -> dict[str, Money]:
    """What the team is holding, per currency, across every box.

    Every currency the deployment quotes is present, zero included, so a
    dashboard renders the same shape whether or not a USD box exists. Boxes are
    summed inside a currency and never across one.
    """
    totals = dict.fromkeys(Currency.values, 0)
    rows = (
        CashboxEntry.objects.for_team(team)
        .values("cashbox__currency")
        .annotate(total=Sum("amount"))
    )
    for row in rows:
        currency = row["cashbox__currency"]
        if currency in totals:  # a currency retired from the choices
            totals[currency] = row["total"] or 0
    return {currency: Money(total, currency) for currency, total in totals.items()}


def cashbox_positions(team, *, include_closed: bool = False) -> list[dict]:
    """Every box with what it holds, in one query.

    The balance is annotated rather than looped, so a team with thirty boxes
    costs the same as a team with one.
    """
    boxes = Cashbox.objects.for_team(team)
    if not include_closed:
        boxes = boxes.open()

    rows = []
    for box in boxes.annotate(total=Sum("entries__amount"), movements=Count("entries")):
        rows.append(
            {
                "cashbox": box,
                "balance": Money(box.total or 0, box.currency),
                "movements": box.movements,
            }
        )
    return rows


def statement(
    cashbox: Cashbox, *, since: date | None = None, until: date | None = None
) -> list[dict]:
    """Every movement in one box, oldest first, with a running balance.

    The running total is computed here rather than stored, which is the whole
    point: it can only ever agree with the rows above it.

    ``since`` narrows what is shown, not what is counted — the opening figure
    is the balance on the day before, so a month's page still starts where the
    previous one ended.
    """
    entries = (
        CashboxEntry.objects.for_cashbox(cashbox)
        # See the note in views.py: `reversal` is read on every row.
        .select_related("created_by", "cashbox", "reversal", "supplier_entry").order_by(
            "occurred_on", "created_at"
        )
    )

    running = 0
    if since is not None:
        running = CashboxEntry.objects.for_cashbox(cashbox).filter(occurred_on__lt=since).balance()
        entries = entries.filter(occurred_on__gte=since)
    if until is not None:
        entries = entries.filter(occurred_on__lte=until)

    rows = []
    for entry in entries:
        running += entry.amount
        rows.append({"entry": entry, "balance": Money(running, cashbox.currency)})
    return rows


def opening_balance(cashbox: Cashbox, since: date) -> Money:
    """What the box held at the close of the day before ``since``."""
    total = CashboxEntry.objects.for_cashbox(cashbox).filter(occurred_on__lt=since).balance()
    return Money(total, cashbox.currency)


def reason_totals(
    team,
    *,
    currency: str,
    since: date | None = None,
    until: date | None = None,
    cashbox: Cashbox | None = None,
) -> list[dict]:
    """What the money went on, grouped by reason, in one currency.

    In and out are reported as separate figures for the same reason rather than
    netted: a reason that took 10 000 000 in and paid 10 000 000 out is not the
    same as one nothing happened in, and a single zero would say it was.
    Reversals carry the reason of the row they undo, so they land in the same
    bucket and cancel there.
    """
    currency = _validated_currency(currency)

    entries = CashboxEntry.objects.for_team(team).in_currency(currency)
    if cashbox is not None:
        entries = entries.for_cashbox(cashbox)
    if since is not None:
        entries = entries.filter(occurred_on__gte=since)
    if until is not None:
        entries = entries.filter(occurred_on__lte=until)

    buckets: dict[str, dict] = {}
    for row in entries.values("reason__code", "reason__name").annotate(
        incoming=Sum("amount", filter=Q(amount__gt=0)),
        outgoing=Sum("amount", filter=Q(amount__lt=0)),
        movements=Count("id"),
    ):
        code = row["reason__code"]
        bucket = buckets.setdefault(
            code,
            {
                "reason": code,
                "reason_name": row["reason__name"],
                "incoming": 0,
                "outgoing": 0,
                "movements": 0,
            },
        )
        bucket["incoming"] += row["incoming"] or 0
        # Stored negative; reported as the positive amount that left.
        bucket["outgoing"] += -(row["outgoing"] or 0)
        bucket["movements"] += row["movements"]

    return [
        {
            "reason": bucket["reason"],
            "reason_name": bucket["reason_name"],
            "currency": currency,
            "incoming": Money(bucket["incoming"], currency),
            "outgoing": Money(bucket["outgoing"], currency),
            "net": Money(bucket["incoming"] - bucket["outgoing"], currency),
            "movements": bucket["movements"],
        }
        for bucket in sorted(buckets.values(), key=lambda item: item["reason_name"])
    ]


# --- the shape of it over time ----------------------------------------------

#: How wide a bucket in :func:`balance_series` is. A day for a month, a month
#: for a year; the caller picks, and the frontend infers one from the range.
INTERVAL_DAY = "day"
INTERVAL_WEEK = "week"
INTERVAL_MONTH = "month"
SERIES_INTERVALS = (INTERVAL_DAY, INTERVAL_WEEK, INTERVAL_MONTH)


def balance_series(
    team,
    *,
    currency: str,
    since: date | None = None,
    until: date | None = None,
    interval: str = INTERVAL_MONTH,
    cashbox: Cashbox | None = None,
) -> dict:
    """In, out and the running balance, bucketed for a chart.

    This is the one read that answers a question the reason report cannot: not
    *what* the money went on but *when*. It is derived the same way as
    everything else here — ``SUM(amount)`` over the append-only rows — and never
    cached, so a point on the line can only ever agree with the ledger under it.

    ``opening`` is what the scope held the day before ``since``; each bucket's
    ``balance`` is that plus the net of every bucket before it. Empty buckets
    are filled, so a quiet week is a flat point on the line rather than a gap
    the reader has to infer. One currency at a time, for the same reason as
    everywhere else: there is no exchange rate to sum across.
    """
    currency = _validated_currency(currency)
    if interval not in SERIES_INTERVALS:
        raise CashboxError(f"Unknown interval '{interval}'.", code="bad_interval")

    entries = CashboxEntry.objects.for_team(team).in_currency(currency)
    if cashbox is not None:
        entries = entries.for_cashbox(cashbox)

    opening = 0
    if since is not None:
        opening = entries.filter(occurred_on__lt=since).balance()

    scoped = entries
    if since is not None:
        scoped = scoped.filter(occurred_on__gte=since)
    if until is not None:
        scoped = scoped.filter(occurred_on__lte=until)

    # One row per day the scope has anything on; the roll-up into week or month
    # buckets is arithmetic on a handful of dates, not a second database trip.
    daily: dict[date, dict] = {}
    for row in scoped.values("occurred_on").annotate(
        incoming=Sum("amount", filter=Q(amount__gt=0)),
        outgoing=Sum("amount", filter=Q(amount__lt=0)),
        movements=Count("id"),
    ):
        daily[row["occurred_on"]] = {
            "incoming": row["incoming"] or 0,
            # Stored negative; reported as the positive amount that left.
            "outgoing": -(row["outgoing"] or 0),
            "movements": row["movements"],
        }

    start, end = _series_window(daily, since=since, until=until)

    # Roll the days into buckets. Every day lands in exactly one bucket start,
    # whether or not that bucket is in the window, so the lookup below is a
    # direct hit rather than a scan.
    rolled: dict[date, dict] = {}
    for day, totals in daily.items():
        bucket = rolled.setdefault(
            _bucket_start(day, interval), {"incoming": 0, "outgoing": 0, "movements": 0}
        )
        bucket["incoming"] += totals["incoming"]
        bucket["outgoing"] += totals["outgoing"]
        bucket["movements"] += totals["movements"]

    buckets = []
    movement = opening
    cursor = _bucket_start(start, interval)
    last = _bucket_start(end, interval)
    while cursor <= last:
        totals = rolled.get(cursor)
        incoming = totals["incoming"] if totals else 0
        outgoing = totals["outgoing"] if totals else 0
        net = incoming - outgoing
        movement += net
        buckets.append(
            {
                "period": _period(cursor, interval),
                "incoming": incoming,
                "outgoing": outgoing,
                "net": net,
                "balance": movement,
                "movements": totals["movements"] if totals else 0,
            }
        )
        cursor = _step(cursor, interval)

    return {
        "currency": currency,
        "interval": interval,
        "opening": opening,
        "buckets": buckets,
    }


def _series_window(daily: dict, *, since: date | None, until: date | None) -> tuple[date, date]:
    """The first and last day the buckets have to cover.

    An explicit range always wins, even when nothing happened in it: a chart of
    a chosen window should show that window. Without one, the window is what
    the rows themselves span, and an empty scope collapses to a single day so
    there is still a point to draw.
    """
    days = sorted(daily)
    start = since or (days[0] if days else None) or timezone.localdate()
    end = until or (days[-1] if days else None) or start
    if end < start:
        start, end = end, start
    return start, end


def _bucket_start(day: date, interval: str) -> date:
    """The first day of the bucket ``day`` falls in."""
    if interval == INTERVAL_MONTH:
        return day.replace(day=1)
    if interval == INTERVAL_WEEK:
        # Monday, which is how a week reads in Uzbekistan.
        return day - timedelta(days=day.weekday())
    return day


def _step(day: date, interval: str) -> date:
    """The first day of the next bucket."""
    if interval == INTERVAL_MONTH:
        # The 28th plus four days is always in the next month; day 1 of that.
        return (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    if interval == INTERVAL_WEEK:
        return day + timedelta(days=7)
    return day + timedelta(days=1)


def _period(day: date, interval: str) -> str:
    """A bucket's label: ``YYYY-MM`` for a month, ``YYYY-MM-DD`` otherwise."""
    return day.strftime("%Y-%m") if interval == INTERVAL_MONTH else day.isoformat()


# --- helpers ----------------------------------------------------------------


def _assert_open(cashbox: Cashbox) -> None:
    if cashbox.is_closed:
        raise CashboxError("That cashbox is closed.", code="cashbox_closed")


def _validated_amount(amount) -> int:
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise CashboxError("Amounts are whole minor units.", code="bad_amount")
    if amount <= 0:
        raise CashboxError("Amounts are given as a positive number.", code="bad_amount")
    return amount


def _validated_currency(currency: str) -> str:
    code = str(currency).upper()
    if code not in Currency.values:
        raise CashboxError(f"Unknown currency '{currency}'.", code="bad_currency")
    return code


def _validated_name(name: str) -> str:
    cleaned = str(name or "").strip()
    if not cleaned:
        raise CashboxError("A cashbox needs a name.", code="bad_name")
    return cleaned


def _reason_for(team, kind: str, code: str) -> CashboxReason:
    """The reason to store on a movement, from this team's own catalogue.

    An opening balance's reason is the system's to pick, not the caller's, so
    the same row is written whether or not a reason was sent. Money in or out
    must name one: an amount a report cannot place is the problem this module
    exists to prevent.

    The direction is checked here rather than in :func:`_append`, because a
    reversal posts the original's reason against the opposite sign and must
    keep doing so — reversing an income is money leaving under a reason that
    only admits money arriving, and that is correct.
    """
    if kind == CashboxEntryKind.OPENING:
        return _system_reason(team, OPENING_REASON_CODE)
    if not code:
        raise CashboxError("Choose a reason for this movement.", code="reason_required")

    reason = _resolve_reason(team, code)
    if not reason.allows(kind):
        raise CashboxError(
            f"'{reason.name}' is not a reason money can move that way.",
            code="reason_direction",
        )
    return reason


def _resolve_reason(team, code: str) -> CashboxReason:
    """A reason a person is allowed to choose, on this team.

    System rows are excluded here and not only in the serializer's queryset:
    the service is what writes the row, so the rule that a person never posts
    under the system's own reason belongs where it cannot be bypassed by a
    second caller.
    """
    try:
        return CashboxReason.objects.for_team(team).pickable().get(code=code)
    except CashboxReason.DoesNotExist:
        raise CashboxError(f"Unknown reason '{code}'.", code="bad_reason") from None


def _system_reason(team, code: str) -> CashboxReason:
    try:
        return CashboxReason.objects.for_team(team).get(code=code)
    except CashboxReason.DoesNotExist:  # pragma: no cover - seeded on team creation
        raise CashboxError(
            f"The '{code}' reason is missing for this team.", code="bad_reason"
        ) from None


#: Re-exported for the views, which filter on them.
CASHBOX_ENTRY_KINDS = [choice for choice, _label in CashboxEntryKind.choices]

__all__ = [
    "CASHBOX_ENTRY_KINDS",
    "CashboxError",
    "balance",
    "balance_series",
    "bank_client_payment",
    "cashbox_positions",
    "close_cashbox",
    "create_cashbox",
    "create_reason",
    "opening_balance",
    "reason_totals",
    "record_entry",
    "record_expense",
    "record_income",
    "reopen_cashbox",
    "reverse_entry",
    "seed_reasons",
    "set_opening_balance",
    "statement",
    "team_balances",
    "update_cashbox",
    "update_reason",
]
