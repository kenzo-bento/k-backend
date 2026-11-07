from datetime import datetime, timedelta, timezone

import pytest
from jose import jwt

import service.user as user_service
from error import Duplicate
from model.user import UserCreate


def test_hash_and_verify():
    hashed = user_service.get_hash("s3cret-password")
    assert hashed != "s3cret-password"
    assert user_service.verify_password("s3cret-password", hashed)
    assert not user_service.verify_password("wrong", hashed)


def test_verify_against_an_unknown_hash_format_is_false():
    assert user_service.verify_password("anything", "not-a-hash") is False


def test_create_stores_a_hash_not_the_password(conn):
    user_service.create(conn, UserCreate(name="alice", email="a@example.com", password="correct-horse"))
    stored = user_service.lookup_user_by_name(conn, "alice")
    assert stored.hash != "correct-horse"
    assert user_service.verify_password("correct-horse", stored.hash)


def test_create_duplicate(conn, make_user):
    make_user("alice")
    with pytest.raises(Duplicate):
        user_service.create(conn, UserCreate(name="alice", email="other@example.com", password="12345678"))


def test_auth_user(conn, make_user):
    make_user("alice", password="correct-horse")
    assert user_service.auth_user(conn, "alice", "correct-horse").name == "alice"
    assert user_service.auth_user(conn, "alice", "wrong-password") is None
    assert user_service.auth_user(conn, "nobody", "correct-horse") is None


def test_token_round_trip(conn, user):
    token = user_service.create_access_token({"sub": str(user.user_id)})
    assert user_service.get_jwt_user_id(token) == user.user_id

    current = user_service.get_current_user(conn, token)
    assert current.user_id == user.user_id
    assert not hasattr(current, "hash")


def test_token_expires_after_15_minutes_by_default():
    token = user_service.create_access_token({"sub": "1"})
    claims = jwt.get_unverified_claims(token)
    expires = datetime.fromtimestamp(claims["exp"], timezone.utc)
    assert timedelta(minutes=14) < expires - datetime.now(timezone.utc) <= timedelta(minutes=15)


@pytest.mark.parametrize("claims", [
    {"sub": "abc"},
    {"sub": "0"},
    {"sub": "-3"},
    {"sub": 5},
])
def test_bad_subject_is_rejected(claims):
    token = user_service.create_access_token(claims)
    assert user_service.get_jwt_user_id(token) is None


def test_expired_token_is_rejected():
    token = user_service.create_access_token({"sub": "1"}, expires=timedelta(seconds=-1))
    assert user_service.get_jwt_user_id(token) is None


def test_token_signed_with_another_key_is_rejected():
    forged = jwt.encode(
        {"sub": "1", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
        "attacker-key", algorithm="HS256",
    )
    assert user_service.get_jwt_user_id(forged) is None


def test_token_without_exp_is_rejected():
    token = jwt.encode({"sub": "1"}, user_service.SECRET_KEY, algorithm="HS256")
    assert user_service.get_jwt_user_id(token) is None


def test_current_user_for_deleted_user_is_none(conn, user):
    token = user_service.create_access_token({"sub": str(user.user_id)})
    user_service.delete(conn, user.user_id, "correct-horse")
    assert user_service.get_current_user(conn, token) is None


def test_delete_with_the_wrong_password_keeps_the_account(conn, user):
    from error import IncorrectPassword
    with pytest.raises(IncorrectPassword):
        user_service.delete(conn, user.user_id, "wrong")
    assert user_service.get_current_user(conn, user_service.create_access_token({"sub": str(user.user_id)}))


def test_delete_disconnects_google_and_leaves_its_events(conn, user, connect_google, fake_google):
    import data.integration as integration_data
    connect_google(user.user_id)
    user_service.delete(conn, user.user_id, "correct-horse")
    assert integration_data.get_integration(conn, user.user_id) is None
    assert fake_google.revoked  # access revoked at Google
    assert fake_google.called("delete") == []  # no calendar events removed


def test_a_new_timezone_moves_all_day_reminders(conn, user):
    import uuid
    from datetime import date, datetime, time, timedelta, timezone as tz
    from zoneinfo import ZoneInfo
    import data.notifications as queue
    import service.all_day as all_day_service
    from model.all_day import AllDayTaskCreate

    with conn:
        queue.upsert_device(conn, user.user_id, "ios", uuid.uuid4(), uuid.uuid4().hex * 2,
                            apns_environment="production")
    day = datetime.now(tz.utc).date() + timedelta(days=3)
    all_day_service.create(conn, user.user_id, AllDayTaskCreate(name="Trip", start_date=day, category="personal"))

    user_service.modify(conn, user.user_id, timezone="Asia/Tokyo")

    [(at,)] = conn.execute("select scheduled_at from notification_deliveries where user_id = %s and status = 'pending'",
                           (user.user_id,)).fetchall()
    assert at == datetime.combine(day, time(9), tzinfo=ZoneInfo("Asia/Tokyo")).astimezone(tz.utc)
