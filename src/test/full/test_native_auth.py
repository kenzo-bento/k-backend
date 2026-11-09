"""The iOS app's sessions, end to end: the same refresh tokens as the
browser's, carried in the body instead of the k_refresh cookie."""

import pytest

import service.auth_tokens as tokens

CSRF = {"X-K-Refresh": "1"}


def bearer(response) -> dict:
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def native_login(client, password):
    def login(name: str = "alice"):
        client.cookies.clear()
        response = client.post("/user/native/token", data={"username": name, "password": password})
        assert response.status_code == 200, response.text
        return response
    return login


@pytest.fixture
def app_user(register, native_login):
    """Register alice and sign in from the app; returns (user json, login response)."""
    user, _ = register("alice")
    return user, native_login("alice")


def native_refresh(client, raw):
    client.cookies.clear()
    return client.post("/user/native/refresh", json={"refresh_token": raw})


def browser_refresh(client, raw):
    client.cookies.clear()
    return client.post("/user/auth/refresh", headers={**CSRF, "Cookie": f"k_refresh={raw}"})


def age_last_use(conn):
    """Move past the concurrent-refresh grace period."""
    with conn:
        conn.execute("UPDATE refresh_token SET last_used_at = last_used_at - interval '1 minute'")


# --- login ------------------------------------------------------------------------

def test_login_returns_both_tokens_in_the_body_and_sets_no_cookie(client, app_user):
    user, response = app_user
    body = response.json()

    assert body["refresh_token"] and body["access_token"]
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    assert body["user_id"] == user["user_id"]
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/user/me", headers=bearer(response)).json()["user_id"] == user["user_id"]


def test_the_app_always_stays_signed_in(client, register, password, conn):
    register("alice")
    client.cookies.clear()
    response = client.post("/user/native/token", data={"username": "alice", "password": password, "remember_me": "false"})

    assert response.status_code == 200
    raw = response.json()["refresh_token"]
    persistent, idle, absolute = conn.execute(
        "SELECT persistent, expires_at - created_at, absolute_expires_at - created_at"
        " FROM refresh_token WHERE token_hash = %s",
        (tokens.hash_token(raw),),
    ).fetchone()
    assert persistent is True
    # created_at and the expiries come from separate clock reads.
    assert abs(idle - tokens.REMEMBER_IDLE).total_seconds() < 1
    assert abs(absolute - tokens.REMEMBER_ABSOLUTE).total_seconds() < 1


def test_a_wrong_password_is_refused(client, register):
    register("alice")
    response = client.post("/user/native/token", data={"username": "alice", "password": "not-the-password"})
    assert response.status_code == 401
    assert "refresh_token" not in response.text


# --- refresh --------------------------------------------------------------------

def test_refresh_rotates_the_token_and_returns_a_new_access_token(client, app_user):
    user, response = app_user
    old = response.json()["refresh_token"]

    refreshed = native_refresh(client, old)

    assert refreshed.status_code == 200
    body = refreshed.json()
    assert body["refresh_token"] and body["refresh_token"] != old
    assert body["user_id"] == user["user_id"]
    assert refreshed.headers["cache-control"] == "no-store"
    assert "set-cookie" not in refreshed.headers
    assert client.get("/user/me", headers=bearer(refreshed)).json()["user_id"] == user["user_id"]
    assert native_refresh(client, body["refresh_token"]).status_code == 200


def test_refresh_needs_no_csrf_header(client, app_user):
    _, response = app_user
    client.cookies.clear()
    refreshed = client.post("/user/native/refresh", json={"refresh_token": response.json()["refresh_token"]})
    assert refreshed.status_code == 200


def test_reusing_a_rotated_token_revokes_the_family(client, app_user, conn):
    _, response = app_user
    old = response.json()["refresh_token"]
    new = native_refresh(client, old).json()["refresh_token"]
    newest = native_refresh(client, new).json()["refresh_token"]  # the app used the successor
    age_last_use(conn)

    assert native_refresh(client, old).status_code == 401
    assert native_refresh(client, newest).status_code == 401  # every copy is dead


def test_two_refreshes_at_once_return_null_for_the_second(client, app_user):
    _, response = app_user
    old = response.json()["refresh_token"]

    first = native_refresh(client, old)
    second = native_refresh(client, old)

    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json()["refresh_token"] is None  # keep the token you have
    assert second.json()["access_token"]
    assert native_refresh(client, first.json()["refresh_token"]).status_code == 200


def test_a_lost_refresh_response_keeps_the_app_signed_in(client, app_user, conn):
    _, response = app_user
    old = response.json()["refresh_token"]
    native_refresh(client, old)  # rotated, but the app never got the answer
    age_last_use(conn)

    again = native_refresh(client, old)

    assert again.status_code == 200
    fresh = again.json()["refresh_token"]
    assert fresh and fresh != old
    assert native_refresh(client, fresh).status_code == 200


def test_an_expired_refresh_token_is_refused(client, app_user, conn):
    _, response = app_user
    with conn:
        conn.execute("UPDATE refresh_token SET expires_at = now() - interval '1 hour',"
                     " absolute_expires_at = now() - interval '1 hour'")
    assert native_refresh(client, response.json()["refresh_token"]).status_code == 401


@pytest.mark.parametrize("payload, status", [
    ({"refresh_token": "not-a-real-token"}, 401),
    ({"refresh_token": ""}, 422),
    ({"refresh_token": "x" * 513}, 422),
    ({}, 422),
])
def test_bad_refresh_requests(client, payload, status):
    client.cookies.clear()
    response = client.post("/user/native/refresh", json=payload)
    assert response.status_code == status
    if status == 401:
        assert response.headers["www-authenticate"] == "Bearer"


