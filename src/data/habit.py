import json
from datetime import datetime, timezone
from sqlite3 import Connection

from model.habit import Habit, HabitCreate
from error import Missing

from data.task import stored_to_utc


def create_tables(conn: Connection) -> None:
    # Habits belong to a user; the model has no user_id, so it lives only in
    # the table. ``target_days`` is stored as JSON text.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS habit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            target_duration INTEGER,
            target_days TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS habit_user
        ON habit (user_id)
    """)


def row_to_model(row: tuple) -> Habit:
    return Habit(
        id = row[0],
        name = row[2],
        description = row[3],
        target_duration = row[4],
        target_days = json.loads(row[5]) if row[5] is not None else None,
        is_active = bool(row[6]),
        created_at = stored_to_utc(datetime.fromisoformat(row[7])),
        updated_at = stored_to_utc(datetime.fromisoformat(row[8])),
    )


def model_to_dict(habit: HabitCreate) -> dict:
    """Flatten a habit into column values, stamping ``created_at`` and
    ``updated_at``."""
    data = habit.model_dump()
    now = datetime.now(timezone.utc).isoformat()
    data["target_days"] = json.dumps(data["target_days"]) if data["target_days"] is not None else None
    data["is_active"] = int(data["is_active"])
    data["created_at"] = now
    data["updated_at"] = now
    return data


def get_all(conn: Connection, user_id: int) -> list[Habit]:
    qry = "select * from habit where user_id = ?"
    rows = conn.execute(qry, (user_id,)).fetchall()
    return [row_to_model(row) for row in rows]


def get_one(conn: Connection, id: int, user_id: int) -> Habit:
    qry = "select * from habit where id=:id and user_id=:user_id"
    row = conn.execute(qry, {"id": id, "user_id": user_id}).fetchone()
    if row:
        return row_to_model(row)
    raise Missing(msg = f"Habit {id} not found")


def create(conn: Connection, habit: HabitCreate, user_id: int) -> Habit:
    """Insert the user's habit; the caller owns the transaction."""
    params = model_to_dict(habit)
    params["user_id"] = user_id

    qry = """
        INSERT INTO habit
        (user_id, name, description, target_duration,
         target_days, is_active, created_at, updated_at)
        VALUES (:user_id, :name, :description, :target_duration,
                :target_days, :is_active, :created_at, :updated_at)
    """

    curs = conn.execute(qry, params)
    return get_one(conn, curs.lastrowid, user_id)


def delete(conn: Connection, id: int, user_id: int) -> bool:
    qry = "delete from habit where id=:id and user_id=:user_id"
    curs = conn.execute(qry, {"id": id, "user_id": user_id})
    if curs.rowcount != 1:
        raise Missing(msg = f"Habit {id} not found")
    return True
