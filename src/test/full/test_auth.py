"""Stay signed in, end to end: login cookie, refresh, logout, CSRF header."""

from datetime import timedelta

import pytest

import service.auth_tokens as tokens
import service.user as user_service

CSRF = {"X-K-Refresh": "1"}


def set_cookie_header(response) -> str:
    [header] = [v for k, v in response.headers.multi_items() if k == "set-cookie" and v.startswith("k_refresh=")]
    return header


@pytest.fixture
def account(client, register, password):
    """Register alice and log in; returns (user json, login response)."""
    def make(remember_me: bool | None = None):
        user, _ = register("alice")
        client.cookies.clear()
        data = {"username": "alice", "password": password}
        if remember_me is not None:
            data["remember_me"] = str(remember_me).lower()
        response = client.post("/user/token", data=data)
        assert response.status_code == 200, response.text
        return user, response
    return make


def refresh_with(client, raw, headers=CSRF):
    """POST /user/auth/refresh presenting exactly ``raw`` as the cookie."""
    client.cookies.clear()
    return client.post("/user/auth/refresh", headers={**headers, "Cookie": f"k_refresh={raw}"})


def bearer(response) -> dict:
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# --- login ------------------------------------------------------------------------

def test_login_sets_a_persistent_http_only_cookie_by_default(account):
    _, response = account()
    header = set_cookie_header(response).lower()
    assert "httponly" in header
    assert "path=/user/auth" in header
    assert "samesite=lax" in header
    assert f"max-age={int(tokens.REMEMBER_IDLE.total_seconds())}" in header
    assert "secure" not in header  # local development is plain http
    assert response.json()["expires_in"] == 900


def test_without_remember_me_the_cookie_is_a_session_cookie(account):
    _, response = account(remember_me=False)
    header = set_cookie_header(response).lower()
    assert "max-age" not in header and "expires" not in header


def test_the_cookie_is_secure_when_deployed(account, monkeypatch):
    import service.integration as integration
    monkeypatch.setattr(integration, "REDIRECT_URI", "https://k.example/google/callback")
    _, response = account()
    assert "secure" in set_cookie_header(response).lower()


def test_the_cookie_is_only_sent_to_auth_endpoints(client, account):
    _, response = account()
    raw = response.cookies.get("k_refresh")
    assert raw
    jar = {cookie.name: cookie.path for cookie in client.cookies.jar}
    assert jar == {"k_refresh": "/user/auth"}


# --- refresh --------------------------------------------------------------------

def test_refresh_rotates_the_cookie_and_returns_a_new_access_token(client, account):
    user, response = account()
    old = response.cookies.get("k_refresh")

    refreshed = refresh_with(client, old)

    assert refreshed.status_code == 200
    new = refreshed.cookies.get("k_refresh")
    assert new and new != old
    me = client.get("/user/me", headers=bearer(refreshed))
    assert me.json()["user_id"] == user["user_id"]


def test_the_cookie_in_the_jar_is_what_gets_sent(client, account):
    _, _ = account()
    first = client.post("/user/auth/refresh", headers=CSRF)
    second = client.post("/user/auth/refresh", headers=CSRF)
    assert (first.status_code, second.status_code) == (200, 200)


def test_reusing_an_old_token_revokes_the_family(client, account, conn):
    _, response = account()
    old = response.cookies.get("k_refresh")
    new = refresh_with(client, old).cookies.get("k_refresh")
    newest = refresh_with(client, new).cookies.get("k_refresh")  # the owner used the successor
    with conn:
        conn.execute("UPDATE refresh_token SET last_used_at = last_used_at - interval '1 minute'")

    reused = refresh_with(client, old)

    assert reused.status_code == 401
    assert 'k_refresh=""' in reused.headers["set-cookie"] or "max-age=0" in reused.headers["set-cookie"].lower()
    assert refresh_with(client, newest).status_code == 401  # every copy is dead


def test_a_lost_refresh_response_keeps_the_browser_signed_in(client, account, conn):
    _, response = account()
    old = response.cookies.get("k_refresh")
    refresh_with(client, old)  # the server rotates, but this response never arrives
    with conn:
        conn.execute("UPDATE refresh_token SET last_used_at = last_used_at - interval '1 minute'")

    again = refresh_with(client, old)  # the next refresh still sends the old cookie

    assert again.status_code == 200
    assert again.json()["access_token"]
    fresh = again.cookies.get("k_refresh")
    assert fresh and fresh != old
    assert refresh_with(client, fresh).status_code == 200


