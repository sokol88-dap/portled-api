"""Who a request comes from: the identity an access token vouches for, and the
local user it maps to (docs/security.md#identity-and-access)."""

from dataclasses import dataclass

from src.common.ids import OwnerId

# OpenID Connect Core section 2: sub is at most 255 ASCII characters.
MAX_SUBJECT_LENGTH = 255


def is_valid_subject(subject: str) -> bool:
    """Whether ``subject`` can name an identity: 1 to 255 printable characters.
    A token with any other ``sub`` is refused, so no user may be linked to one."""
    return 0 < len(subject) <= MAX_SUBJECT_LENGTH and subject.isprintable()


@dataclass(frozen=True, slots=True)
class AuthenticatedIdentity:
    """The verified claims of an access token that Portled uses. The rest of the
    token stays in the authentication layer.

    ``issuer`` and ``subject`` together name one identity for good. A user name
    or an email address can change, so neither is kept. ``client_id`` is the
    client the token was issued to, which tells a person's sign-in from a
    service's.
    """

    issuer: str
    subject: str
    roles: frozenset[str]
    client_id: str | None


@dataclass(frozen=True, slots=True)
class CurrentUser:
    """The local user a request acts for. ``owner_id`` scopes every private row
    the request reads or writes."""

    owner_id: OwnerId
    identity: AuthenticatedIdentity
