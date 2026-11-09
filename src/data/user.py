from data import Connection, IntegrityError

from model.user import User, UserHashed
from error import Missing, Duplicate


# "user" is a reserved word in Postgres, so the table name is always quoted.
# The schema lives in backend/migrations.

def row_to_model(row:tuple)->User:
    user_id, name, email, timezone = row
    return User(
        user_id = user_id, name = name, email = email, timezone = timezone
    )

def row_to_model_hashed(row:tuple)->UserHashed:
    user_id, name, email, hash, timezone = row
    return UserHashed(
        user_id = user_id,
        name = name,
        email = email,
        hash = hash,
        timezone = timezone,
    )

def model_to_dict(user: User) -> dict:
    return user.model_dump()

def get_one_hashed(conn: Connection, name : str) -> User:
    row = conn.execute(
        """
        select user_id, name, email, hash, timezone
        FROM "user"
        WHERE name = %s
        """,
        (name,),
    ).fetchone()

    if row is None:
        raise Missing(msg=f"User {name} not found")
    return row_to_model_hashed(row)

def get_one_by_id(conn: Connection, user_id: int) -> User:
    row = conn.execute(
        """
        select user_id, name, email, timezone
        FROM "user"
        WHERE user_id = %s
        """,
        (user_id,),
    ).fetchone()

    if row is None:
        raise Missing(msg=f"User not found")

    return row_to_model(row)

def get_one_by_id_hashed(conn: Connection, user_id: int):
    row = conn.execute(
        """
        select user_id, name, email, hash, timezone
        FROM "user"
        WHERE user_id = %s
        """,
        (user_id,),
    ).fetchone()

    if row is None:
        raise Missing(msg=f"User not found")

    return row_to_model_hashed(row)

def get_all(conn: Connection) -> list[User]:
    qry = 'select user_id, name, email, timezone from "user"'
    rows = conn.execute(qry).fetchall()
    return [row_to_model(row) for row in rows]

def create_user(conn: Connection, user_dict : dict) -> User:
    """Add <user> to the user table; the caller owns the transaction."""
    qry = """insert into "user"
    (name, email, hash, timezone)
    values
    (%(name)s, %(email)s, %(hash)s, %(timezone)s)
    returning user_id"""
    params = {**user_dict, "timezone": user_dict.get("timezone") or "UTC"}

    try:
        curs = conn.execute(qry, params)
    except IntegrityError as e:
        constraint = e.diag.constraint_name

        if constraint == "user_name_key":
            detail = "Username already exists"
        elif constraint == "user_email_key":
            detail = "Email already exists"
        else:
            detail = "Username or email already exists"

        raise Duplicate(msg=detail) from e

    return User(
        user_id = curs.fetchone()[0],
        email = user_dict['email'],
        name = user_dict['name'],
        timezone = params["timezone"],
    )

def create_xuser(conn: Connection, user: UserHashed) -> None:
    qry = """insert into xuser
    (user_id, name, email, hash, timezone)
    values
    (%(user_id)s, %(name)s, %(email)s, %(hash)s, %(timezone)s)"""
    params = {
        'user_id' : user.user_id,
        'name' : user.name,
        'email' : user.email,
        'hash' : user.hash,
        'timezone' : user.timezone,
    }
    try:
        conn.execute(qry, params)
    except IntegrityError:
        raise Duplicate(msg=
                        f"User {user.name} is already deleted")
    return None


def modify(
    conn: Connection,
    user_id: int,
    new_name: str | None = None,
    timezone: str | None = None,
) -> User:
    """Rename the user and/or change the timezone they reason in."""
    fields = []
    params = {"user_id": user_id}

    if new_name is not None:
        fields.append("name=%(name)s")
        params["name"] = new_name

    if timezone is not None:
        fields.append("timezone=%(timezone)s")
        params["timezone"] = timezone

    if not fields:
        raise ValueError("No fields provided to update")

    qry = f"""update "user" set
    {', '.join(fields)}
    where user_id=%(user_id)s"""
    try:
        curs = conn.execute(qry, params)

        if curs.rowcount != 1:
            raise Missing(msg=f"User ID {user_id} not found")

        return get_one_by_id(conn, user_id)

    except IntegrityError as e:
        # Only ``name`` carries a unique constraint that an update can hit.
        raise Duplicate(
            msg=f"Username '{new_name}' already exists"
            if new_name is not None
            else "User update conflicts with an existing user"
        ) from e


# Every table that holds a user's rows, children before parents. Rows of
# recurring_exception and project_progress go with their recurring task and
# project (ON DELETE CASCADE). A test checks this against every table with
# a user_id column, so a new table can't be forgotten.
USER_TABLES = (
    "notification_deliveries",
    "push_devices",
    "refresh_token",
    "all_day_google_map",
    "recurring_google_map",
    "recurring_google_cleanup",
    "map",
    "google_watch_channels",
    "google_integration",
    "xall_day_task",
    "all_day_task",
    "xtasks",
    "task",
    "recurring_task",
    "habit",
    "weekly_evaluation",
    "project",
    "profile",
    "user_memories",
    "user_feedback",
    "recent_prompt",
    "xuser",
)


def erase(conn: Connection, user_id: int) -> None:
    """Permanently delete a user and every row of theirs; the caller owns
    the transaction. Nothing is archived. Raises Missing if there is no
    such user."""
    get_one_by_id(conn, user_id)
    for table in USER_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
    conn.execute('DELETE FROM "user" WHERE user_id = %s', (user_id,))