def test_two_tabs_refreshing_at_once(client, account):
    _, response = account()
    old = response.cookies.get("k_refresh")

    first = refresh_with(client, old)
    second = refresh_with(client, old)

    assert (first.status_code, second.status_code) == (200, 200)
    assert "set-cookie" not in second.headers  # keeps the successor the first one set
    assert refresh_with(client, first.cookies.get("k_refresh")).status_code == 200


def test_an_expired_refresh_token_is_refused(client, account, conn):
    _, response = account()
    # An hour, not a second: the database's clock and the app's can differ.
    with conn:
        conn.execute("UPDATE refresh_token SET expires_at = now() - interval '1 hour',"
                     " absolute_expires_at = now() - interval '1 hour'")
    assert refresh_with(client, response.cookies.get("k_refresh")).status_code == 401


def test_refresh_needs_the_csrf_header(client, account):
    _, response = account()
    raw = response.cookies.get("k_refresh")
    assert refresh_with(client, raw, headers={}).status_code == 403
    assert refresh_with(client, raw, headers={"X-K-Refresh": "yes"}).status_code == 403
    assert refresh_with(client, raw).status_code == 200  # the token wasn't spent


def test_refresh_without_a_cookie(client):
    client.cookies.clear()
    assert client.post("/user/auth/refresh", headers=CSRF).status_code == 401


def test_tokens_are_not_interchangeable(client, account):
    _, response = account()
    access = response.json()["access_token"]
    raw = response.cookies.get("k_refresh")

    assert client.get("/user/me", headers={"Authorization": f"Bearer {raw}"}).status_code == 401
    assert refresh_with(client, access).status_code == 401


def test_an_expired_access_token_recovers_through_refresh(client, account):
    user, response = account()
    expired = user_service.create_access_token({"sub": str(user["user_id"])}, expires=timedelta(seconds=-1))
    assert client.get("/user/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401

    refreshed = refresh_with(client, response.cookies.get("k_refresh"))
    assert client.get("/user/me", headers=bearer(refreshed)).status_code == 200


# --- logout -----------------------------------------------------------------------

def test_logout_revokes_the_token_and_clears_the_cookie(client, account):
    _, response = account()
    raw = response.cookies.get("k_refresh")

    client.cookies.clear()
    out = client.post("/user/auth/logout", headers={**CSRF, "Cookie": f"k_refresh={raw}"})

    assert out.status_code == 204
    assert "k_refresh=" in out.headers["set-cookie"]
    assert refresh_with(client, raw).status_code == 401


def test_logout_needs_the_csrf_header(client, account):
    _, response = account()
    raw = response.cookies.get("k_refresh")
    client.cookies.clear()
    assert client.post("/user/auth/logout", headers={"Cookie": f"k_refresh={raw}"}).status_code == 403
    assert refresh_with(client, raw).status_code == 200


def test_logout_all_signs_out_every_device(client, account, password):
    _, laptop = account()
    client.cookies.clear()
    phone = client.post("/user/token", data={"username": "alice", "password": password})

    client.cookies.clear()
    out = client.post("/user/auth/logout-all", headers={**CSRF, **bearer(phone)})

    assert out.status_code == 204
    assert refresh_with(client, laptop.cookies.get("k_refresh")).status_code == 401
    assert refresh_with(client, phone.cookies.get("k_refresh")).status_code == 401


def test_logout_all_needs_an_access_token_and_the_header(client, account):
    _, response = account()
    client.cookies.clear()
    assert client.post("/user/auth/logout-all", headers=CSRF).status_code == 401
    assert client.post("/user/auth/logout-all", headers=bearer(response)).status_code == 403


def test_deleting_the_account_removes_its_refresh_tokens(client, account, conn, password):
    _, response = account()
    assert client.request("DELETE", "/user/me", json={"password": password},
                          headers=bearer(response)).status_code == 204
    assert conn.execute("SELECT count(*) FROM refresh_token").fetchone() == (0,)
    assert refresh_with(client, response.cookies.get("k_refresh")).status_code == 401
