"""The payables book: what a team owes each supplier.

The third append-only book, and it keeps the other two's rules without
exception:

**A balance is ``SUM(amount)`` and nothing else.** Filtered to one supplier and
one currency. No total is cached on the supplier or anywhere else, so there is
nothing that can drift out of step with the rows.

**The sign belongs to the kind.** Every function here takes a positive amount;
a purchase raises the debt, a payment or a return lowers it.

**Corrections never rewrite a row.** :func:`reverse_entry` posts the opposite,
and the statement shows both.

A payment may name a cashbox. The debt falling and the drawer emptying are then
one event, written in one transaction — the same pairing the client ledger has
with a banked payment, run the other way. Unlike a client payment, which can be
banked days later when the statement arrives, a supplier payment made from a
box *is* the money leaving it, so the two are recorded together or not at all,
and reversed together or not at all.

A purchase or a return may also list the goods, line by line, and name the
warehouse they arrive in or leave from. The invoice total is then the sum of
the lines rather than a figure typed beside them, and the stock book
(:mod:`apps.warehouse.stock`) is posted in the same transaction — so the debt
and the cement in the yard are one event, as the debt and the drawer are.
"""

from __future__ import annotations

from datetime import date

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.billing.money import Money

from .models import (
    CREDIT_KINDS,
    DEBIT_KINDS,
    Currency,
    Supplier,
    SupplierEntry,
    SupplierEntryKind,
)
from .services import SupplierError


@transaction.atomic
def record_entry(
    *,
    supplier: Supplier,
    kind: str,
    amount: int | None = None,
    currency: str,
    occurred_on: date | None = None,
    description: str = "",
    reference: str = "",
    cashbox=None,
    cashbox_reason: str = "",
    warehouse=None,
    lines=None,
    actor=None,
) -> SupplierEntry:
    """A purchase, payment or return, with ``amount`` always positive.

    Naming a ``cashbox`` is only meaningful for a payment, and takes the money
    out of that box as an expense under ``cashbox_reason`` — a reason from the
    team's own catalogue, so the report of where money went reads "Materials"
    rather than "Supplier". A cashbox refusal (closed, wrong currency, a reason
    that does not allow money out) takes the ledger row down with it.

    ``lines`` — each a ``product``, a ``quantity`` and a ``unit_price`` — is
    only meaningful for a purchase or a return, and needs the ``warehouse``
    the goods arrive in or leave from. The amount is then the lines' total; a
    caller who also sends one must send the same figure, since two totals for
    one invoice is one of them wrong. Without lines a purchase is what it
    always was — an amount owed, for the excavator hire that no shelf holds.
    """
    if kind == SupplierEntryKind.REVERSAL:
        raise SupplierError("Use reverse_entry to reverse a row.", code="use_reverse")
    if kind not in DEBIT_KINDS | CREDIT_KINDS:
        raise SupplierError(f"Unknown entry kind '{kind}'.", code="bad_kind")

    priced = _priced_lines(supplier, kind, warehouse, lines)
    if priced:
        total = sum(line.cost for line in priced)
        if amount is not None and amount != total:
            raise SupplierError(
                f"The lines add up to {Money(total, str(currency).upper())}, "
                "not the amount given.",
                code="amount_mismatch",
            )
        amount = total

    # Goods that cost nothing — samples, a warranty replacement — still arrive
    # on an invoice, so a priced invoice may total zero. Without lines an
    # amount of nothing records nothing, and stays refused.
    amount = _validated_amount(amount, allow_zero=bool(priced))
    currency = _validated_currency(currency)

    cashbox_entry = None
    if cashbox is not None:
        if kind != SupplierEntryKind.PAYMENT:
            raise SupplierError(
                "Only a payment leaves a cashbox. A purchase on credit or a return "
                "moves no money.",
                code="not_a_payment",
            )
        cashbox_entry = _pay_out(
            supplier=supplier,
            cashbox=cashbox,
            amount=amount,
            currency=currency,
            reason=cashbox_reason,
            occurred_on=occurred_on,
            reference=reference,
            actor=actor,
        )

    entry = _append(
        supplier=supplier,
        kind=kind,
        amount=amount if kind in DEBIT_KINDS else -amount,
        currency=currency,
        occurred_on=occurred_on,
        description=description,
        reference=reference,
        cashbox_entry=cashbox_entry,
        actor=actor,
    )
    if priced:
        from apps.warehouse.services import StockError
        from apps.warehouse.stock import post_supplier_lines

        try:
            post_supplier_lines(entry=entry, warehouse=warehouse, lines=priced, actor=actor)
        except StockError as exc:
            raise SupplierError(str(exc), code=exc.code) from exc
    return entry


