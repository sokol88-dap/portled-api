"""Stateless CSRF tokens derived with HMAC (docs/security.md#csrf,
docs/decisions/0009-hmac-csrf-tokens.md)."""

import base64
import hashlib
import hmac
from uuid import UUID


def login_token(key: bytes, presession: str) -> str:
    """The token of the sign-in form, bound to the browser's pre-session cookie."""
    return _token(key, f"login|{presession}")


def session_token(key: bytes, session_id: UUID) -> str:
    """The token of a signed-in session. Revoking the session makes it useless."""
    return _token(key, f"csrf|{session_id}")


def matches(expected: str, submitted: str | None) -> bool:
    """Whether the client sent the expected token, compared in constant time."""
    return submitted is not None and hmac.compare_digest(
        expected.encode(), submitted.encode()
    )


def _token(key: bytes, message: str) -> str:
    digest = hmac.digest(key, message.encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
