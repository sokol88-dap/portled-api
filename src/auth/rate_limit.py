"""Limits on failed sign-ins, counted in PostgreSQL per login and per client
address (docs/security.md#rate-limiting,
docs/decisions/0008-db-backed-login-throttle.md)."""

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta

from src.auth import repository
from src.auth.repository import FailureCount, ThrottleKey, ThrottleScope
from src.common.clock import Clock
from src.db.uow import UnitOfWork

_SECOND = timedelta(seconds=1)
# Rows of ended windows deleted per attempt, so a cleanup never takes long.
_CLEANUP_BATCH = 100


@dataclass(frozen=True, slots=True)
class ThrottleLimits:
    """Failures allowed per key in each fixed window."""

    per_login: int
    per_ip: int
    window: timedelta


def retry_after(
    count: FailureCount, limit: int, window: timedelta, now: datetime
) -> int | None:
    """Seconds until a key may sign in again, or ``None`` if the attempt that
    ``count`` includes may go ahead. Past its limit, a key waits until its window
    ends."""
    if count.failures <= limit:
        return None
    # Rounded up, so a client that waits exactly this long is let in.
    return -(-(count.window_started_at + window - now) // _SECOND)


def throttle_digest(key: bytes, scope: ThrottleScope, value: str) -> bytes:
    """The keyed digest a login or an address is counted under. A plain hash of
    an IPv4 address could be reversed by trying all 2³² of them.

    The ``throttle|`` label keeps it apart from every other HMAC made with the
    key: the sign-in page signs any pre-session a browser sends as
    ``login|<pre-session>``, which would otherwise equal a login's digest.
    """
    return hmac.digest(key, f"throttle|{scope}|{value}".encode(), hashlib.sha256)


@dataclass(frozen=True, slots=True)
class Admission:
    """A counted attempt: whether it may go ahead, and the address's window that
    counted it."""

    # None if the password may be checked, else the seconds to wait.
    retry_after: int | None
    address: str
    address_window_started_at: datetime


class LoginThrottle:
    """Counts failed sign-ins by normalised login and by client address.

    An attempt is counted before its password is checked, and taken back if it
    succeeds or is refused. So attempts sent at the same moment can't all pass
    the limit before any of them is counted. A login that isn't valid can't belong to a
    user, so only its address is counted.
    """

    def __init__(
        self, uow: UnitOfWork, clock: Clock, limits: ThrottleLimits, key: bytes
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._limits = limits
        self._key = key

    def admit(self, login_normalized: str | None, address: str) -> Admission:
        """Count an attempt for its address, then for its login.

        A refused attempt is taken back from each count it reached, in the same
        transaction, so a refusal never brings a key nearer its limit, and a
        blocked address can't use up anyone's login. The rows stay locked until
        the transaction ends, so attempts sent together still each get a count
        of their own. The address always comes first, so two attempts never wait
        for each other's rows.
        """
        now = self._clock.now()
        window = self._limits.window
        address_key = self._address_key(address)
        with self._uow.system_transaction() as session:
            address_count = repository.count_attempt(session, address_key, now, window)
            wait = retry_after(address_count, self._limits.per_ip, window, now)
            if wait is None and login_normalized is not None:
                login_key = self._login_key(login_normalized)
                login_count = repository.count_attempt(session, login_key, now, window)
                wait = retry_after(login_count, self._limits.per_login, window, now)
                if wait is not None:
                    repository.uncount_attempt(
                        session, login_key, login_count.window_started_at
                    )
            if wait is not None:
                repository.uncount_attempt(
                    session, address_key, address_count.window_started_at
                )
        # A transaction of its own, so the cleanup never holds a row that an
        # attempt is waiting for.
        with self._uow.system_transaction() as session:
            repository.delete_ended_windows(session, now - window, _CLEANUP_BATCH)
        return Admission(wait, address, address_count.window_started_at)

    def forgive(self, login_normalized: str, admitted: Admission) -> None:
        """After a successful sign-in: forget the login's failures, and take the
        attempt back from the address's window that counted it. If that window
        has ended meanwhile, the new one never counted it."""
        with self._uow.system_transaction() as session:
            repository.uncount_attempt(
                session,
                self._address_key(admitted.address),
                admitted.address_window_started_at,
            )
            repository.reset_failures(session, self._login_key(login_normalized))

    def _address_key(self, address: str) -> ThrottleKey:
        return ThrottleKey(
            ThrottleScope.IP, throttle_digest(self._key, ThrottleScope.IP, address)
        )

    def _login_key(self, login_normalized: str) -> ThrottleKey:
        digest = throttle_digest(self._key, ThrottleScope.LOGIN, login_normalized)
        return ThrottleKey(ThrottleScope.LOGIN, digest)
