"""An owner's settings (docs/data-model.md#catalog)."""

from dataclasses import dataclass

# The display and goal currency of a new owner, whose user is provisioned on its
# identity's first request (docs/security.md#local-users).
DEFAULT_CURRENCY = "USD"


@dataclass(frozen=True, slots=True)
class OwnerSettings:
    """Currencies are ISO 4217 codes and the country an ISO 3166-1 alpha-2 code.
    The database rejects a code its reference lists don't hold.

    A document is sent to a cloud model only once the owner turns
    ``allow_cloud_processing`` on (docs/security.md#llm-data-handling-and-prompt-injection).
    """

    display_currency: str = DEFAULT_CURRENCY
    goal_currency: str = DEFAULT_CURRENCY
    spending_currency: str | None = None
    spending_country: str | None = None
    allow_cloud_processing: bool = False
