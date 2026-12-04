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
OWNER_OVERRIDE_FORBIDDEN: Final = "owner_override_forbidden"
