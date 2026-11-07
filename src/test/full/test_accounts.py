"""Accounts, auth and onboarding, end to end."""

from datetime import timedelta

import service.user as user_service


def test_register_login_and_read_me(client, register):
    user, headers = register("alice", "Asia/Tokyo")

    me = client.get("/user/me", headers=headers).json()

    assert me == {"user_id": user["user_id"], "name": "alice",
                  "email": "alice@example.com", "timezone": "Asia/Tokyo"}
    assert "hash" not in me and "password" not in me


def test_duplicate_registration(client, register, password):
    register("alice")
    response = client.post("/user/", json={"name": "alice", "email": "new@example.com", "password": password})
    assert (response.status_code, response.json()["detail"]) == (409, "Username already exists")


def test_wrong_password(client, register):
    register("alice")
    response = client.post("/user/token", data={"username": "alice", "password": "wrong-password"})
    assert response.status_code == 401


def test_protected_routes_reject_missing_bad_and_expired_tokens(client, register):
    user, _ = register("alice")
    expired = user_service.create_access_token({"sub": str(user["user_id"])}, expires=timedelta(seconds=-1))

    for headers in ({}, {"Authorization": "Bearer garbage"}, {"Authorization": f"Bearer {expired}"}):
        for method, path in (("get", "/user/me"), ("get", "/task"), ("get", "/profile/me"),
                             ("post", "/prompt"), ("get", "/google/status")):
            assert client.request(method, path, headers=headers).status_code == 401, (method, path)


def test_rename_and_change_timezone(client, register):
    _, headers = register("alice")
    response = client.patch("/user/me", params={"new_name": "alicia", "timezone": "Europe/Paris"}, headers=headers)
    assert response.json()["name"] == "alicia"
    assert client.get("/user/me", headers=headers).json()["timezone"] == "Europe/Paris"


def test_rename_to_a_taken_name(client, register):
    register("alice")
    _, bob = register("bob")
    assert client.patch("/user/me", params={"new_name": "alice"}, headers=bob).status_code == 409


def test_deleted_user_cannot_use_their_token(client, register, password):
    _, headers = register("alice")
    assert client.request("DELETE", "/user/me", json={"password": password}, headers=headers).status_code == 204
    assert client.get("/user/me", headers=headers).status_code == 401
    assert client.post("/user/token", data={"username": "alice", "password": password}).status_code == 401


def test_deleting_needs_the_right_password(client, register):
    _, headers = register("alice")
    assert client.request("DELETE", "/user/me", json={"password": "wrong"}, headers=headers).status_code == 403
    assert client.get("/user/me", headers=headers).status_code == 200


def test_deleting_erases_everything_and_frees_the_name(client, register, password, conn):
    user, headers = register("alice")
    client.post("/task", json={"name": "Essay", "start_time": "2030-01-07T09:00:00Z",
                               "end_time": "2030-01-07T10:00:00Z", "priority": 3, "fixed": False,
                               "category": "work"}, headers=headers)
    client.post("/all-day", json={"name": "Trip", "start_date": "2030-01-08", "category": "personal"},
                headers=headers)

    assert client.request("DELETE", "/user/me", json={"password": password}, headers=headers).status_code == 204

    for table in ("task", "all_day_task", "xuser", "refresh_token"):
        assert conn.execute(f"select count(*) from {table} where user_id = %s",
                            (user["user_id"],)).fetchone() == (0,), table
    register("alice")  # the name and email can be used again


def test_onboarding_profile(client, register):
    _, headers = register("alice")
    body = {"wake_time": "07:00:00", "sleep_time": "23:00:00", "focus_time": "mornings", "focus_length": 50}

    assert client.get("/profile/me", headers=headers).status_code == 404
    assert client.post("/profile/onboarding", json=body, headers=headers).status_code == 200
    assert client.post("/profile/onboarding", json=body, headers=headers).status_code == 409

    updated = client.patch("/profile/me", json={"focus_length": 25}, headers=headers).json()
    assert updated["focus_length"] == 25
    assert updated["wake_time"] == "07:00:00"


def test_onboarding_routine_and_model_notes(client, register):
    _, headers = register("alice")
    body = {"wake_time": "07:00:00", "sleep_time": "23:00:00", "focus_time": "mornings", "focus_length": 50,
            "routine": "No meetings before 10am"}

    created = client.post("/profile/onboarding", json=body, headers=headers).json()
    assert (created["routine"], created["model_notes"]) == ("No meetings before 10am", None)

    updated = client.patch("/profile/me", json={"routine": "Gym at 6pm"}, headers=headers).json()
    assert updated["routine"] == "Gym at 6pm"

    # model_notes belongs to the profiler; a user PATCH can't write it.
    ignored = client.patch("/profile/me", json={"model_notes": "hacked", "focus_length": 30}, headers=headers)
    assert ignored.json()["model_notes"] is None
    assert client.get("/profile/me", headers=headers).json()["model_notes"] is None


def test_profiles_are_per_user(client, register):
    _, alice = register("alice")
    _, bob = register("bob")
    body = {"wake_time": "06:00:00", "sleep_time": "22:00:00", "focus_time": "evenings", "focus_length": 90}
    client.post("/profile/onboarding", json=body, headers=alice)
    assert client.get("/profile/me", headers=bob).status_code == 404
