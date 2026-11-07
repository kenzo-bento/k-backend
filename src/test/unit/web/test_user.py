import service.user as user_service
import web.user as web_user
from error import Duplicate, Missing
from model.user import User

ALICE = User(user_id=1, name="alice", email="alice@example.com")


def test_register(client_for, stub):
    calls = stub(user_service, "create", ALICE)
    response = client_for(web_user.router, authed=False).post(
        "/user/", json={"name": "alice", "email": "alice@example.com", "password": "correct-horse"})
    assert response.status_code == 201
    assert response.json()["name"] == "alice"
    assert calls[0][0][1].password == "correct-horse"


def test_register_duplicate(client_for, stub):
    stub(user_service, "create", Duplicate(msg="Username already exists"))
    response = client_for(web_user.router, authed=False).post(
        "/user/", json={"name": "alice", "email": "alice@example.com", "password": "correct-horse"})
    assert (response.status_code, response.json()["detail"]) == (409, "Username already exists")


def test_register_validates_input(client_for):
    client = client_for(web_user.router, authed=False)
    short_password = {"name": "a", "email": "a@example.com", "password": "short"}
    bad_timezone = {"name": "a", "email": "a@example.com", "password": "long-enough", "timezone": "Mars/Base"}
    bad_email = {"name": "a", "email": "not-an-email", "password": "long-enough"}
    for body in (short_password, bad_timezone, bad_email):
        assert client.post("/user/", json=body).status_code == 422


def test_token(client_for, stub, user):
    stub(user_service, "auth_user", user)
    response = client_for(web_user.router, authed=False).post(
        "/user/token", data={"username": user.name, "password": "correct-horse"})
    assert response.status_code == 200
    assert response.json()["token_type"] == "bearer"
    assert response.json()["expires_in"] == 900
    assert user_service.get_jwt_user_id(response.json()["access_token"]) == user.user_id
    assert response.cookies.get("k_refresh")


def test_token_with_wrong_password(client_for, stub):
    stub(user_service, "auth_user", None)
    response = client_for(web_user.router, authed=False).post(
        "/user/token", data={"username": "alice", "password": "nope"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_token_is_rate_limited(client_for, stub):
    stub(user_service, "auth_user", None)
    client = client_for(web_user.router, authed=False)
    statuses = [client.post("/user/token", data={"username": "a", "password": "b"}).status_code
                for _ in range(6)]
    assert statuses == [401] * 5 + [429]


def test_me(client_for):
    assert client_for(web_user.router).get("/user/me").json()["name"] == "alice"


def test_modify_requires_a_field(client_for):
    assert client_for(web_user.router).patch("/user/me").status_code == 422


def test_modify_rejects_unknown_timezone(client_for, stub):
    calls = stub(user_service, "modify", ALICE)
    assert client_for(web_user.router).patch("/user/me", params={"timezone": "Mars/Base"}).status_code == 422
    assert calls == []


def test_modify(client_for, stub):
    calls = stub(user_service, "modify", ALICE)
    response = client_for(web_user.router).patch("/user/me", params={"new_name": "alicia", "timezone": "Asia/Tokyo"})
    assert response.status_code == 200
    assert calls[0][1] == {"new_name": "alicia", "timezone": "Asia/Tokyo"}


def test_modify_errors(client_for, stub):
    client = client_for(web_user.router)
    stub(user_service, "modify", Duplicate(msg="taken"))
    assert client.patch("/user/me", params={"new_name": "bob"}).status_code == 409
    stub(user_service, "modify", Missing(msg="gone"))
    assert client.patch("/user/me", params={"new_name": "bob"}).status_code == 404


def test_delete_needs_the_password(client_for, stub):
    from error import IncorrectPassword
    client = client_for(web_user.router)

    calls = stub(user_service, "delete")
    response = client.request("DELETE", "/user/me", json={"password": "secret"})
    assert response.status_code == 204
    assert calls[0][0][1:] == (1, "secret")
    assert "k_refresh" in response.headers.get("set-cookie", "")

    assert client.request("DELETE", "/user/me").status_code == 422
    stub(user_service, "delete", IncorrectPassword())
    response = client.request("DELETE", "/user/me", json={"password": "wrong"})
    assert (response.status_code, response.json()["detail"]) == (403, "Incorrect password")
