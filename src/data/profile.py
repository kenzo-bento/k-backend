from sqlite3 import Connection, IntegrityError

from model.profile import Profile, ProfileCreate, ProfileUpdate, ProfilerUpdate
from data.user import _ensure_column
from error import Duplicate, Missing
from datetime import time


def create_tables(conn: Connection) -> None:
    # ``routine`` is the user's free-text preferences; ``model_notes`` is
    # written by the weekly profiler and starts NULL. See model.profile.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS profile (
            user_id INTEGER PRIMARY KEY,
            wake_time TEXT NOT NULL,
            sleep_time TEXT NOT NULL,
            focus_time TEXT NOT NULL,
            focus_length INTEGER NOT NULL,
            routine TEXT,
            model_notes TEXT
        )
    """)
    _ensure_column(conn, "profile", "routine", "routine TEXT")
    _ensure_column(conn, "profile", "model_notes", "model_notes TEXT")


def row_to_model(row: tuple) -> Profile:
    return Profile(
        user_id = row[0],
        wake_time = time.fromisoformat(row[1]),
        sleep_time = time.fromisoformat(row[2]),
        focus_time = row[3],
        focus_length = row[4],
        routine = row[5],
        model_notes = row[6],
    )


REQUIRED = ("wake_time", "sleep_time", "focus_time", "focus_length")


def model_to_dict(profile: ProfileCreate | ProfileUpdate | ProfilerUpdate) -> dict:
    """Flatten a profile payload into column values.

    Wake and sleep are stored as ISO text, which round-trips through
    ``time.fromisoformat`` with or without an offset. They are routine
    wall-clock times rather than one-off instants, so unlike task times they
    are stored exactly as the user supplied them.

    A null for a NOT NULL column is dropped rather than written, so an
    update can't fail on it; ``routine`` and ``model_notes`` can be cleared.
    """
    data = profile.model_dump(exclude_unset = True)

    for field in REQUIRED:
        if field in data and data[field] is None:
            del data[field]

    for field in ("wake_time", "sleep_time"):
        if isinstance(data.get(field), time):
            data[field] = data[field].isoformat()

    return data


def get(conn: Connection, user_id: int) -> Profile:
    qry = "select * from profile where user_id = :user_id"
    row = conn.execute(qry, {"user_id" : user_id}).fetchone()
    if row:
        return row_to_model(row)
    else:
        raise Missing(msg = "Profile not found")


def create(profile: ProfileCreate, conn: Connection, user_id: int) -> Profile:
    """Insert the user's profile; the caller owns the transaction."""
    params = model_to_dict(profile)
    params.setdefault("routine", None)
    params["user_id"] = user_id

    # model_notes is left NULL; only the weekly profiler writes it.
    qry = """
        INSERT INTO profile
        (user_id, wake_time, sleep_time, focus_time, focus_length, routine)
        VALUES (:user_id, :wake_time, :sleep_time,
                :focus_time, :focus_length, :routine)
    """

    try:
        conn.execute(qry, params)
    except IntegrityError as exc:
        raise Duplicate(msg = "Profile already exists") from exc

    return get(conn, user_id)


def modify(
    conn: Connection,
    profile: ProfileUpdate | ProfilerUpdate,
    user_id: int,
) -> Profile:
    params = model_to_dict(profile)

    if not params:
        raise ValueError("No fields provided to update")

    fields = ", ".join(f"{key}=:{key}" for key in params)

    qry = f"""
        UPDATE profile
        SET {fields}
        WHERE user_id=:user_id
    """

    params["user_id"] = user_id

    curs = conn.execute(qry, params)

    if curs.rowcount == 1:
        return get(conn, user_id)

    raise Missing(msg = "Profile not found")


def delete(conn: Connection, user_id: int) -> bool:
    qry = "delete from profile where user_id = :user_id"
    curs = conn.execute(qry, {"user_id" : user_id})
    if curs.rowcount != 1:
        raise Missing(msg = "Profile not found")
    return True
