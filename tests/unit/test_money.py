"""Unit tests for the Money value object."""

from dataclasses import FrozenInstanceError

import pytest
from app.domain.exceptions import CurrencyMismatchError, InvalidAmountError, ValidationError
from app.domain.money import BIGINT_MAX, BIGINT_MIN, Money
from hypothesis import given
from hypothesis import strategies as st


def test_money_creation_and_predicates() -> None:
    """Valid Money instances support positive, negative, and zero values."""
    pos = Money(1500, "USD")
    neg = Money(-250, "USD")
    zero = Money.zero("EUR")

    assert pos.amount_minor == 1500
    assert pos.currency == "USD"
    assert pos.is_positive()
    assert not pos.is_negative()
    assert not pos.is_zero()

    assert neg.is_negative()
    assert not neg.is_positive()
    assert not neg.is_zero()

    assert zero.is_zero()
    assert zero.amount_minor == 0
    assert zero.currency == "EUR"


@pytest.mark.parametrize("bad_currency", ["", "US", "USDD", "usd", "UsD", "12A", "USD ", 123, None])
def test_money_rejects_invalid_currency(bad_currency: object) -> None:
    """Currency codes must be 3-letter uppercase ASCII."""
    with pytest.raises(ValidationError):
        Money(100, bad_currency)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_amount",
    [12.34, 1.0, True, False, "100", None, BIGINT_MIN - 1, BIGINT_MAX + 1],
)
def test_money_rejects_invalid_amounts(bad_amount: object) -> None:
    """Non-integer, boolean, float, and out-of-range amounts are rejected."""
    with pytest.raises(InvalidAmountError):
        Money(bad_amount, "USD")  # type: ignore[arg-type]


def test_money_is_immutable() -> None:
    """Money attributes cannot be mutated after construction."""
    money = Money(500, "USD")
    with pytest.raises(FrozenInstanceError):
        money.amount_minor = 600  # type: ignore[misc]


def test_money_arithmetic_and_comparisons() -> None:
    """Money supports safe addition, subtraction, negation, equality, and ordering."""
    a = Money(500, "USD")
    b = Money(200, "USD")

    assert a + b == Money(700, "USD")
    assert a - b == Money(300, "USD")
    assert -a == Money(-500, "USD")

    assert b < a
    assert b <= a
    assert a <= Money(500, "USD")
    assert a > b
    assert a >= b
    assert a >= Money(500, "USD")

    assert a != Money(500, "EUR")
    raw_int: object = 500
    assert a != raw_int


def test_money_currency_mismatch_raises() -> None:
    """Mixing currencies in arithmetic or comparisons raises CurrencyMismatchError."""
    usd = Money(100, "USD")
    eur = Money(100, "EUR")

    with pytest.raises(CurrencyMismatchError):
        _ = usd + eur
    with pytest.raises(CurrencyMismatchError):
        _ = usd - eur
    with pytest.raises(CurrencyMismatchError):
        _ = usd < eur
    with pytest.raises(CurrencyMismatchError):
        _ = usd <= eur
    with pytest.raises(CurrencyMismatchError):
        _ = usd > eur
    with pytest.raises(CurrencyMismatchError):
        _ = usd >= eur


def test_money_boundary_overflow_rejected() -> None:
    """Arithmetic exceeding 64-bit signed integer bounds raises InvalidAmountError."""
    max_money = Money(BIGINT_MAX, "USD")
    min_money = Money(BIGINT_MIN, "USD")

    with pytest.raises(InvalidAmountError):
        _ = max_money + Money(1, "USD")
    with pytest.raises(InvalidAmountError):
        _ = min_money - Money(1, "USD")
    with pytest.raises(InvalidAmountError):
        _ = -min_money


def test_money_require_positive_and_non_zero() -> None:
    """require_positive and require_non_zero enforce sign constraints."""
    assert Money(1, "USD").require_positive() == Money(1, "USD")
    assert Money(-1, "USD").require_non_zero() == Money(-1, "USD")

    with pytest.raises(InvalidAmountError):
        Money(0, "USD").require_positive()
    with pytest.raises(InvalidAmountError):
        Money(-5, "USD").require_positive()
    with pytest.raises(InvalidAmountError):
        Money(0, "USD").require_non_zero()


@given(
    a=st.integers(min_value=-1_000_000_000, max_value=1_000_000_000),
    b=st.integers(min_value=-1_000_000_000, max_value=1_000_000_000),
    currency=st.sampled_from(["USD", "EUR", "INR", "GBP"]),
)
def test_money_arithmetic_properties(a: int, b: int, currency: str) -> None:
    """Property-based checks for Money addition, subtraction, and additive inverse."""
    ma = Money(a, currency)
    mb = Money(b, currency)

    assert ma + mb == mb + ma
    assert (ma - ma).is_zero()
    assert ma + (-ma) == Money.zero(currency)
    assert (ma + mb) - mb == ma
