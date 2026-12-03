"""The session and pre-session cookies (docs/security.md#sessions-and-cookies,
docs/security.md#csrf)."""

from dataclasses import dataclass

from starlette.responses import Response

# The pre-session only has to outlive one visit to the sign-in form.
_PRESESSION_MAX_AGE = 3600


@dataclass(frozen=True, slots=True)
class Cookies:
    """Over HTTPS the cookies are ``Secure`` and carry the ``__Host-`` prefix, which
    binds them to this host and path ``/``. Local HTTP mode drops both, because a
    browser refuses a ``Secure`` cookie over plain HTTP."""

    secure: bool
    session_max_age: int

    @property
    def session_name(self) -> str:
        return f"{self._prefix}portled_session"

    @property
    def presession_name(self) -> str:
        return f"{self._prefix}portled_presession"

    def set_session(self, response: Response, secret: str) -> None:
        response.set_cookie(
            self.session_name,
            secret,
            max_age=self.session_max_age,
            path="/",
            secure=self.secure,
            httponly=True,
            samesite="lax",
        )

    def expire_session(self, response: Response) -> None:
        response.delete_cookie(
            self.session_name,
            path="/",
            secure=self.secure,
            httponly=True,
            samesite="lax",
        )

    def set_presession(self, response: Response, presession: str) -> None:
        response.set_cookie(
            self.presession_name,
            presession,
            max_age=_PRESESSION_MAX_AGE,
            path="/",
            secure=self.secure,
            httponly=True,
            samesite="strict",
        )

    @property
    def _prefix(self) -> str:
        return "__Host-" if self.secure else ""
