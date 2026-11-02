from sqlite3 import Connection

from model.profile import Profile, ProfileUpdate, ProfileCreate
import data.profile as data

def create(conn: Connection, user_id: int, profile: ProfileCreate,) -> Profile:
    with conn:
        return data.create(profile, conn, user_id)

def get(conn: Connection, user_id: int) -> Profile:
    return data.get(conn, user_id)

def modify(
    conn: Connection,
    profile: ProfileUpdate,
    user_id: int,
) -> Profile:
    with conn:
        return data.modify(conn, profile, user_id)

def delete(conn: Connection, user_id: int) -> None:
    with conn:
        return data.delete(conn, user_id)
