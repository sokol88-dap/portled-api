"""The reason codes of error responses, in one place (docs/api.md#reason-codes).

An error's ``reason`` and each field-level reason that Portled sets come from here.
A field's reason can also be Pydantic's own error type, such as ``missing``, and an
error the framework raises is named after its HTTP status, such as ``not_found``.
"""

from typing import Final
from uuid import UUID

INVALID_HOST: Final = "invalid_host"
NOT_AUTHENTICATED: Final = "not_authenticated"
INVALID_TOKEN: Final = "invalid_token"
ACCESS_DENIED: Final = "access_denied"
ACCOUNT_DISABLED: Final = "account_disabled"
VALIDATION_ERROR: Final = "validation_error"
INTERNAL_SERVER_ERROR: Final = "internal_server_error"
IDENTITY_PROVIDER_UNAVAILABLE: Final = "identity_provider_unavailable"
ASSET_IDENTIFIER_EXISTS: Final = "asset_identifier_exists"

# Field-level reasons, which a validation_error lists by field.
MISSING: Final = "missing"
EXTRA_FORBIDDEN: Final = "extra_forbidden"
INVALID_DECIMAL: Final = "invalid_decimal"
SCALE_EXCEEDED: Final = "scale_exceeded"
INVALID_DATE: Final = "invalid_date"
INVALID_CURSOR: Final = "invalid_cursor"
UNKNOWN_CURRENCY: Final = "unknown_currency"
UNKNOWN_COUNTRY: Final = "unknown_country"
OWNER_OVERRIDE_FORBIDDEN: Final = "owner_override_forbidden"
INVALID_ISIN: Final = "invalid_isin"
CLOSED_BEFORE_OPENED: Final = "closed_before_opened"
INSTITUTION_CHANGE_FORBIDDEN: Final = "institution_change_forbidden"
NOT_A_TERM_DEPOSIT: Final = "not_a_term_deposit"


class NotFound(Exception):
    """The record is missing or belongs to another owner, and the two can't be
    told apart: the owner's row policy hides the other owners' rows
    (docs/security.md#status-code-semantics). A command that refers to such a
    record gets the same answer."""


class InvalidFields(Exception):
    """Fields that request validation can't refuse, because the answer depends on
    what the database holds: a code that a reference list doesn't hold, or a
    change that the stored record rules out. Each field is the pair of its dotted
    path in the request and a field-level reason from this module."""

    def __init__(self, *fields: tuple[str, str]) -> None:
        super().__init__(*(reason for _, reason in fields))
        self.fields = fields


class InvalidField(InvalidFields):
    """One such field."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__((path, reason))


class AssetIdentifierExists(Exception):
    """An identifier sent is already another asset's: no two of an owner's assets
    share one. ``asset_id`` is that asset, one of the owner's own."""

    def __init__(self, asset_id: UUID) -> None:
        super().__init__(ASSET_IDENTIFIER_EXISTS)
        self.asset_id = asset_id
