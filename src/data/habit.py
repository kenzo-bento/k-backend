from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from data import Connection
from model.habit import Habit, HabitCreate
from error import Missing

from data.task import stored_to_utc


# The schema lives in backend/migrations. Habits belong to a user; the model
# has no user_id, so it lives only in the table. ``target_days`` is jsonb.


def row_to_model(row: tuple) -> Habit:
    return Habit(
        id = row[0],
        name = row[2],
        description = row[3],
        target_duration = row[4],
        target_days = row[5],
        is_active = row[6],
        created_at = stored_to_utc(row[7]),
        updated_at = stored_to_utc(row[8]),
    )


def model_to_dict(habit: HabitCreate) -> dict:
    """Flatten a habit into column values, stamping ``created_at`` and
    ``updated_at``."""
    data = habit.model_dump(mode="json")
    now = datetime.now(timezone.utc).isoformat()
    data["target_days"] = Jsonb(data["target_days"]) if data["target_days"] is not None else None
    data["created_at"] = now
    data["updated_at"] = now
    return data


def get_all(conn: Connection, user_id: int) -> list[Habit]:
    qry = "select * from habit where user_id = %s"
    rows = conn.execute(qry, (user_id,)).fetchall()
    return [row_to_model(row) for row in rows]


def get_one(conn: Connection, id: int, user_id: int) -> Habit:
    qry = "select * from habit where id=%(id)s and user_id=%(user_id)s"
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
        VALUES (%(user_id)s, %(name)s, %(description)s, %(target_duration)s,
                %(target_days)s, %(is_active)s, %(created_at)s, %(updated_at)s)
        RETURNING id
    """

    curs = conn.execute(qry, params)
    return get_one(conn, curs.fetchone()[0], user_id)


def delete(conn: Connection, id: int, user_id: int) -> bool:
    qry = "delete from habit where id=%(id)s and user_id=%(user_id)s"
    curs = conn.execute(qry, {"id": id, "user_id": user_id})
    if curs.rowcount != 1:
        raise Missing(msg = f"Habit {id} not found")
    return True
