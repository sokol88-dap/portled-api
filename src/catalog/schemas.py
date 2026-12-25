"""Wire models of the catalog endpoints (docs/api.md#catalog-and-settings)."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationInfo,
    field_validator,
)
from pydantic_core import PydanticCustomError

from src.api.schemas import (
    CurrencyCode,
    Date,
    DecimalStr,
    RateStr,
    RequestModel,
    Text,
)
from src.catalog.core import identifiers
from src.catalog.core.accounts import KINDS_WITHOUT_INSTITUTION
from src.common import errors

type InstitutionType = Literal[
    "bank", "broker", "exchange", "pension_provider", "other"
]
type AccountKind = Literal[
    "bank", "term_deposit", "wallet", "exchange", "brokerage", "pension"
]
type TrackingMode = Literal["ledger", "snapshot"]
type AccountStatus = Literal["open", "closed"]
type AssetClass = Literal["fiat", "security", "crypto"]
type RegisteredClass = Literal["security", "crypto"]
type RateUnit = Literal["percent_per_year"]
type Compounding = Literal["none", "daily", "monthly", "quarterly", "annually"]
type Renewal = Literal["none", "automatic"]
type EarlyWithdrawal = Literal["allowed", "with_penalty", "not_allowed"]
type PaymentKind = Literal["interest", "principal"]

CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
IdentifierText = Annotated[Text, StringConstraints(strip_whitespace=True)]
# The unique index holds keys of at most 2,704 bytes; 128 characters are <= 512.
_STORED_LENGTH = StringConstraints(max_length=128)
IDENTIFIERS_PER_ASSET = 100


class NewInstitution(RequestModel):
    name: Text
    type: InstitutionType
    country: CountryCode


class InstitutionChanges(RequestModel):
    """The fields to change. A field left out keeps its value, and none can be
    cleared."""

    name: Text | MISSING = MISSING
    type: InstitutionType | MISSING = MISSING
    country: CountryCode | MISSING = MISSING


class InstitutionFilters(RequestModel):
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
    """A new account. ``institution_id`` is left out only for a self-custody
    wallet, or for a pension account whose provider is unknown. A currency listed
    twice is held once."""

    kind: AccountKind
    label: Text
    tracking_mode: TrackingMode
    # Validated even when left out, to check it against the kind.
    institution_id: UUID | None = Field(default=None, validate_default=True)
    currencies: list[CurrencyCode] = Field(default_factory=list[CurrencyCode])
    custody_country: CountryCode | None = None
    opened_on: Date | None = None
    # An overdraft or margin account: its fiat may go below zero (A09).
    allow_negative: bool = False

    @field_validator("institution_id")
    @classmethod
    def _named_where_the_kind_needs_one(
        cls, institution_id: UUID | None, info: ValidationInfo
    ) -> UUID | None:
        # kind is validated first. If it's missing, its own error was reported.
        kind = info.data.get("kind")
        if institution_id is None and kind not in (None, *KINDS_WITHOUT_INSTITUTION):
            raise PydanticCustomError(
                errors.MISSING, "Name the institution that holds this account."
            )
        return institution_id


class ExpectedPaymentRequest(RequestModel):
    """A payment the contract says the deposit will make. It is a term, and never
    a movement."""

    due_on: Date
    amount: DecimalStr
    currency: CurrencyCode
    kind: PaymentKind


class DepositTermsRequest(RequestModel):
    """A version of a deposit's terms, in effect from ``effective_on`` until the
    next version. A term left out or ``null`` is one the contract doesn't
    state."""

    effective_on: Date
    rate: RateStr
    rate_unit: RateUnit
    maturity_on: Date | None = None
    compounding: Compounding | None = None
    top_ups: StrictBool | None = None
    renewal: Renewal | None = None
    early_withdrawal: EarlyWithdrawal | None = None
    notes: Text | None = None
    expected_payments: list[ExpectedPaymentRequest] = Field(
        default_factory=list[ExpectedPaymentRequest]
    )


class AccountChanges(RequestModel):
    """The fields to change. A field left out keeps its value, and none can be
    cleared. ``closed_on`` closes the account, and ``institution_id`` records a
    pension provider once it is known. ``opened_on`` corrects the day the account
    opened, which can't fall after its closing day or after a leg already posted
    to it. A new label renames the account, which keeps its ID. ``terms`` adds the
    version of the deposit terms in effect from its ``effective_on``, or replaces
    the version of that date."""

    label: Text | MISSING = MISSING
    opened_on: Date | MISSING = MISSING
    closed_on: Date | MISSING = MISSING
    institution_id: UUID | MISSING = MISSING
    terms: DepositTermsRequest | MISSING = MISSING


class AccountFilters(RequestModel):
    """The query string of the account list. A filter left out matches every
    account. The maturity range compares the maturity of the terms in effect
    today, and both of its bounds count."""

    institution_id: UUID | None = None
    kind: AccountKind | None = None
    status: AccountStatus | None = None
    maturity_from: Date | None = None
    maturity_to: Date | None = None


class AccountQuery(RequestModel):
    """The query string of an account: the day whose deposit terms it shows, by
    default today."""

    as_of: Date | None = None


class ExpectedPayment(BaseModel):
    """A payment the contract says the deposit will make. It is a term, and never
    a movement."""

    model_config = ConfigDict(from_attributes=True)

    due_on: Date
    amount: DecimalStr
    currency: CurrencyCode
    kind: PaymentKind


class DepositTerms(BaseModel):
    """A version of a deposit's terms, in effect from ``effective_on`` until the
    next version. A term left out or ``null`` is one the contract doesn't
    state."""

    model_config = ConfigDict(from_attributes=True)

    effective_on: Date
    rate: RateStr
    rate_unit: RateUnit
    maturity_on: Date | None = None
    compounding: Compounding | None = None
    top_ups: StrictBool | None = None
    renewal: Renewal | None = None
    early_withdrawal: EarlyWithdrawal | None = None
    notes: Text | None = None
    expected_payments: list[ExpectedPayment] = Field(
        default_factory=list[ExpectedPayment]
    )


class Account(BaseModel):
    """An account, with the deposit terms in effect on the day it is shown for.
    It is ``open`` until it has a closing date."""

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
    allow_negative: bool
    status: AccountStatus
    terms: DepositTerms | None


def _isin(value: str) -> str:
    try:
        return identifiers.canonical_isin(value)
    except identifiers.InvalidIsin:
        raise PydanticCustomError(
            errors.INVALID_ISIN,
            "Send an ISIN of 12 characters whose check digit matches.",
        ) from None


Isin = Annotated[IdentifierText, AfterValidator(_isin)]
Symbol = Annotated[
    IdentifierText, AfterValidator(identifiers.canonical_symbol), _STORED_LENGTH
]
Network = Annotated[
    IdentifierText, AfterValidator(identifiers.canonical_network), _STORED_LENGTH
]
ContractAddress = Annotated[
    IdentifierText,
    AfterValidator(identifiers.canonical_contract_address),
    _STORED_LENGTH,
]


class IsinIdentifier(RequestModel):
    """An ISIN, which names a security wherever it trades."""

    model_config = ConfigDict(from_attributes=True)

    scheme: Literal["isin"]
    value: Isin


class TickerIdentifier(RequestModel):
    """A ticker, which names a security only on its exchange."""

    model_config = ConfigDict(from_attributes=True)

    scheme: Literal["ticker"]
    value: Symbol
    exchange: Symbol


class ContractIdentifier(RequestModel):
    """A token's contract address, which names it only on its network."""

    model_config = ConfigDict(from_attributes=True)

    scheme: Literal["contract"]
    value: ContractAddress
    network: Network


