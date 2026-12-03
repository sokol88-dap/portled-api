"""How long a browser session lasts, and ``GET /auth/me``
(docs/security.md#sessions-and-cookies).

The app runs on a FixedClock, so a test moves time forward instead of waiting.
"""

from datetime import timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest
from sqlalchemy import select

from src.auth import repository
from src.auth.service import disable_user
from src.auth.tables import sessions
from src.common.clock import FixedClock
from src.config import ApiSettings
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import Browser, Credentials, MakeCredentials, OpenBrowser

ME = "/api/v1/auth/me"


@pytest.fixture
def alice(make_credentials: MakeCredentials) -> Credentials:
    return make_credentials("alice")


@pytest.fixture
def signed_in(browser: Browser, alice: Credentials) -> Browser:
    """``browser``, signed in as Alice at the clock's start."""
    browser.sign_in(alice.login, alice.password)
    return browser


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def me_after(browser: Browser, clock: FixedClock, wait: timedelta) -> int:
    clock.advance(wait)
    return browser.client.get(ME).status_code


def test_me_returns_the_signed_in_owners_id_and_login(
    signed_in: Browser, alice: Credentials
) -> None:
    response = signed_in.client.get(ME)

    assert (response.status_code, response.json()) == (
        200,
        {
            "id": str(alice.owner_id),
            "login": alice.login,
            "csrf_token": signed_in.form_token(),
        },
    )


def test_me_is_never_cached(signed_in: Browser) -> None:
    # A shared cache would otherwise hand one owner's identity to another.
    response = signed_in.client.get(ME)

    assert response.headers["cache-control"] == "no-store"


def test_me_without_a_cookie_gets_401_not_authenticated(browser: Browser) -> None:
    assert reason(browser.client.get(ME)) == (401, "not_authenticated")


@pytest.mark.parametrize(
    "cookie",
    ["AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "not base64url!"],
    ids=["unknown", "malformed"],
)
def test_a_cookie_that_names_no_session_gets_401_invalid_session(
    browser: Browser, cookie: str
) -> None:
    browser.client.cookies.set("__Host-portled_session", cookie)

    assert reason(browser.client.get(ME)) == (401, "invalid_session")


def test_a_cookie_that_is_not_ascii_gets_401_invalid_session(
    browser: Browser,
) -> None:
    cookie = "__Host-portled_session=été".encode("latin-1")

    me = browser.client.get(ME, headers={b"Cookie": cookie})
    page = browser.client.get("/login", headers={b"Cookie": cookie})

    assert reason(me) == (401, "invalid_session")
    assert page.status_code == 200


def test_a_session_ends_after_30_idle_minutes(
    signed_in: Browser, clock: FixedClock
) -> None:
    status = me_after(signed_in, clock, timedelta(minutes=30))

    assert status == 401


def test_each_request_keeps_the_session_alive(
    signed_in: Browser, clock: FixedClock
) -> None:
    statuses = [me_after(signed_in, clock, timedelta(minutes=20)) for _ in range(4)]

    assert statuses == [200] * 4


def test_last_seen_is_written_at_most_once_every_5_minutes(
    signed_in: Browser, clock: FixedClock
) -> None:
    # The request at minute 4 doesn't count as activity, so the idle window
    # still runs from the sign-in at minute 0.
    statuses = [
        me_after(signed_in, clock, timedelta(minutes=4)),
        me_after(signed_in, clock, timedelta(minutes=26)),
    ]

    assert statuses == [200, 401]


def test_activity_keeps_a_session_alive_under_a_short_idle_timeout(
    open_browser: OpenBrowser,
    api_settings: ApiSettings,
    alice: Credentials,
    clock: FixedClock,
) -> None:
    # Shorter than the 5 minutes between writes of last_seen_at.
    session = api_settings.session.model_copy(update={"idle_seconds": 240})
    settings = api_settings.model_copy(update={"session": session})
    browser = open_browser(settings)
    browser.sign_in(alice.login, alice.password)

    statuses = [me_after(browser, clock, timedelta(minutes=3)) for _ in range(4)]

    assert statuses == [200] * 4


def test_last_seen_never_moves_back(
    signed_in: Browser, alice: Credentials, clock: FixedClock, api_uow: UnitOfWork
) -> None:
    """A request that resolved the session earlier, but writes last, keeps the
    later time that another request wrote."""
    me_after(signed_in, clock, timedelta(minutes=10))
    seen_at = clock.now()

    with api_uow.owner_transaction(alice.owner_id) as session:
        [session_id] = session.scalars(select(sessions.c.id))
        repository.touch_session(
            session, session_id, seen_at - timedelta(minutes=4), timedelta(minutes=5)
        )
    with api_uow.owner_transaction(alice.owner_id) as session:
        last_seen_at = session.scalar(select(sessions.c.last_seen_at))

    assert last_seen_at == seen_at


def test_a_session_ends_after_8_hours_however_active(
    signed_in: Browser, clock: FixedClock
) -> None:
    statuses = [me_after(signed_in, clock, timedelta(minutes=20)) for _ in range(24)]

    assert statuses == [200] * 23 + [401]


def test_disabling_a_user_ends_their_sessions(
    signed_in: Browser, alice: Credentials, api_uow: UnitOfWork
) -> None:
    disable_user(api_uow, alice.login)

    assert reason(signed_in.client.get(ME)) == (401, "invalid_session")
