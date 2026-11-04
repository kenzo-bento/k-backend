"""service.auth_tokens: rotating refresh tokens, reuse detection, expiry."""

from datetime import datetime, timedelta, timezone

import pytest

import service.auth_tokens as tokens
import service.user as user_service

UTC = timezone.utc


def rows(conn, user_id):
    return conn.execute(
        "SELECT id, token_hash, family_id, revoked_at, replaced_by, expires_at, absolute_expires_at, persistent"
        " FROM refresh_token WHERE user_id = %s ORDER BY id",
        (user_id,),
    ).fetchall()


def shift(conn, raw, **deltas):
    """Move a stored token's timestamps by the given timedeltas."""
    sets = ", ".join(f"{column} = {column} + %({column})s" for column in deltas)
    with conn:
        conn.execute(f"UPDATE refresh_token SET {sets} WHERE token_hash = %(hash)s",
                     {**deltas, "hash": tokens.hash_token(raw)})


def test_only_the_hash_is_stored(conn, user):
    issued = tokens.issue(conn, user.user_id, persistent=True)
    [row] = rows(conn, user.user_id)
    assert len(issued.token) >= 43  # 32 random bytes, url-safe
    assert row[1] == tokens.hash_token(issued.token) != issued.token


def test_remember_me_and_session_lifetimes(conn, user):
    before = datetime.now(UTC)
    remembered = tokens.issue(conn, user.user_id, persistent=True)
    session = tokens.issue(conn, user.user_id, persistent=False)
    (_, _, _, _, _, r_exp, r_abs, r_persistent), (_, _, _, _, _, s_exp, s_abs, s_persistent) = rows(conn, user.user_id)

    assert r_persistent and not s_persistent
    assert timedelta(days=30) <= r_exp - before < timedelta(days=30, minutes=1)
    assert timedelta(days=90) <= r_abs - before < timedelta(days=90, minutes=1)
    assert s_exp == s_abs and timedelta(hours=12) <= s_abs - before < timedelta(hours=12, minutes=1)
    assert (remembered.persistent, session.persistent) == (True, False)


