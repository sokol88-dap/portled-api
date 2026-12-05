"""The reason codes of error responses, in one place (docs/api.md#reason-codes).

An error's ``reason`` and each field-level reason that Portled sets come from here.
A field's reason can also be Pydantic's own error type, such as ``missing``, and an
error the framework raises is named after its HTTP status, such as ``not_found``.
"""

from typing import Final

INVALID_HOST: Final = "invalid_host"
NOT_AUTHENTICATED: Final = "not_authenticated"
INVALID_TOKEN: Final = "invalid_token"
ACCESS_DENIED: Final = "access_denied"
ACCOUNT_DISABLED: Final = "account_disabled"
VALIDATION_ERROR: Final = "validation_error"
INTERNAL_SERVER_ERROR: Final = "internal_server_error"
IDENTITY_PROVIDER_UNAVAILABLE: Final = "identity_provider_unavailable"

# Field-level reasons, which a validation_error lists by field.
EXTRA_FORBIDDEN: Final = "extra_forbidden"
INVALID_DECIMAL: Final = "invalid_decimal"
SCALE_EXCEEDED: Final = "scale_exceeded"
INVALID_DATE: Final = "invalid_date"
INVALID_CURSOR: Final = "invalid_cursor"
UNKNOWN_CURRENCY: Final = "unknown_currency"
UNKNOWN_COUNTRY: Final = "unknown_country"
OWNER_OVERRIDE_FORBIDDEN: Final = "owner_override_forbidden"


class NotFound(Exception):
    """The record is missing or belongs to another owner, and the two can't be
    told apart: the owner's row policy hides the other owners' rows
    (docs/security.md#status-code-semantics). A command that refers to such a
    record gets the same answer."""


class InvalidField(Exception):
    """A field that only the database can refuse, such as a code that a
    reference list doesn't hold. ``path`` is the field's dotted path in the
    request and ``reason`` a field-level reason from this module."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(reason)
        self.path = path
        self.reason = reason
