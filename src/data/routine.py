import json
from datetime import datetime, timezone
from sqlite3 import Connection

from model.routine import RoutineProfile


def create_tables(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS routine_profile (
            user_id INTEGER PRIMARY KEY,
            timezone TEXT NOT NULL DEFAULT 'UTC',
            profile_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)


def row_to_model(row: tuple) -> RoutineProfile:
    """Convert a database row into a RoutineProfile."""
    profile_data = json.loads(row[1])
    profile_data["user_id"] = row[0]

    return RoutineProfile.model_validate(profile_data)


def model_to_dict(profile: RoutineProfile) -> dict:
    """Convert a RoutineProfile into JSON-serializable data."""
    data = profile.model_dump(mode="json")
    data.pop("user_id", None)
    return data


def create_routine_profile(
    conn: Connection,
    profile: RoutineProfile,
) -> RoutineProfile:
    """Create a routine profile for a user; the caller owns the transaction."""
    profile_json = json.dumps(model_to_dict(profile))
    updated_at = datetime.now(timezone.utc).isoformat()

    conn.execute(
        """
        INSERT INTO routine_profile
            (user_id, profile_json, updated_at)
        VALUES (?, ?, ?)
        """,
        (profile.user_id, profile_json, updated_at),
    )

    return profile


def update_routine_profile(
    conn: Connection,
    profile: RoutineProfile,
) -> RoutineProfile:
    """Update an existing user's routine profile."""
    profile_json = json.dumps(model_to_dict(profile))
    updated_at = datetime.now(timezone.utc).isoformat()

    curs = conn.execute(
        """
        UPDATE routine_profile
        SET profile_json = ?, updated_at = ?
        WHERE user_id = ?
        """,
        (profile_json, updated_at, profile.user_id),
    )

    if curs.rowcount == 0:
        raise ValueError(
            f"No routine profile exists for user {profile.user_id}"
        )

    return profile


def get_routine_profile(
    conn: Connection,
    user_id: int,
) -> RoutineProfile | None:
    """Retrieve a user's routine profile, if one exists."""
    row = conn.execute(
        """
        SELECT user_id, profile_json, updated_at
        FROM routine_profile
        WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()

    if row is None:
        return None

    return row_to_model(row)
