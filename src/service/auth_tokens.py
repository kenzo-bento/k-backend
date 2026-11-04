"""Refresh tokens: "stay signed in" without long-lived access tokens.

Login issues a short-lived JWT access token (service.user) and a refresh
token, a random secret the browser keeps in the HttpOnly ``k_refresh``
cookie. Only its sha256 is stored (migration 0005). Each refresh rotates it:
the presented token is marked as replaced by a new one in the same family,
and a new access token is returned.

* Remember me: a persistent cookie, a 30-day idle expiry that slides on
  every refresh, never past a 90-day absolute cap.
* Not remembered: a session cookie, and 12 hours on the server either way.

Reuse detection: a token that was already replaced or revoked means it was
copied, so its whole family is revoked and the refresh fails. Two
exceptions keep honest browsers signed in:

* Concurrent refreshes. A token replaced within the last GRACE_PERIOD whose
  successor is still valid: two tabs refreshing at once both send the same
  cookie, and the second simply gets an access token. Its cookie is left
  alone, because the browser already holds the successor the first refresh
  set.
* A lost response. The server rotated the token but the browser never got
  the new cookie (the laptop slept, the network dropped, the tab closed, a
  proxy timed out), so it presents the old one again later. If the
  successor was never presented, nobody holds it: it is revoked and the
  old token rotates again. Theft is still caught: once the successor has
  been used, presenting the old token revokes the family as before. A thief
  replaying the old token before the owner's next refresh gets in once, and
  the owner's next refresh then presents a revoked token and revokes the
  family for both.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from data import Connection

REMEMBER_IDLE = timedelta(days=30)
REMEMBER_ABSOLUTE = timedelta(days=90)
SESSION_LIFETIME = timedelta(hours=12)
GRACE_PERIOD = timedelta(seconds=10)
# Rows past expiry or revocation are deleted after this long.
RETENTION = timedelta(days=30)
# At most this many rotations per family per minute, whatever the IP.
FAMILY_REFRESHES_PER_MINUTE = 20

TOKEN_BYTES = 32


class InvalidRefreshToken(Exception):
    """The refresh token is unknown, expired, revoked or reused."""

    def __init__(self, msg: str = "Invalid refresh token"):
        self.msg = msg


class RefreshRateLimited(Exception):
    """Too many refreshes for one token family."""


@dataclass
class Refreshed:
    """The outcome of a login or refresh.

    ``token`` is the new raw refresh token to set as the cookie, or None
    when the cookie must be left alone (the concurrent-refresh grace path).
    """
    user_id: int
    token: str | None
    persistent: bool
    expires_at: datetime


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _insert(conn: Connection, user_id: int, family_id, persistent: bool,
            expires_at: datetime, absolute_expires_at: datetime,
            user_agent: str | None, ip: str | None) -> tuple[str, int]:
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    row = conn.execute(
        """
        INSERT INTO refresh_token
            (user_id, token_hash, family_id, persistent, created_at, expires_at,
             absolute_expires_at, user_agent, ip)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (user_id, hash_token(raw), family_id, persistent, _now(), expires_at,
         absolute_expires_at, (user_agent or "")[:512] or None, ip),
    ).fetchone()
    return raw, row[0]


def issue(conn: Connection, user_id: int, persistent: bool,
          user_agent: str | None = None, ip: str | None = None) -> Refreshed:
    """Start a new token family at login."""
    now = _now()
    if persistent:
        expires_at, absolute = now + REMEMBER_IDLE, now + REMEMBER_ABSOLUTE
    else:
        expires_at = absolute = now + SESSION_LIFETIME

    with conn:
        raw, _ = _insert(conn, user_id, uuid.uuid4(), persistent, expires_at, absolute, user_agent, ip)
    return Refreshed(user_id=user_id, token=raw, persistent=persistent, expires_at=expires_at)


def _revoke_family(conn: Connection, family_id) -> None:
    conn.execute(
        "UPDATE refresh_token SET revoked_at = %s WHERE family_id = %s AND revoked_at IS NULL",
        (_now(), family_id),
    )


