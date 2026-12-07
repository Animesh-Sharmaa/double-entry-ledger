"""Immutable Money value object using integer minor units."""

import re
from dataclasses import dataclass

from app.domain.exceptions import CurrencyMismatchError, InvalidAmountError, ValidationError

BIGINT_MIN: int = -(2**63)
BIGINT_MAX: int = 2**63 - 1
_CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")


def validate_currency(currency: object) -> str:
    """Validate a three-letter uppercase ISO currency code."""
    if not isinstance(currency, str) or not _CURRENCY_PATTERN.fullmatch(currency):
        raise ValidationError(f"Currency must be a 3-letter uppercase ISO code (got {currency!r}).")
    return currency


def _validate_minor_units(amount_minor: object) -> int:
    """Ensure monetary amounts are exact integers within PostgreSQL BIGINT bounds."""
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
        raise InvalidAmountError(
            f"Monetary amount must be an integer in minor units "
            f"(got {type(amount_minor).__name__})."
        )
    if amount_minor < BIGINT_MIN or amount_minor > BIGINT_MAX:
        raise InvalidAmountError(
            f"Monetary amount {amount_minor} is outside signed 64-bit integer bounds."
        )
    return amount_minor


@dataclass(frozen=True, slots=True)
class Money:
    """Immutable monetary value in integer minor units (e.g., cents/paise) with currency."""

    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        _validate_minor_units(self.amount_minor)
        validate_currency(self.currency)

    @classmethod
    def zero(cls, currency: str) -> "Money":
        """Create a zero-value Money instance for the given currency."""
        return cls(amount_minor=0, currency=currency)

    def is_zero(self) -> bool:
        """Return True if the amount is zero."""
        return self.amount_minor == 0

    def is_positive(self) -> bool:
        """Return True if the amount is strictly positive."""
        return self.amount_minor > 0

    def is_negative(self) -> bool:
        """Return True if the amount is strictly negative."""
        return self.amount_minor < 0

    def require_positive(self) -> "Money":
        """Return self if strictly positive, otherwise raise InvalidAmountError."""
        if self.amount_minor <= 0:
            raise InvalidAmountError(
                f"Amount must be strictly positive (got {self.amount_minor} {self.currency})."
            )
        return self

    def require_non_zero(self) -> "Money":
        """Return self if non-zero, otherwise raise InvalidAmountError."""
        if self.amount_minor == 0:
            raise InvalidAmountError("Amount must be non-zero.")
        return self

    def _ensure_same_currency(self, other: "Money") -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(f"Cannot combine {self.currency} and {other.currency}.")

    def __add__(self, other: object) -> "Money":
        if not isinstance(other, Money):
            return NotImplemented
        self._ensure_same_currency(other)
        return Money(amount_minor=self.amount_minor + other.amount_minor, currency=self.currency)

    def __sub__(self, other: object) -> "Money":
        if not isinstance(other, Money):
            return NotImplemented
        self._ensure_same_currency(other)
        return Money(amount_minor=self.amount_minor - other.amount_minor, currency=self.currency)

    def __neg__(self) -> "Money":
        return Money(amount_minor=-self.amount_minor, currency=self.currency)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._ensure_same_currency(other)
        return self.amount_minor < other.amount_minor

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._ensure_same_currency(other)
        return self.amount_minor <= other.amount_minor

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._ensure_same_currency(other)
        return self.amount_minor > other.amount_minor

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._ensure_same_currency(other)
        return self.amount_minor >= other.amount_minor
