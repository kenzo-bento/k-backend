from sqlite3 import Connection, IntegrityError

from model.user import User, UserHashed
from error import Missing, Duplicate


def create_tables(conn: Connection) -> None:
    conn.execute("""create table if not exists
                user(
                    user_id integer primary key AUTOINCREMENT,
                    name text NOT NULL UNIQUE,
                    email text NOT NULL UNIQUE,
                    hash text NOT NULL)""")

    conn.execute("""create table if not exists
                xuser(
                    user_id integer primary key NOT NULL,
                    name text NOT NULL,
                    email text NOT NULL,
                    hash text NOT NULL)""")

def row_to_model(row:tuple)->User:
    user_id, name, email = row
    return User(user_id = user_id, name = name, email = email)

def row_to_model_hashed(row:tuple)->UserHashed:
    user_id, name, email, hash = row
    return UserHashed(user_id = user_id, name = name, email = email, hash = hash)

def model_to_dict(user: User) -> dict:
    return user.model_dump()

def get_one_hashed(conn: Connection, name : str) -> User:
    row = conn.execute(
        """
        select *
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
        select user_id, name, email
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
        select *
        FROM user
        WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()

    if row is None:
        raise Missing(msg=f"User not found")

    return row_to_model_hashed(row)

def get_all(conn: Connection) -> list[User]:
    qry = "select user_id, name, email from user"
    rows = conn.execute(qry).fetchall()
    return [row_to_model(row) for row in rows]

def create_user(conn: Connection, user_dict : dict) -> User:
    """Add <user> to the user table; the caller owns the transaction."""
    qry = f"""insert into user
    (name, email, hash)
    values
    (:name, :email, :hash)"""
    params = user_dict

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
    )

def create_xuser(conn: Connection, user: UserHashed) -> None:
    qry = """insert into xuser
    (user_id, name, email, hash)
    values
    (:user_id, :name, :email, :hash)"""
    params = {
        'user_id' : user.user_id,
        'name' : user.name,
        'email' : user.email,
        'hash' : user.hash
    }
    try:
        conn.execute(qry, params)
    except IntegrityError:
        raise Duplicate(msg=
                        f"User {user.name} is already deleted")
    return None


def modify(conn: Connection, new_name: str, user_id: int) -> User:
    qry = """update user set
    name=:name
    where user_id=:user_id"""
    params = {
    "name": new_name,
    "user_id" : user_id}
    try:
        curs = conn.execute(qry, params)

        if curs.rowcount != 1:
            raise Missing(msg=f"User ID {user_id} not found")

        return get_one_by_id(conn, user_id)

    except IntegrityError as e:
        raise Duplicate(
            msg=f"Username '{new_name}' already exists"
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
