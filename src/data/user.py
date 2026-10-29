from sqlite3 import Connection, IntegrityError

from model.user import User, UserHashed
from error import Missing, Duplicate


# IANA name of the zone the user's wall-clock times are expressed in. The
# scheduler needs it to tell "11 pm" from 11 pm UTC; see data.task.
TIMEZONE_COLUMN = "timezone text NOT NULL DEFAULT 'UTC'"


def _ensure_column(
    conn: Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    """Add <column> to <table> when an older database predates it.

    ``create table if not exists`` leaves existing tables untouched, so a
    database created before the column existed needs an explicit ALTER.
    Rows already present take the column's default.
    """
    existing = {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})")
    }

    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def create_tables(conn: Connection) -> None:
    conn.execute("""create table if not exists
                user(
                    user_id integer primary key AUTOINCREMENT,
                    name text NOT NULL UNIQUE,
                    email text NOT NULL UNIQUE,
                    hash text NOT NULL,
                    timezone text NOT NULL DEFAULT 'UTC')""")

    conn.execute("""create table if not exists
                xuser(
                    user_id integer primary key NOT NULL,
                    name text NOT NULL,
                    email text NOT NULL,
                    hash text NOT NULL,
                    timezone text NOT NULL DEFAULT 'UTC')""")

    _ensure_column(conn, "user", "timezone", TIMEZONE_COLUMN)
    _ensure_column(conn, "xuser", "timezone", TIMEZONE_COLUMN)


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
        FROM user
        WHERE name = ?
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
        FROM user
        WHERE user_id = ?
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
        FROM user
        WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()

    if row is None:
        raise Missing(msg=f"User not found")

    return row_to_model_hashed(row)

def get_all(conn: Connection) -> list[User]:
    qry = "select user_id, name, email, timezone from user"
    rows = conn.execute(qry).fetchall()
    return [row_to_model(row) for row in rows]

def create_user(conn: Connection, user_dict : dict) -> User:
    """Add <user> to the user table; the caller owns the transaction."""
    qry = f"""insert into user
    (name, email, hash, timezone)
    values
    (:name, :email, :hash, :timezone)"""
    params = {**user_dict, "timezone": user_dict.get("timezone") or "UTC"}

    try:
        curs = conn.execute(qry, params)
    except IntegrityError as e:
        message = str(e).lower()

        if "user.name" in message:
            detail = "Username already exists"
        elif "user.email" in message:
            detail = "Email already exists"
        else:
            detail = "Username or email already exists"

        raise Duplicate(msg=detail) from e

    return User(
        user_id = curs.lastrowid,
        email = user_dict['email'],
        name = user_dict['name'],
        timezone = params["timezone"],
    )

def create_xuser(conn: Connection, user: UserHashed) -> None:
    qry = """insert into xuser
    (user_id, name, email, hash, timezone)
    values
    (:user_id, :name, :email, :hash, :timezone)"""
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
        fields.append("name=:name")
        params["name"] = new_name

    if timezone is not None:
        fields.append("timezone=:timezone")
        params["timezone"] = timezone

    if not fields:
        raise ValueError("No fields provided to update")

    qry = f"""update user set
    {', '.join(fields)}
    where user_id=:user_id"""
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


def delete(conn: Connection, user_id: int) -> None:
    """Archive a user and remove them from the active user table."""
    user = get_one_by_id_hashed(conn, user_id)

    # Archive the user first.
    create_xuser(conn, user)

    # Remove the user from the active table.
    curs = conn.execute(
        "DELETE FROM user WHERE user_id = ?",
        (user_id,),
    )

    if curs.rowcount != 1:
        raise Missing(msg=f"User {user_id} not found")