AssetIdentifier = Annotated[
    IsinIdentifier | TickerIdentifier | ContractIdentifier,
    Field(discriminator="scheme"),
]
SentIdentifiers = Annotated[
    list[AssetIdentifier], Field(max_length=IDENTIFIERS_PER_ASSET)
]


class NewAsset(RequestModel):
    """A security or a cryptoasset, and the identifiers it is known by. An
    identifier sent twice is held once. A name shared with another asset never
    makes the two one asset."""

    asset_class: RegisteredClass = Field(alias="class")
    name: Text
    identifiers: SentIdentifiers = Field(default_factory=list[AssetIdentifier])


class AssetChanges(RequestModel):
    """The fields to change. A field left out keeps its value, and none can be
    cleared. ``identifiers`` replaces all of the asset's identifiers. The class
    never changes, and neither does the ID."""

    name: Text | MISSING = MISSING
    identifiers: SentIdentifiers | MISSING = MISSING


class AssetFilters(RequestModel):
    """The query string of the asset list. ``q`` is part of the name, in any
    case. ``identifier`` is the value of an identifier of any scheme, or a fiat
    asset's currency code. A filter left out matches every asset."""

    asset_class: AssetClass | None = Field(default=None, alias="class")
    q: Text | None = None
    identifier: IdentifierText | None = None


class Asset(BaseModel):
    """An asset. A fiat asset has its currency in ``fiat_code``, and no other
    asset has one. The identifiers are in canonical form, in order of scheme and
    value."""

    model_config = ConfigDict(
        from_attributes=True, validate_by_name=True, serialize_by_alias=True
    )

    id: UUID
    asset_class: AssetClass = Field(alias="class")
    name: str
    fiat_code: str | None
    identifiers: list[AssetIdentifier]


class Currency(BaseModel):
    """An ISO 4217 currency. ``minor_units`` is how many decimal places the list
    states for it: ``0`` is a known zero, as for the yen, and ``null`` means that it
    states none, as for gold."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    minor_units: int | None


class Country(BaseModel):
    """A country, by its ISO 3166-1 alpha-2 code."""

    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str


class SettingsChanges(RequestModel):
    """The settings to change. A setting left out keeps its value, and none can
    be cleared."""

    display_currency: CurrencyCode | MISSING = MISSING
    goal_currency: CurrencyCode | MISSING = MISSING
    spending_currency: CurrencyCode | MISSING = MISSING
    spending_country: CountryCode | MISSING = MISSING
    allow_cloud_processing: StrictBool | MISSING = MISSING


class Settings(BaseModel):
    """The owner's currency preferences, spending country and consent to cloud
    processing."""

    model_config = ConfigDict(from_attributes=True)

    display_currency: str
    goal_currency: str
    spending_currency: str | None
    spending_country: str | None
    allow_cloud_processing: bool
