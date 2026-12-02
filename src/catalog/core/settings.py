"""An owner's settings (docs/data-model.md#catalog)."""

from dataclasses import dataclass

# The display and goal currency of a new owner, unless the administrator gives
# others (docs/development-plan.md#12-user-provisioning-cli).
DEFAULT_CURRENCY = "USD"


@dataclass(frozen=True, slots=True)
class OwnerSettings:
    """Currencies are ISO 4217 codes and the country an ISO 3166-1 alpha-2 code.
    The database rejects a code its reference lists don't hold."""

    display_currency: str = DEFAULT_CURRENCY
    goal_currency: str = DEFAULT_CURRENCY
    spending_currency: str | None = None
    spending_country: str | None = None
