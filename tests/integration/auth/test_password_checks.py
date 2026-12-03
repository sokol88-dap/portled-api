"""How many password checks one API process runs at once
(docs/security.md#passwords).

Each Argon2id check takes 64 MiB, so sign-ins sent together must not all hash at
once. The test counts the checks that overlap while the real ones run.
"""

import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest

from src.auth import sessions
from src.auth.passwords import password_matches
from src.auth.routes import MAX_CONCURRENT_SIGN_INS

SIGN_INS = 12
PRESESSION_COOKIE = "__Host-portled_presession"
CSRF_FIELD = re.compile(r'name="_csrf" value="([^"]+)"')
PRESESSION = re.compile(rf"{PRESESSION_COOKIE}=([^;]+)")


def test_password_checks_run_at_most_a_few_at_once(
    live_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = 0
    peak = 0
    lock = threading.Lock()

    def counted_check(password_hash: str | None, password: str) -> bool:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        try:
            return password_matches(password_hash, password)
        finally:
            with lock:
                running -= 1

    # Replaced where the sign-in service looks it up.
    monkeypatch.setattr(sessions, "password_matches", counted_check)
    # The cookie is Secure, which a client keeps out of plain HTTP, so the test
    # sends it itself.
    page = httpx2.get(f"{live_server}/login")
    token, presession = (
        CSRF_FIELD.search(page.text),
        PRESESSION.search(page.headers["set-cookie"]),
    )
    assert token is not None and presession is not None
    barrier = threading.Barrier(SIGN_INS)

    def sign_in(_: int) -> int:
        form = {
            "login": f"nobody-{secrets.token_hex(4)}",
            "password": "not the password",
            "_csrf": token[1],
        }
        barrier.wait()
        return httpx2.post(
            f"{live_server}/api/v1/auth/login",
            data=form,
            headers={"Cookie": f"{PRESESSION_COOKIE}={presession[1]}"},
        ).status_code

    with ThreadPoolExecutor(SIGN_INS) as pool:
        statuses = list(pool.map(sign_in, range(SIGN_INS)))

    assert statuses == [401] * SIGN_INS
    assert 1 <= peak <= MAX_CONCURRENT_SIGN_INS