def test_refresh_rotates_within_the_family(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    second = tokens.refresh(conn, first.token)

    assert second.user_id == user.user_id
    assert second.token and second.token != first.token
    old, new = rows(conn, user.user_id)
    assert (old[4], old[2]) == (new[0], new[2])  # replaced by the new one, same family
    assert tokens.refresh(conn, second.token).token  # the new one works


def test_idle_expiry_slides_but_never_past_the_absolute_cap(conn, user):
    issued = tokens.issue(conn, user.user_id, persistent=True)
    # 80 days into a 90-day family, with 10 days left: a 30-day slide
    # would pass the cap.
    shift(conn, issued.token, expires_at=-timedelta(days=20), absolute_expires_at=-timedelta(days=80))
    rotated = tokens.refresh(conn, issued.token)
    [_, (_, _, _, _, _, exp, absolute, _)] = rows(conn, user.user_id)
    assert exp == absolute == rotated.expires_at


def test_an_idle_token_expires(conn, user):
    issued = tokens.issue(conn, user.user_id, persistent=True)
    shift(conn, issued.token, expires_at=-timedelta(days=31))
    with pytest.raises(tokens.InvalidRefreshToken, match="expired"):
        tokens.refresh(conn, issued.token)


def test_the_absolute_cap_ends_a_family(conn, user):
    issued = tokens.issue(conn, user.user_id, persistent=True)
    shift(conn, issued.token, expires_at=-timedelta(days=91), absolute_expires_at=-timedelta(days=91))
    with pytest.raises(tokens.InvalidRefreshToken, match="expired"):
        tokens.refresh(conn, issued.token)


def test_a_session_token_lasts_twelve_hours(conn, user):
    issued = tokens.issue(conn, user.user_id, persistent=False)
    shift(conn, issued.token, expires_at=-timedelta(hours=12, seconds=1),
          absolute_expires_at=-timedelta(hours=12, seconds=1))
    with pytest.raises(tokens.InvalidRefreshToken):
        tokens.refresh(conn, issued.token)


def outside_grace(conn, raw):
    """Pretend ``raw`` was rotated a minute ago."""
    with conn:
        conn.execute("UPDATE refresh_token SET last_used_at = last_used_at - interval '1 minute'"
                     " WHERE token_hash = %s", (tokens.hash_token(raw),))


def test_reusing_a_replaced_token_revokes_the_family(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    second = tokens.refresh(conn, first.token)
    third = tokens.refresh(conn, second.token)  # the successor was used: the owner has it
    outside_grace(conn, first.token)

    with pytest.raises(tokens.InvalidRefreshToken, match="reused"):
        tokens.refresh(conn, first.token)

    assert all(row[3] is not None for row in rows(conn, user.user_id))
    with pytest.raises(tokens.InvalidRefreshToken):
        tokens.refresh(conn, third.token)


def test_a_lost_response_does_not_sign_the_browser_out(conn, user):
    # The server rotated the token, but the new cookie never reached the
    # browser, which presents the old one again at its next refresh.
    first = tokens.issue(conn, user.user_id, persistent=True)
    lost = tokens.refresh(conn, first.token)
    outside_grace(conn, first.token)

    recovered = tokens.refresh(conn, first.token)

    assert recovered.token and recovered.token not in (first.token, lost.token)
    assert tokens.refresh(conn, recovered.token).token  # the new cookie works
    with pytest.raises(tokens.InvalidRefreshToken):  # the never-delivered one is retired
        tokens.refresh(conn, lost.token)


def test_a_lost_response_can_be_recovered_more_than_once(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    for _ in range(3):
        tokens.refresh(conn, first.token)
        outside_grace(conn, first.token)
    assert tokens.refresh(conn, first.token).token
    family = {row[2] for row in rows(conn, user.user_id)}
    assert len(family) == 1  # still one session


def test_a_thief_replaying_an_old_token_is_caught_at_the_owners_next_refresh(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    owners = tokens.refresh(conn, first.token)
    outside_grace(conn, first.token)

    tokens.refresh(conn, first.token)  # a copy of the old cookie, replayed

    with pytest.raises(tokens.InvalidRefreshToken, match="reused"):
        tokens.refresh(conn, owners.token)
    assert all(row[3] is not None for row in rows(conn, user.user_id))


def test_recovery_respects_the_absolute_cap(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    tokens.refresh(conn, first.token)
    outside_grace(conn, first.token)
    shift(conn, first.token, expires_at=-timedelta(days=91), absolute_expires_at=-timedelta(days=91))
    with pytest.raises(tokens.InvalidRefreshToken, match="expired"):
        tokens.refresh(conn, first.token)
    assert all(row[3] is None for row in rows(conn, user.user_id))  # nothing revoked


def test_a_concurrent_refresh_inside_the_grace_window(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    winner = tokens.refresh(conn, first.token)

    late = tokens.refresh(conn, first.token)  # the second tab, a moment later

    assert (late.user_id, late.token) == (user.user_id, None)  # no new cookie
    assert all(row[3] is None for row in rows(conn, user.user_id))  # nothing revoked
    assert tokens.refresh(conn, winner.token).token


def test_the_grace_window_needs_a_live_successor(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    winner = tokens.refresh(conn, first.token)
    tokens.revoke(conn, winner.token)
    with pytest.raises(tokens.InvalidRefreshToken, match="reused"):
        tokens.refresh(conn, first.token)


def test_presenting_a_revoked_token_revokes_the_family(conn, user):
    first = tokens.issue(conn, user.user_id, persistent=True)
    second = tokens.refresh(conn, first.token)
    tokens.revoke(conn, second.token)
    with pytest.raises(tokens.InvalidRefreshToken, match="reused"):
        tokens.refresh(conn, second.token)


def test_unknown_and_missing_tokens(conn, user):
    for raw in (None, "", "not-a-token"):
        with pytest.raises(tokens.InvalidRefreshToken):
            tokens.refresh(conn, raw)


def test_an_access_token_is_not_a_refresh_token(conn, user):
    access = user_service.create_access_token({"sub": str(user.user_id)})
    with pytest.raises(tokens.InvalidRefreshToken):
        tokens.refresh(conn, access)


def test_a_refresh_token_is_not_an_access_token(conn, user):
    issued = tokens.issue(conn, user.user_id, persistent=True)
    assert user_service.get_jwt_user_id(issued.token) is None


def test_revoke_all_signs_out_every_session(conn, user, make_user):
    other = make_user("bob")
    mine = [tokens.issue(conn, user.user_id, persistent=True) for _ in range(2)]
    theirs = tokens.issue(conn, other.user_id, persistent=True)

    assert tokens.revoke_all(conn, user.user_id) == 2

    for issued in mine:
        with pytest.raises(tokens.InvalidRefreshToken):
            tokens.refresh(conn, issued.token)
    assert tokens.refresh(conn, theirs.token).token


def test_refreshes_are_limited_per_family(conn, user):
    current = tokens.issue(conn, user.user_id, persistent=True).token
    for _ in range(tokens.FAMILY_REFRESHES_PER_MINUTE - 1):
        current = tokens.refresh(conn, current).token
    with pytest.raises(tokens.RefreshRateLimited):
        tokens.refresh(conn, current)


def test_cleanup_deletes_old_dead_rows_only(conn, user):
    live = tokens.issue(conn, user.user_id, persistent=True)
    old_revoked = tokens.issue(conn, user.user_id, persistent=True)
    old_expired = tokens.issue(conn, user.user_id, persistent=False)
    tokens.revoke(conn, old_revoked.token)
    with conn:
        conn.execute("UPDATE refresh_token SET revoked_at = now() - interval '31 days' WHERE token_hash = %s",
                     (tokens.hash_token(old_revoked.token),))
    shift(conn, old_expired.token, expires_at=-timedelta(days=31), absolute_expires_at=-timedelta(days=31))

    assert tokens.cleanup() == 2
    assert [row[1] for row in rows(conn, user.user_id)] == [tokens.hash_token(live.token)]


def test_access_tokens_are_typed_and_short_lived(user):
    from jose import jwt
    token = user_service.create_access_token({"sub": str(user.user_id)})
    claims = jwt.get_unverified_claims(token)
    assert claims["type"] == "access" and claims["jti"] and claims["iat"]
    assert claims["exp"] - claims["iat"] == 15 * 60

    untyped = jwt.encode({"sub": str(user.user_id), "exp": claims["exp"], "iat": claims["iat"], "jti": "x"},
                         user_service.SECRET_KEY, algorithm=user_service.ALGORITHM)
    assert user_service.get_jwt_user_id(untyped) is None
    wrong_type = jwt.encode({**claims, "type": "refresh"}, user_service.SECRET_KEY, algorithm=user_service.ALGORITHM)
    assert user_service.get_jwt_user_id(wrong_type) is None
