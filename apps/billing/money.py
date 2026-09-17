"""Money is stored as an integer count of minor units.

Never as a float, and never as a Decimal that a driver may round on the way in
or out. One invoice line is ``unit_amount * quantity`` exactly, in whole minor
units, so a total can be compared to a gateway's reported amount with ``==``.

``Money`` is the value object the services pass around; the database columns are
plain ``BigIntegerField`` + a three-letter currency code, because two columns
index and aggregate where a composite type would not.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

# ISO 4217 exponents for the currencies this deployment quotes in. Anything not
# listed falls back to 2, which is right for the overwhelming majority.
EXPONENTS: dict[str, int] = {
    "UZS": 2,
    "USD": 2,
    "EUR": 2,
    "RUB": 2,
    "JPY": 0,
    "KRW": 0,
}

DEFAULT_EXPONENT = 2


def exponent(currency: str) -> int:
    return EXPONENTS.get(currency.upper(), DEFAULT_EXPONENT)


@dataclass(frozen=True, slots=True)
class Money:
    """An exact amount in minor units of ``currency``."""

    amount: int
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, int) or isinstance(self.amount, bool):
            raise TypeError("Money.amount must be an int of minor units.")
        object.__setattr__(self, "currency", self.currency.upper())

    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(0, currency)

    @classmethod
    def from_major(cls, value: str | int | Decimal, currency: str) -> Money:
        """Parse a human-facing amount ("120.50") into minor units."""
        scale = Decimal(10) ** exponent(currency)
        quantised = (Decimal(str(value)) * scale).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        return cls(int(quantised), currency)

    @property
    def major(self) -> Decimal:
        return Decimal(self.amount) / (Decimal(10) ** exponent(self.currency))

    def _same_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise ValueError(f"Cannot mix {self.currency} and {other.currency}.")

    def __add__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.amount - other.amount, self.currency)

    def __mul__(self, factor: int) -> Money:
        if not isinstance(factor, int) or isinstance(factor, bool):
            raise TypeError("Money can only be multiplied by a whole quantity.")
        return Money(self.amount * factor, self.currency)

    __rmul__ = __mul__

    def __str__(self) -> str:
        return f"{self.major:.{exponent(self.currency)}f} {self.currency}"


def format_minor(amount: int, currency: str) -> str:
    return str(Money(int(amount), currency))