def _rotate(conn: Connection, token_id, user_id, family_id, persistent, absolute,
            now, user_agent, ip) -> Refreshed:
    """Replace token ``token_id`` with a new one in its family (inside the
    caller's transaction). Raises RefreshRateLimited past the family limit."""
    recent = conn.execute(
        "SELECT count(*) FROM refresh_token WHERE family_id = %s AND created_at > %s",
        (family_id, now - timedelta(minutes=1)),
    ).fetchone()[0]
    if recent >= FAMILY_REFRESHES_PER_MINUTE:
        raise RefreshRateLimited()

    new_expiry = min(now + (REMEMBER_IDLE if persistent else SESSION_LIFETIME), absolute)
    new_raw, new_id = _insert(conn, user_id, family_id, persistent, new_expiry, absolute, user_agent, ip)
    conn.execute(
        "UPDATE refresh_token SET replaced_by = %s, last_used_at = %s WHERE id = %s",
        (new_id, now, token_id),
    )
    return Refreshed(user_id=user_id, token=new_raw, persistent=persistent, expires_at=new_expiry)


def refresh(conn: Connection, raw: str | None,
            user_agent: str | None = None, ip: str | None = None) -> Refreshed:
    """Rotate a refresh token. Raises InvalidRefreshToken (and, on reuse,
    revokes the family) or RefreshRateLimited."""
    if not raw:
        raise InvalidRefreshToken("No refresh token")

    now = _now()
    reused = False

    with conn:
        row = conn.execute(
            """
            SELECT id, user_id, family_id, persistent, expires_at, absolute_expires_at,
                   revoked_at, replaced_by, last_used_at
            FROM refresh_token WHERE token_hash = %s
            FOR UPDATE
            """,
            (hash_token(raw),),
        ).fetchone()
        if row is None:
            raise InvalidRefreshToken()

        (token_id, user_id, family_id, persistent, expires_at, absolute,
         revoked_at, replaced_by, last_used_at) = row

        if revoked_at is not None:
            _revoke_family(conn, family_id)
            reused = True
        elif replaced_by is not None:
            successor = conn.execute(
                "SELECT expires_at, revoked_at, last_used_at, replaced_by FROM refresh_token"
                " WHERE id = %s FOR UPDATE",
                (replaced_by,),
            ).fetchone()
            live = successor is not None and successor[1] is None and successor[0] > now
            within_grace = last_used_at is not None and now - last_used_at <= GRACE_PERIOD
            if within_grace and live:
                return Refreshed(user_id=user_id, token=None, persistent=persistent, expires_at=successor[0])

            never_used = live and successor[2] is None and successor[3] is None
            if never_used:
                # The browser never received the successor: retire it and
                # rotate this token again, unless this one has run out.
                if now >= expires_at or now >= absolute:
                    raise InvalidRefreshToken("Refresh token expired")
                conn.execute("UPDATE refresh_token SET revoked_at = %s WHERE id = %s", (now, replaced_by))
                return _rotate(conn, token_id, user_id, family_id, persistent, absolute,
                               now, user_agent, ip)

            _revoke_family(conn, family_id)
            reused = True
        elif now >= expires_at or now >= absolute:
            raise InvalidRefreshToken("Refresh token expired")
        else:
            return _rotate(conn, token_id, user_id, family_id, persistent, absolute,
                           now, user_agent, ip)

    # Outside the block, so the family revocation above is committed.
    if reused:
        raise InvalidRefreshToken("Refresh token reused")
    raise InvalidRefreshToken()


def revoke(conn: Connection, raw: str | None) -> int | None:
    """Revoke one refresh token (logout); returns its user, if it was valid."""
    if not raw:
        return None
    with conn:
        row = conn.execute(
            """
            UPDATE refresh_token SET revoked_at = %s
            WHERE token_hash = %s AND revoked_at IS NULL
            RETURNING user_id
            """,
            (_now(), hash_token(raw)),
        ).fetchone()
    return row[0] if row else None


def revoke_all(conn: Connection, user_id: int) -> int:
    """Revoke every refresh token of a user (sign out everywhere; call this
    when a password changes). Returns how many were revoked."""
    with conn:
        return conn.execute(
            "UPDATE refresh_token SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
            (_now(), user_id),
        ).rowcount


def cleanup() -> int:
    """Scheduled: delete rows that expired or were revoked more than
    RETENTION ago. Returns how many were deleted."""
    from data import get_db

    cutoff = _now() - RETENTION
    conn = get_db()
    try:
        with conn:
            return conn.execute(
                """
                DELETE FROM refresh_token
                WHERE (revoked_at IS NOT NULL AND revoked_at < %(cutoff)s)
                   OR expires_at < %(cutoff)s
                """,
                {"cutoff": cutoff},
            ).rowcount
    finally:
        conn.close()
