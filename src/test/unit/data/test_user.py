import pytest

import data.user as user_data
from error import Duplicate, Missing


def create(conn, name="alice", email=None, timezone=None):
    with conn:
        return user_data.create_user(conn, {
            "name": name,
            "email": email or f"{name}@example.com",
            "hash": "hashed",
            "timezone": timezone,
        })


def test_create_user_defaults_timezone_to_utc(conn):
    user = create(conn)
    assert user.user_id > 0
    assert user.timezone == "UTC"
    assert user_data.get_one_by_id(conn, user.user_id) == user


def test_create_user_keeps_timezone(conn):
    user = create(conn, timezone="Europe/Paris")
    assert user_data.get_one_by_id(conn, user.user_id).timezone == "Europe/Paris"


def test_duplicate_name(conn):
    create(conn, "alice", "a1@example.com")
    with pytest.raises(Duplicate) as exc:
        create(conn, "alice", "a2@example.com")
    assert exc.value.msg == "Username already exists"


def test_duplicate_email(conn):
    create(conn, "alice", "same@example.com")
    with pytest.raises(Duplicate) as exc:
        create(conn, "bob", "same@example.com")
    assert exc.value.msg == "Email already exists"


def test_get_one_hashed_includes_hash(conn):
    create(conn)
    assert user_data.get_one_hashed(conn, "alice").hash == "hashed"


@pytest.mark.parametrize("lookup", [
    lambda conn: user_data.get_one_hashed(conn, "nobody"),
    lambda conn: user_data.get_one_by_id(conn, 999),
    lambda conn: user_data.get_one_by_id_hashed(conn, 999),
])
def test_missing_user(conn, lookup):
    with pytest.raises(Missing):
        lookup(conn)


def test_get_all(conn):
    create(conn, "alice")
    create(conn, "bob")
    assert sorted(u.name for u in user_data.get_all(conn)) == ["alice", "bob"]


def test_modify_name_and_timezone(conn):
    user = create(conn)
    with conn:
        updated = user_data.modify(conn, user.user_id, new_name="alicia", timezone="Asia/Tokyo")
    assert (updated.name, updated.timezone) == ("alicia", "Asia/Tokyo")


def test_modify_requires_a_field(conn):
    user = create(conn)
    with pytest.raises(ValueError):
        user_data.modify(conn, user.user_id)


def test_modify_missing_user(conn):
    with pytest.raises(Missing):
        user_data.modify(conn, 999, new_name="x")


def test_modify_to_taken_name(conn):
    create(conn, "alice")
    bob = create(conn, "bob")
    with pytest.raises(Duplicate):
        user_data.modify(conn, bob.user_id, new_name="alice")


def test_erase_keeps_no_copy(conn):
    user = create(conn)
    with conn:
        user_data.erase(conn, user.user_id)

    with pytest.raises(Missing):
        user_data.get_one_by_id(conn, user.user_id)
    assert conn.execute("select count(*) from xuser where user_id = %s", (user.user_id,)).fetchone() == (0,)


def test_erase_missing_user(conn):
    with pytest.raises(Missing):
        user_data.erase(conn, 999)


def test_erase_covers_every_table_with_a_user_id(conn):
    tables = {row[0] for row in conn.execute(
        """select table_name from information_schema.columns
           where table_schema = current_schema() and column_name = 'user_id'"""
    ).fetchall()}
    assert tables - {"user"} == set(user_data.USER_TABLES)
