"""Wire models of the catalog endpoints (docs/api.md#catalog-and-settings)."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import MISSING, BaseModel, ConfigDict, StringConstraints

from src.api.schemas import Date, RequestModel

type InstitutionType = Literal[
    "bank", "broker", "exchange", "pension_provider", "other"
]
type AccountKind = Literal[
    "bank", "term_deposit", "wallet", "exchange", "brokerage", "pension"
]
# Ledger accounts are balanced from their movements, snapshot accounts, such as
# pension savings, from their statements (docs/accounting.md#balances).
type TrackingMode = Literal["ledger", "snapshot"]
type AccountStatus = Literal["open", "closed"]

# An ISO 3166-1 alpha-2 or ISO 4217 code. A code of the right form that the
# reference list doesn't hold gets unknown_country or unknown_currency.
CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Name = Annotated[str, StringConstraints(min_length=1)]


class NewInstitution(RequestModel):
    name: Name
    type: InstitutionType
    country: CountryCode


class InstitutionChanges(RequestModel):
    """The fields to change. A field left out keeps its value, and none can be
    cleared."""

    name: Name | MISSING = MISSING
    type: InstitutionType | MISSING = MISSING
    country: CountryCode | MISSING = MISSING


class InstitutionFilters(BaseModel):
    """The query string of the institution list. A filter left out matches
    every institution."""

    country: CountryCode | None = None
    type: InstitutionType | None = None


class Institution(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    type: InstitutionType
    country: str


class NewAccount(RequestModel):
    """A new account. ``institution_id`` is left out for a self-custody wallet,
    or for a pension account whose provider is unknown. A currency listed twice
    is held once."""

    kind: AccountKind
    label: Name
    tracking_mode: TrackingMode
    institution_id: UUID | None = None
    currencies: frozenset[CurrencyCode] = frozenset()
    custody_country: CountryCode | None = None
    opened_on: Date | None = None


class AccountChanges(RequestModel):
    """The fields to change. A field left out keeps its value, and none can be
    cleared. ``closed_on`` closes the account, and ``institution_id`` records a
    pension provider once it is known. A new label renames the account, which
    keeps its ID."""

    label: Name | MISSING = MISSING
    closed_on: Date | MISSING = MISSING
    institution_id: UUID | MISSING = MISSING


class AccountFilters(BaseModel):
    """The query string of the account list. A filter left out matches every
    account."""

    institution_id: UUID | None = None
    kind: AccountKind | None = None
    status: AccountStatus | None = None


class Account(BaseModel):
    """An account. It is ``open`` until it has a closing date."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    institution_id: UUID | None
    kind: AccountKind
    label: str
    tracking_mode: TrackingMode
    currencies: list[str]
    custody_country: str | None
    opened_on: Date | None
    closed_on: Date | None
    status: AccountStatus