@transaction.atomic
def reverse_entry(
    *, entry: SupplierEntry, actor=None, reason: str = "", occurred_on: date | None = None
) -> SupplierEntry:
    """Undo a row by posting its opposite.

    A payment that left a cashbox is put back into it in the same transaction,
    and the cashbox's reversal row is linked to this reversal the way the
    original was linked to the payment — so both books show the correction, and
    neither can be undone again on its own.
    """
    locked = SupplierEntry.objects.select_for_update().get(pk=entry.pk)
    if locked.kind == SupplierEntryKind.REVERSAL:
        raise SupplierError("A reversal cannot itself be reversed.", code="already_reversal")
    if SupplierEntry.objects.filter(reverses=locked).exists():
        raise SupplierError("That entry has already been reversed.", code="already_reversed")

    cashbox_reversal = None
    if locked.cashbox_entry_id is not None:
        # Local import: the cashbox is the older module and must not know
        # about suppliers at import time.
        from apps.cashbox.services import CashboxError
        from apps.cashbox.services import reverse_entry as reverse_cashbox_entry

        try:
            cashbox_reversal = reverse_cashbox_entry(
                entry=locked.cashbox_entry,
                actor=actor,
                reason=reason or "Supplier payment reversed",
                occurred_on=occurred_on,
                via_source=True,
            )
        except CashboxError as exc:
            raise SupplierError(str(exc), code=exc.code) from exc

    reversal = _append(
        supplier=locked.supplier,
        kind=SupplierEntryKind.REVERSAL,
        amount=-locked.amount,
        currency=locked.currency,
        occurred_on=occurred_on,
        description=f"Reversal of {locked.get_kind_display().lower()}",
        cashbox_entry=cashbox_reversal,
        actor=actor,
        reverses=locked,
        reversal_reason=reason,
    )

    # The goods go back the way they came, each line's reversal naming this
    # reversal as its invoice. Goods already used refuse the whole reversal:
    # the debt for cement that is in a foundation is still owed.
    lines = list(locked.stock_movements.all())
    if lines:
        from apps.warehouse.services import StockError
        from apps.warehouse.stock import reverse_movement

        try:
            for line in lines:
                reverse_movement(
                    movement=line,
                    actor=actor,
                    reason=reason,
                    occurred_on=occurred_on,
                    via_source=True,
                    supplier_entry=reversal,
                )
        except StockError as exc:
            raise SupplierError(str(exc), code=exc.code) from exc
    return reversal


def _priced_lines(supplier: Supplier, kind: str, warehouse, lines) -> list:
    """The invoice's goods, validated and priced, or nothing when it lists none."""
    if not lines:
        if warehouse is not None:
            raise SupplierError(
                "A warehouse is named only for goods. List what was bought or returned.",
                code="lines_required",
            )
        return []
    if kind not in (SupplierEntryKind.PURCHASE, SupplierEntryKind.RETURN):
        raise SupplierError(
            "Only a purchase or a return lists goods. A payment moves money.",
            code="lines_not_allowed",
        )
    if warehouse is None:
        raise SupplierError(
            "Goods arrive in, or leave from, a warehouse. Name one.",
            code="warehouse_required",
        )

    from apps.warehouse.services import StockError
    from apps.warehouse.stock import price_lines

    try:
        return price_lines(team=supplier.team, lines=lines)
    except StockError as exc:
        raise SupplierError(str(exc), code=exc.code) from exc


