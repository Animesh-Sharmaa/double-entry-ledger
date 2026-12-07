"""Pure Python domain exception hierarchy.

These exceptions express business-rule violations without coupling to HTTP
status codes or database drivers.
"""


class DomainError(Exception):
    """Base exception for all domain-level errors."""


class ValidationError(DomainError):
    """Raised when domain input or value-object invariants fail."""


class InvalidAmountError(ValidationError):
    """Raised for non-integer, out-of-range, or invalid monetary amounts."""


class CurrencyMismatchError(DomainError):
    """Raised when an operation mixes incompatible currencies."""


class InvalidAccountStateError(DomainError):
    """Raised when an account is not in an eligible state for an operation."""


class InsufficientFundsError(DomainError):
    """Raised when a debit would exceed an account's available funds and overdraft limit."""


class InvalidTransactionError(DomainError):
    """Raised when transaction structure or double-entry invariants are violated."""


class InvalidDomainOperationError(DomainError):
    """Raised when a requested domain operation is not permitted."""
