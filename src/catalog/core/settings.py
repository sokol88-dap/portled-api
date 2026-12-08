"""An owner's settings (docs/data-model.md#catalog)."""

from dataclasses import dataclass

DEFAULT_CURRENCY = "USD"


@dataclass(frozen=True, slots=True)
class OwnerSettings:
    """Cloud models see a document only once ``allow_cloud_processing`` is on."""

    display_currency: str = DEFAULT_CURRENCY
    goal_currency: str = DEFAULT_CURRENCY
    spending_currency: str | None = None
    spending_country: str | None = None
    allow_cloud_processing: bool = False
