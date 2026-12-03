"""Who a request comes from: a browser session or a personal API token
(docs/security.md#identity-resolution)."""

from dataclasses import dataclass
from uuid import UUID

from src.common.ids import OwnerId


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    """Signed in by the session cookie. The session's ID derives its CSRF token
    and is what signing out ends."""

    owner_id: OwnerId
    login: str
    session_id: UUID


@dataclass(frozen=True, slots=True)
class TokenIdentity:
    """Signed in by a personal API token in ``Authorization: Bearer``."""

    owner_id: OwnerId
    login: str


# The kind of credential is the type, so code that needs a session's ID can only
# be handed a session.
type Identity = SessionIdentity | TokenIdentity