def _pay_out(
    *,
    supplier: Supplier,
    cashbox,
    amount: int,
    currency: str,
    reason: str,
    occurred_on: date | None,
    reference: str,
    actor,
):
    """Take a supplier payment out of a box, or refuse the whole payment."""
    from apps.cashbox.services import CashboxError, record_expense

    if cashbox.team_id != supplier.team_id:
        raise SupplierError("That cashbox belongs to another team.", code="wrong_team")
    if cashbox.currency != currency:
        raise SupplierError(
            f"This payment is in {currency}, and that cashbox holds {cashbox.currency}.",
            code="currency_mismatch",
        )
    try:
        return record_expense(
            cashbox=cashbox,
            amount=amount,
            reason=reason,
            occurred_on=occurred_on,
            description=f"Payment to {supplier.name}",
            counterparty=supplier.name,
            reference=reference,
            actor=actor,
        )
    except CashboxError as exc:
        raise SupplierError(str(exc), code=exc.code) from exc


def _append(
    *,
    supplier: Supplier,
    kind: str,
    amount: int,
    currency: str,
    occurred_on: date | None = None,
    description: str = "",
    reference: str = "",
    cashbox_entry=None,
    actor=None,
    reverses: SupplierEntry | None = None,
    reversal_reason: str = "",
) -> SupplierEntry:
    """The one place a payables row is written."""
    return SupplierEntry.objects.create(
        supplier=supplier,
        kind=kind,
        amount=amount,
        currency=currency,
        occurred_on=occurred_on or timezone.localdate(),
        description=description,
        reference=reference,
        cashbox_entry=cashbox_entry,
        reverses=reverses,
        reversal_reason=reversal_reason,
        created_by=actor,
    )


# --- reading it back --------------------------------------------------------


def balances(supplier: Supplier) -> dict[str, Money]:
    """What the team owes one supplier, per currency. Positive means owed.

    Every currency is present, zero included, so a screen renders the same
    shape whether or not anything was ever bought in USD.
    """
    return _totals(SupplierEntry.objects.for_supplier(supplier))


def team_payables(team) -> dict[str, Money]:
    """What the team owes all its suppliers together, per currency.

    Summed per currency and never across: there is no exchange rate here.
    """
    return _totals(SupplierEntry.objects.filter(supplier__team=team))


def statement(supplier: Supplier, currency: str) -> list[dict]:
    """Every movement in one currency, oldest first, with a running balance.

    The running total is computed, not stored, so it can only ever agree with
    the rows above it.
    """
    currency = _validated_currency(currency)
    entries = (
        SupplierEntry.objects.for_supplier(supplier)
        .in_currency(currency)
        # Reverse OneToOnes the serializer reads on every row.
        .select_related("created_by", "reversal", "cashbox_entry__cashbox")
        .prefetch_related("stock_movements__product", "stock_movements__warehouse")
        .order_by("occurred_on", "created_at")
    )
    running = 0
    rows = []
    for entry in entries:
        running += entry.amount
        rows.append({"entry": entry, "balance": Money(running, currency)})
    return rows


def _totals(queryset) -> dict[str, Money]:
    totals = dict.fromkeys(Currency.values, 0)
    for row in queryset.values("currency").annotate(total=Sum("amount")):
        totals[row["currency"]] = row["total"] or 0
    return {currency: Money(total, currency) for currency, total in totals.items()}


def _validated_amount(amount, *, allow_zero: bool = False) -> int:
    if amount is None:
        raise SupplierError(
            "Give an amount, or list the goods and let them add up.", code="bad_amount"
        )
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise SupplierError("Amounts are whole minor units.", code="bad_amount")
    if amount < 0 or (amount == 0 and not allow_zero):
        raise SupplierError("Amounts are given as a positive number.", code="bad_amount")
    return amount


def _validated_currency(currency: str) -> str:
    code = str(currency).upper()
    if code not in Currency.values:
        raise SupplierError(f"Unknown currency '{currency}'.", code="bad_currency")
    return code


__all__ = ["balances", "record_entry", "reverse_entry", "statement", "team_payables"]