def test_an_access_token_is_not_a_refresh_token(client, app_user):
    _, response = app_user
    assert native_refresh(client, response.json()["access_token"]).status_code == 401
    assert client.get("/user/me", headers={"Authorization": f"Bearer {response.json()['refresh_token']}"}).status_code == 401


def test_native_refresh_ignores_the_browser_cookie(client, app_user, password):
    """The body is the only credential: a valid cookie can't stand in for it."""
    client.cookies.clear()
    browser = client.post("/user/token", data={"username": "alice", "password": password})
    cookie = browser.cookies.get("k_refresh")

    client.cookies.clear()
    with_cookie_only = client.post("/user/native/refresh", headers={"Cookie": f"k_refresh={cookie}"})
    with_bad_body = client.post("/user/native/refresh", json={"refresh_token": "nope"},
                                headers={"Cookie": f"k_refresh={cookie}"})

    assert with_cookie_only.status_code == 422
    assert with_bad_body.status_code == 401
    assert browser_refresh(client, cookie).status_code == 200  # the cookie wasn't spent


# --- browser and app side by side --------------------------------------------------

def test_browser_and_app_sessions_are_separate_families(client, app_user, password, conn):
    _, app = app_user
    client.cookies.clear()
    browser = client.post("/user/token", data={"username": "alice", "password": password})

    def family(raw):
        return conn.execute("SELECT family_id FROM refresh_token WHERE token_hash = %s",
                            (tokens.hash_token(raw),)).fetchone()[0]

    assert family(app.json()["refresh_token"]) != family(browser.cookies.get("k_refresh"))

    # Rotating one never touches the other.
    assert native_refresh(client, app.json()["refresh_token"]).status_code == 200
    assert browser_refresh(client, browser.cookies.get("k_refresh")).status_code == 200


def test_browser_logout_leaves_the_app_signed_in(client, app_user, password):
    _, app = app_user
    client.cookies.clear()
    browser = client.post("/user/token", data={"username": "alice", "password": password})
    raw = browser.cookies.get("k_refresh")

    client.cookies.clear()
    assert client.post("/user/auth/logout", headers={**CSRF, "Cookie": f"k_refresh={raw}"}).status_code == 204
    assert native_refresh(client, app.json()["refresh_token"]).status_code == 200


# --- logout -----------------------------------------------------------------------

def test_logout_revokes_the_token(client, app_user):
    _, response = app_user
    raw = response.json()["refresh_token"]

    client.cookies.clear()
    out = client.post("/user/native/logout", json={"refresh_token": raw})

    assert out.status_code == 204
    assert "set-cookie" not in out.headers
    assert native_refresh(client, raw).status_code == 401


def test_logout_succeeds_for_an_unknown_token(client):
    client.cookies.clear()
    assert client.post("/user/native/logout", json={"refresh_token": "already-gone"}).status_code == 204


def test_app_logout_leaves_the_browser_signed_in(client, app_user, password):
    _, app = app_user
    client.cookies.clear()
    browser = client.post("/user/token", data={"username": "alice", "password": password})

    client.cookies.clear()
    client.post("/user/native/logout", json={"refresh_token": app.json()["refresh_token"]})

    assert browser_refresh(client, browser.cookies.get("k_refresh")).status_code == 200


def test_logout_all_from_the_app_signs_out_everywhere(client, app_user, password):
    _, app = app_user
    client.cookies.clear()
    browser = client.post("/user/token", data={"username": "alice", "password": password})

    client.cookies.clear()
    out = client.post("/user/auth/logout-all", headers={**CSRF, **bearer(app)})

    assert out.status_code == 204
    assert native_refresh(client, app.json()["refresh_token"]).status_code == 401
    assert browser_refresh(client, browser.cookies.get("k_refresh")).status_code == 401


def test_logout_all_from_the_browser_signs_out_the_app(client, app_user, password):
    _, app = app_user
    client.cookies.clear()
    browser = client.post("/user/token", data={"username": "alice", "password": password})

    client.cookies.clear()
    assert client.post("/user/auth/logout-all", headers={**CSRF, **bearer(browser)}).status_code == 204
    assert native_refresh(client, app.json()["refresh_token"]).status_code == 401


# --- account switching -------------------------------------------------------------

def test_each_token_belongs_to_its_own_account(client, register, native_login):
    alice, _ = register("alice")
    bob, _ = register("bob")
    alice_app = native_login("alice")
    bob_app = native_login("bob")

    alice_refreshed = native_refresh(client, alice_app.json()["refresh_token"])
    bob_refreshed = native_refresh(client, bob_app.json()["refresh_token"])

    assert alice_refreshed.json()["user_id"] == alice["user_id"]
    assert bob_refreshed.json()["user_id"] == bob["user_id"]
    assert client.get("/user/me", headers=bearer(bob_refreshed)).json()["name"] == "bob"


def test_signing_out_one_account_leaves_the_other(client, register, native_login):
    register("alice")
    register("bob")
    alice_app = native_login("alice")
    bob_app = native_login("bob")

    client.post("/user/native/logout", json={"refresh_token": alice_app.json()["refresh_token"]})

    assert native_refresh(client, alice_app.json()["refresh_token"]).status_code == 401
    assert native_refresh(client, bob_app.json()["refresh_token"]).status_code == 200


def test_deleting_the_account_ends_the_app_session(client, app_user, password):
    _, response = app_user
    assert client.request("DELETE", "/user/me", json={"password": password},
                          headers=bearer(response)).status_code == 204
    assert native_refresh(client, response.json()["refresh_token"]).status_code == 401
