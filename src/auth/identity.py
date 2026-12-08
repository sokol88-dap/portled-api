"""Who a request comes from: the token's identity and its local user."""

from dataclasses import dataclass

from src.common.ids import OwnerId

MAX_SUBJECT_LENGTH = 255


def is_valid_subject(subject: str) -> bool:
    return 0 < len(subject) <= MAX_SUBJECT_LENGTH and subject.isprintable()


@dataclass(frozen=True, slots=True)
class AuthenticatedIdentity:
    """``(issuer, subject)`` names an identity for good, unlike an email."""

    issuer: str
    subject: str
    roles: frozenset[str]
    client_id: str | None


@dataclass(frozen=True, slots=True)
class CurrentUser:
    owner_id: OwnerId
    identity: AuthenticatedIdentity
